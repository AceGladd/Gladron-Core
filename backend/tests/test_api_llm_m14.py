"""Tests for M14.5: per-project routes with fallback, usage SQL aggregation, and catalog API."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from keyring.backend import KeyringBackend
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.control import build_control_router
from app.api.llm import build_llm_router
from app.api.vault import build_vault_router
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.security import SecretVault
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.db.session import make_engine, make_session_factory
from app.llm.factory import (
    PROVIDER_BRANDS,
    build_providers,
    load_routes_from_db,
    load_settings_from_db,
)
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route
from app.llm.types import (
    PURPOSES,
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    ProviderClient,
    Usage,
)
from app.main import create_app

PROJ_A = "aaaa0000aaaa0000aaaa0000aaaa0000"
PROJ_B = "bbbb1111bbbb1111bbbb1111bbbb1111"
SECRET_CANARY = "sk-ant-never-leak-this-secret-value-123456"


class InMemoryKeyring(KeyringBackend):
    """In-memory keyring backend for deterministic unit tests."""

    priority = 1

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._store.pop((service, username), None)


class SlowFakeProvider(ProviderClient):
    """Fake provider with a gate event to test single-flight background refresh."""

    def __init__(self, name: str, models: list[ModelInfo]) -> None:
        self.name = name
        self._models = list(models)
        self.keyless = False
        self.key_getter = lambda: "fake-key"
        self.list_calls = 0
        self.gate = asyncio.Event()

    async def list_models(self) -> list[ModelInfo]:
        self.list_calls += 1
        await self.gate.wait()
        return list(self._models)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="ok",
            usage=Usage(tokens_in=1, tokens_out=1),
            model=request.model,
            provider=self.name,
        )


def _setup_env(
    tmp_path: Path,
) -> tuple[
    TestClient,
    dict[str, str],
    SecretVault,
    ModelRegistry,
    sessionmaker[Session],
]:
    engine = make_engine(tmp_path / "m14_5.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    with session_factory() as session:
        session.add(
            Project(
                id=PROJ_A,
                name="Project A",
                target_repo_path=str(tmp_path / "repo_a"),
                settings_json={"llm": {"daily_budget_usd": 25.0}},
            )
        )
        session.add(
            Project(
                id=PROJ_B,
                name="Project B",
                target_repo_path=str(tmp_path / "repo_b"),
                settings_json={},
            )
        )
        session.commit()

    vault = SecretVault(
        index_path=tmp_path / "vault.json",
        backend=InMemoryKeyring(),
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    providers = build_providers(vault, transport=httpx.MockTransport(mock_handler))
    registry = ModelRegistry(
        cache_path=tmp_path / "models_cache.json",
        providers=providers,
        clock=lambda: 1762790000.0,
    )
    # Mark cache fresh so normal sync tests don't trigger background refresh unless tested
    fresh_ts = {b.id: 1762790000.0 for b in PROVIDER_BRANDS}
    registry._write_cache_atomic(fresh_ts, [])

    now_dt = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    router = LLMRouter(
        providers=providers,
        registry=registry,
        session_factory=session_factory,
        routes_for=lambda pid: load_routes_from_db(session_factory, pid),
        settings_for=lambda pid: load_settings_from_db(session_factory, pid),
        clock=lambda: now_dt,
    )

    auth = TokenAuth(token="m" * 48)
    headers = {"Authorization": f"Bearer {auth.token}"}

    llm_api = build_llm_router(
        token_auth=auth,
        registry=registry,
        router=router,
        providers=providers,
        session_factory=session_factory,
        vault=vault,
    )
    vault_api = build_vault_router(token_auth=auth, vault=vault)

    app = create_app(
        settings=Settings(),
        token_auth=auth,
        routers=[llm_api, vault_api],
    )
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    return client, headers, vault, registry, session_factory


def test_independent_project_routes_default_expansion_and_fallback_round_trip(
    tmp_path: Path,
) -> None:
    """Project A and B keep independent routes; default fills all 9 purposes; fallback round-trips."""
    client, headers, _, _, session_factory = _setup_env(tmp_path)

    # Configure Project A with 'default' + specific 'chat' override with fallback
    routes_a = {
        "routes": {
            "default": {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "fallback_provider": "groq",
                "fallback_model": "llama-3.1-8b-instant",
            },
            "chat": {
                "provider": "anthropic",
                "model": "claude-sonnet-4-5",
                "fallback_provider": "openai",
                "fallback_model": "gpt-4o",
            },
        }
    }
    res_a = client.put(
        f"/api/projects/{PROJ_A}/llm/routes", headers=headers, json=routes_a
    )
    assert res_a.status_code == 200

    # Configure Project B with completely different route
    routes_b = {
        "routes": {
            "chat": {
                "provider": "gemini",
                "model": "gemini-2.5-flash",
                "fallback_provider": "deepseek",
                "fallback_model": "deepseek-chat",
            }
        }
    }
    res_b = client.put(
        f"/api/projects/{PROJ_B}/llm/routes", headers=headers, json=routes_b
    )
    assert res_b.status_code == 200

    # Verify GET routes are independent and round-trip fallback fields
    get_a = client.get(f"/api/projects/{PROJ_A}/llm/routes", headers=headers).json()[
        "routes"
    ]
    get_b = client.get(f"/api/projects/{PROJ_B}/llm/routes", headers=headers).json()[
        "routes"
    ]

    assert get_a["chat"]["provider"] == "anthropic"
    assert get_a["chat"]["model"] == "claude-sonnet-4-5"
    assert get_a["chat"]["fallback_provider"] == "openai"
    assert get_a["chat"]["fallback_model"] == "gpt-4o"
    assert get_a["default"]["provider"] == "openai"

    assert "default" not in get_b
    assert get_b["chat"]["provider"] == "gemini"
    assert get_b["chat"]["fallback_provider"] == "deepseek"

    # Verify load_routes_from_db expands "default" across all 9 PURPOSES for Project A
    loaded_a = load_routes_from_db(session_factory, PROJ_A)
    assert set(loaded_a.keys()) == set(PURPOSES)
    assert len(loaded_a) == 9
    assert loaded_a["chat"] == Route(
        provider="anthropic",
        model="claude-sonnet-4-5",
        fallback_provider="openai",
        fallback_model="gpt-4o",
    )
    for purpose in PURPOSES:
        if purpose != "chat":
            assert loaded_a[purpose] == Route(
                provider="openai",
                model="gpt-4o-mini",
                fallback_provider="groq",
                fallback_model="llama-3.1-8b-instant",
            )

    # Project B has no default, so only "chat" is in loaded_b
    loaded_b = load_routes_from_db(session_factory, PROJ_B)
    assert set(loaded_b.keys()) == {"chat"}


def test_route_validation_rejects_invalid_purpose_unknown_models_and_identical_fallback(
    tmp_path: Path,
) -> None:
    """Invalid purpose, unknown primary/fallback model, or fallback == primary are rejected with 400."""
    client, headers, _, _, _ = _setup_env(tmp_path)

    # 1. Invalid purpose
    r1 = client.put(
        f"/api/projects/{PROJ_A}/llm/routes",
        headers=headers,
        json={"routes": {"not_a_purpose": {"provider": "openai", "model": "gpt-4o"}}},
    )
    assert r1.status_code == 400

    # 2. Unknown primary model (when custom=False)
    r2 = client.put(
        f"/api/projects/{PROJ_A}/llm/routes",
        headers=headers,
        json={"routes": {"chat": {"provider": "openai", "model": "nonexistent-gpt"}}},
    )
    assert r2.status_code == 400

    # 3. Unknown fallback model (when custom=False)
    r3 = client.put(
        f"/api/projects/{PROJ_A}/llm/routes",
        headers=headers,
        json={
            "routes": {
                "chat": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "fallback_provider": "anthropic",
                    "fallback_model": "nonexistent-claude",
                }
            }
        },
    )
    assert r3.status_code == 400

    # 4. Unknown fallback provider
    r4 = client.put(
        f"/api/projects/{PROJ_A}/llm/routes",
        headers=headers,
        json={
            "routes": {
                "chat": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "fallback_provider": "unknown_brand",
                    "fallback_model": "gpt-4o",
                }
            }
        },
    )
    assert r4.status_code == 400

    # 5. Fallback == Primary
    r5 = client.put(
        f"/api/projects/{PROJ_A}/llm/routes",
        headers=headers,
        json={
            "routes": {
                "chat": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "fallback_provider": "openai",
                    "fallback_model": "gpt-4o",
                }
            }
        },
    )
    assert r5.status_code == 400


def test_usage_endpoint_sql_aggregation_and_budget_fields(
    tmp_path: Path,
) -> None:
    """GET /api/projects/{id}/llm/usage aggregates tokens, calls, cost, last_used_at in SQL."""
    client, headers, _, _, session_factory = _setup_env(tmp_path)

    today_1 = datetime(2026, 11, 10, 10, 0, 0, tzinfo=UTC)
    today_2 = datetime(2026, 11, 10, 11, 30, 0, tzinfo=UTC)
    yesterday = datetime(2026, 11, 9, 18, 0, 0, tzinfo=UTC)

    with session_factory() as session:
        session.add_all(
            [
                CostLedger(
                    project_id=PROJ_A,
                    provider="anthropic",
                    model="claude-sonnet-4-5",
                    purpose="chat",
                    tokens_in=1000,
                    tokens_out=500,
                    estimated_cost_usd=1.25,
                    created_at=today_1,
                ),
                CostLedger(
                    project_id=PROJ_A,
                    provider="anthropic",
                    model="claude-sonnet-4-5",
                    purpose="decompose",
                    tokens_in=2000,
                    tokens_out=1500,
                    estimated_cost_usd=2.75,
                    created_at=today_2,
                ),
                CostLedger(
                    project_id=PROJ_A,
                    provider="openai",
                    model="gpt-4o",
                    purpose="audit",
                    tokens_in=500,
                    tokens_out=250,
                    estimated_cost_usd=0.50,
                    created_at=yesterday,
                ),
                # Row for Project B must not pollute Project A
                CostLedger(
                    project_id=PROJ_B,
                    provider="anthropic",
                    model="claude-sonnet-4-5",
                    purpose="chat",
                    tokens_in=99999,
                    tokens_out=99999,
                    estimated_cost_usd=99.0,
                    created_at=today_2,
                ),
            ]
        )
        session.commit()

    res = client.get(f"/api/projects/{PROJ_A}/llm/usage", headers=headers)
    assert res.status_code == 200
    data = res.json()

    by_model = data["by_model"]
    assert len(by_model) == 2

    anth = next(x for x in by_model if x["provider"] == "anthropic")
    assert anth["model"] == "claude-sonnet-4-5"
    assert anth["tokens_in"] == 3000
    assert anth["tokens_out"] == 2000
    assert anth["calls"] == 2
    assert pytest.approx(anth["cost_usd"], 1e-6) == 4.0
    assert anth["last_used_at"] == "2026-11-10T11:30:00Z"

    oai = next(x for x in by_model if x["provider"] == "openai")
    assert oai["model"] == "gpt-4o"
    assert oai["tokens_in"] == 500
    assert oai["tokens_out"] == 250
    assert oai["calls"] == 1
    assert pytest.approx(oai["cost_usd"], 1e-6) == 0.50
    assert oai["last_used_at"] == "2026-11-09T18:00:00Z"

    totals = data["totals"]
    assert totals["tokens_in"] == 3500
    assert totals["tokens_out"] == 2250
    assert totals["calls"] == 3
    assert pytest.approx(totals["cost_usd"], 1e-6) == 4.50

    # Today's spend only includes the two rows from 2026-11-10 ($1.25 + $2.75 = $4.00)
    assert pytest.approx(data["spent_today_usd"], 1e-6) == 4.0
    assert data["daily_budget_usd"] == 25.0


def test_brands_and_catalog_endpoints_show_key_set_without_leaking_values(
    tmp_path: Path,
) -> None:
    """GET /api/llm/brands and /api/llm/catalog report key_set accurately and never leak secret values."""
    client, headers, vault, _, _ = _setup_env(tmp_path)

    vault.set("llm.anthropic", SECRET_CANARY)

    brands_res = client.get("/api/llm/brands", headers=headers)
    assert brands_res.status_code == 200
    assert SECRET_CANARY not in brands_res.text

    brands = brands_res.json()
    assert [b["id"] for b in brands] == [b.id for b in PROVIDER_BRANDS]

    by_id = {b["id"]: b for b in brands}
    assert by_id["anthropic"]["key_set"] is True
    assert by_id["openai"]["key_set"] is False
    assert by_id["ollama"]["keyless"] is True
    assert by_id["ollama"]["local"] is True
    assert by_id["ollama"]["key_set"] is True
    assert by_id["anthropic"]["models"] >= 3

    cat_res = client.get("/api/llm/catalog", headers=headers)
    assert cat_res.status_code == 200
    assert SECRET_CANARY not in cat_res.text
    cat = cat_res.json()
    assert len(cat["brands"]) == 11
    assert "antigravity_cli" in {b["id"] for b in cat["brands"]}
    assert len(cat["models"]) >= 30

    # Also check POST /api/llm/models/refresh includes catalog_status
    ref_res = client.post(
        "/api/llm/models/refresh",
        headers=headers,
        json={"provider": "openai", "force": True},
    )
    assert ref_res.status_code == 200
    ref_data = ref_res.json()
    assert "openai" in ref_data
    assert "catalog_status" in ref_data
    assert "openai" in ref_data["catalog_status"]


@pytest.mark.asyncio
async def test_models_get_single_flight_stale_while_revalidate(
    tmp_path: Path,
) -> None:
    """Two concurrent GET /api/llm/models when cache is stale schedule only ONE background refresh."""
    engine = make_engine(tmp_path / "sf.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    slow_openai = SlowFakeProvider(
        "openai",
        [ModelInfo(id="gpt-4o-live-new", provider="openai", context_window=128000)],
    )
    providers: dict[str, ProviderClient] = {"openai": slow_openai}

    now_ts = 100_000.0
    registry = ModelRegistry(
        cache_path=tmp_path / "sf_cache.json",
        providers=providers,
        ttl_s=60.0,
        clock=lambda: now_ts,
    )
    # Write a stale timestamp (age = 100_000 - 1_000 = 99_000 > ttl_s=60)
    registry._write_cache_atomic({"openai": 1000.0}, [])

    router = LLMRouter(
        providers=providers,
        registry=registry,
        session_factory=session_factory,
        routes_for=lambda _: {},
        settings_for=lambda pid: load_settings_from_db(session_factory, pid),
    )

    auth = TokenAuth(token="s" * 48)
    headers = {"Authorization": f"Bearer {auth.token}"}
    llm_api = build_llm_router(
        token_auth=auth,
        registry=registry,
        router=router,
        providers=providers,
        session_factory=session_factory,
    )
    app = create_app(settings=Settings(), token_auth=auth, routers=[llm_api])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8420",
    ) as ac:
        r1, r2 = await asyncio.gather(
            ac.get("/api/llm/models?provider=openai", headers=headers),
            ac.get("/api/llm/models?provider=openai", headers=headers),
        )
        assert r1.status_code == 200
        assert r2.status_code == 200
        # Seeded models returned immediately while background task is in flight
        assert len(r1.json()) >= 3

        # Let event loop start the background task up to the gate
        await asyncio.sleep(0.02)
        assert slow_openai.list_calls == 1

        # Release the gate and let the single background refresh finish
        slow_openai.gate.set()
        await asyncio.sleep(0.05)
        assert slow_openai.list_calls == 1

        # Subsequent GET sees the newly refreshed model and does not trigger another refresh
        r3 = await ac.get("/api/llm/models?provider=openai", headers=headers)
        assert r3.status_code == 200
        ids = [m["id"] for m in r3.json()]
        assert "gpt-4o-live-new" in ids
        await asyncio.sleep(0.02)
        assert slow_openai.list_calls == 1


def test_put_project_llm_budget_persists_and_updates_status(tmp_path: Path) -> None:
    """PUT /api/projects/{id}/llm/budget accepts budget/budget_usd and persists to SQLite."""
    client, headers, _, _, _ = _setup_env(tmp_path)

    initial = client.get(f"/api/projects/{PROJ_B}/llm/budget", headers=headers)
    assert initial.status_code == 200
    assert initial.json()["budget"] is None

    put_primary = client.put(
        f"/api/projects/{PROJ_B}/llm/budget",
        headers=headers,
        json={"budget": 50.0},
    )
    assert put_primary.status_code == 200
    assert put_primary.json()["budget"] == 50.0

    put_alias = client.put(
        f"/api/projects/{PROJ_B}/llm/budget",
        headers=headers,
        json={"budget_usd": 25.0},
    )
    assert put_alias.status_code == 200
    alias_body = put_alias.json()
    assert alias_body["budget"] == 25.0
    assert alias_body["remaining"] == 25.0
    assert alias_body["spent_today"] == 0.0
    assert alias_body["warn"] is False

    fetched = client.get(f"/api/projects/{PROJ_B}/llm/budget", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["budget"] == 25.0

    # Zero is valid and does not count as missing
    zero_res = client.put(
        f"/api/projects/{PROJ_B}/llm/budget",
        headers=headers,
        json={"budget": 0.0},
    )
    assert zero_res.status_code == 200
    assert zero_res.json()["budget"] == 0.0

    # Validation and not-found checks
    assert (
        client.put(f"/api/projects/{PROJ_B}/llm/budget", headers=headers, json={})
    ).status_code == 400
    assert (
        client.put(
            f"/api/projects/{PROJ_B}/llm/budget",
            headers=headers,
            json={"budget": -1.0},
        )
    ).status_code == 422
    assert (
        client.put(
            f"/api/projects/{'c' * 32}/llm/budget",
            headers=headers,
            json={"budget": 10.0},
        )
    ).status_code == 404
    assert (
        client.put(
            "/api/projects/not-a-hex-id/llm/budget",
            headers=headers,
            json={"budget": 10.0},
        )
    ).status_code == 400


def test_post_custom_llm_endpoint_persists_into_catalog_and_models(
    tmp_path: Path,
) -> None:
    """POST /api/llm/endpoints registers custom models visible in catalog and models routes."""
    client, headers, _, _, _ = _setup_env(tmp_path)

    res = client.post(
        "/api/llm/endpoints",
        headers=headers,
        json={
            "provider": "custom_vllm",
            "base_url": "http://127.0.0.1:8000/v1",
            "model_id": "qwen-coder-custom",
            "display_name": "Local vLLM Qwen",
            "context_window": 65536,
            "input_price_per_mtok": 0.0,
            "output_price_per_mtok": 0.0,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["registered"] is True
    assert body["base_url"] == "http://127.0.0.1:8000/v1"
    assert body["model"]["provider"] == "custom_vllm"
    assert body["model"]["id"] == "qwen-coder-custom"
    assert body["model"]["context_window"] == 65536

    cat_res = client.get("/api/llm/catalog", headers=headers)
    assert cat_res.status_code == 200
    assert any(
        m["provider"] == "custom_vllm" and m["id"] == "qwen-coder-custom"
        for m in cat_res.json()["models"]
    )

    models_res = client.get("/api/llm/models?provider=custom_vllm", headers=headers)
    assert models_res.status_code == 200
    assert any(m["id"] == "qwen-coder-custom" for m in models_res.json())

    # Reject invalid schemes, missing hosts, or empty fields
    for bad_payload in (
        {"provider": "custom_vllm", "base_url": "ftp://127.0.0.1:8000", "model_id": "m1"},
        {"provider": "custom_vllm", "base_url": "http://", "model_id": "m1"},
        {"provider": "  ", "base_url": "https://example.com/v1", "model_id": "m1"},
        {"provider": "custom_vllm", "base_url": "https://example.com/v1", "model_id": ""},
    ):
        bad_res = client.post("/api/llm/endpoints", headers=headers, json=bad_payload)
        assert bad_res.status_code == 400


def test_project_safety_modes_get_put_round_trip_and_fallback(tmp_path: Path) -> None:
    """GET/PUT /api/projects/{id}/safety validates, persists to DB, and falls back cleanly."""
    engine = make_engine(tmp_path / "safety.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    with session_factory() as session:
        session.add(
            Project(
                id=PROJ_A,
                name="Safety Project",
                target_repo_path=str(tmp_path / "repo_safety"),
                settings_json={},
            )
        )
        session.commit()

    auth = TokenAuth(token="s" * 48)
    headers = {"Authorization": f"Bearer {auth.token}"}
    control_router = build_control_router(
        token_auth=auth,
        commander=MagicMock(),
        session_factory=session_factory,
        allowed_project_roots=[tmp_path],
    )
    app = create_app(settings=Settings(), token_auth=auth, routers=[control_router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    default_res = client.get(f"/api/projects/{PROJ_A}/safety", headers=headers)
    assert default_res.status_code == 200
    assert default_res.json() == {
        "mutation_mode": "off",
        "red_team": "advisory",
        "visual_gate": "auto",
        "strict_mode": True,
    }

    updated_payload = {
        "mutation_mode": "block",
        "red_team": "block_high",
        "visual_gate": "on",
        "strict_mode": False,
    }
    put_res = client.put(
        f"/api/projects/{PROJ_A}/safety",
        headers=headers,
        json=updated_payload,
    )
    assert put_res.status_code == 200
    assert put_res.json() == updated_payload

    get_res = client.get(f"/api/projects/{PROJ_A}/safety", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json() == updated_payload

    with session_factory() as session:
        proj = session.get(Project, PROJ_A)
        assert proj is not None
        assert proj.settings_json["safety"] == updated_payload

    # In-memory fallback persists when project row is absent from DB
    absent_id = "c" * 32
    fallback_payload = {
        "mutation_mode": "off",
        "red_team": "off",
        "visual_gate": "off",
        "strict_mode": True,
    }
    assert (
        client.put(f"/api/projects/{absent_id}/safety", headers=headers, json=fallback_payload)
    ).status_code == 200
    get_fallback = client.get(f"/api/projects/{absent_id}/safety", headers=headers)
    assert get_fallback.status_code == 200
    assert get_fallback.json() == fallback_payload

    # Invalid project ID returns 400 and invalid Literal mode returns 422
    assert (
        client.get("/api/projects/not-valid-hex/safety", headers=headers)
    ).status_code == 400
    assert (
        client.put(
            f"/api/projects/{PROJ_A}/safety",
            headers=headers,
            json={"mutation_mode": "invalid_mode"},
        )
    ).status_code == 422


def test_patch_project_settings_permissions_and_stage_models(tmp_path: Path) -> None:
    """PATCH /api/projects/{pid} persists permissions, auto_pilot, preferences, and 4-stage routing."""
    engine = make_engine(tmp_path / "patch_proj.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    with session_factory() as session:
        session.add(
            Project(
                id=PROJ_A,
                name="Routing Project",
                target_repo_path=str(tmp_path / "repo_routing"),
                settings_json={},
            )
        )
        session.commit()

    auth = TokenAuth(token="p" * 48)
    headers = {"Authorization": f"Bearer {auth.token}"}
    control_router = build_control_router(
        token_auth=auth,
        commander=MagicMock(),
        session_factory=session_factory,
        allowed_project_roots=[tmp_path],
    )
    app = create_app(settings=Settings(), token_auth=auth, routers=[control_router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # 1. Requires authentication
    assert client.patch(f"/api/projects/{PROJ_A}", json={"auto_pilot": True}).status_code == 401

    # 2. Updates permissions, execution_policy -> auto_pilot, preferences, stage_models, and safety
    patch_body = {
        "execution_policy": "turbo",
        "model_preference": "cli:antigravity:claude-sonnet-5-5-high",
        "reviewer_preference": "cli:claude_code:claude-opus-4-1",
        "stage_models": {
            "planning": "cli:antigravity:gemini-3.8-pro-high",
            "coder": "cli:antigravity:claude-sonnet-5-5-high",
            "tester": "api:openai:gpt-5-mini",
            "reviewer": "cli:claude_code:claude-opus-4-1",
        },
        "permissions": {
            "workspace_scope": "repo_and_docs",
            "allow_external_dirs": True,
            "terminal_sandbox": "read_only",
            "network_access": True,
            "enforce_git_hooks": False,
        },
        "safety": {
            "mutation_mode": "block",
            "red_team": "block_high",
            "visual_gate": "on",
            "strict_mode": False,
        },
    }
    res = client.patch(f"/api/projects/{PROJ_A}", headers=headers, json=patch_body)
    assert res.status_code == 200
    data = res.json()
    assert data["auto_pilot"] is True
    assert data["execution_policy"] == "turbo"
    assert data["model_preference"] == "cli:antigravity:claude-sonnet-5-5-high"
    assert data["reviewer_preference"] == "cli:claude_code:claude-opus-4-1"
    assert data["stage_models"] == patch_body["stage_models"]
    assert data["permissions"] == patch_body["permissions"]

    # 3. Persisted in GET /api/projects and GET /api/projects/{id}/safety
    listed = client.get("/api/projects", headers=headers)
    assert listed.status_code == 200
    item = next(p for p in listed.json() if p["id"] == PROJ_A)
    assert item["auto_pilot"] is True
    assert item["execution_policy"] == "turbo"
    assert item["stage_models"] == patch_body["stage_models"]
    assert item["permissions"] == patch_body["permissions"]

    safety_res = client.get(f"/api/projects/{PROJ_A}/safety", headers=headers)
    assert safety_res.status_code == 200
    assert safety_res.json() == patch_body["safety"]

    # 4. Rejects unknown stage keys (400/422) and missing project (404)
    bad_stage = client.patch(
        f"/api/projects/{PROJ_A}",
        headers=headers,
        json={"stage_models": {"unknown_stage": "api:openai:gpt-5"}},
    )
    assert bad_stage.status_code in (400, 422)
    assert (
        client.patch(f"/api/projects/{'d' * 32}", headers=headers, json={"auto_pilot": False})
    ).status_code == 404


def test_put_routes_normalizes_antigravity_and_accepts_dynamic_cli_models(
    tmp_path: Path,
) -> None:
    """PUT /api/projects/{pid}/llm/routes normalizes antigravity -> antigravity_cli and accepts CLI slugs."""
    client, headers, _, _, session_factory = _setup_env(tmp_path)

    res = client.put(
        f"/api/projects/{PROJ_A}/llm/routes",
        headers=headers,
        json={
            "routes": {
                "chat": {
                    "provider": "antigravity",
                    "model": "gemini-4-hydrogen-xhigh",
                },
                "default": {
                    "provider": "antigravity_cli",
                    "model": "claude-opus-5-5-high",
                },
            }
        },
    )
    assert res.status_code == 200
    body = res.json()["routes"]
    assert body["chat"]["provider"] == "antigravity_cli"
    assert body["chat"]["model"] == "gemini-4-hydrogen-xhigh"
    assert body["default"]["provider"] == "antigravity_cli"
    assert body["default"]["model"] == "claude-opus-5-5-high"

    loaded = load_routes_from_db(session_factory, PROJ_A)
    assert loaded["chat"] == Route(provider="antigravity_cli", model="gemini-4-hydrogen-xhigh")
    assert loaded["inception"] == Route(provider="antigravity_cli", model="claude-opus-5-5-high")
