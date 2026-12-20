"""Integration tests for SecretVault API, LLM API router, and factory wiring."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from keyring.backend import KeyringBackend
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.errors import ValidationFailure
from app.core.security import MASK, SecretVault
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.llm.factory import (
    VAULT_KEY_NAMES,
    CustomEndpoint,
    build_providers,
    build_router,
)
from app.llm.providers.openai_compat import OpenAICompatProvider
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMMessage,
    LLMRateLimited,
    ModelInfo,
    PrivacyBlocked,
    ProviderClient,
    Usage,
)
from app.main import create_app

PROJECT_ID = "0123456789abcdef0123456789abcdef"
CANARY_SECRET = "CANARY_TOP_SECRET_VALUE_998877665544"


class InMemoryKeyring(KeyringBackend):
    """In-memory keyring backend for tests."""

    priority = 1

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._store.pop((service, username), None)


class MockProvider(ProviderClient):
    """Mock ProviderClient implementation for testing."""

    def __init__(
        self,
        name: str,
        models: list[ModelInfo] | None = None,
        should_fail_complete: bool = False,
        failure_error: Exception | None = None,
    ) -> None:
        self.name = name
        self._models = list(models) if models is not None else []
        self.should_fail_complete = should_fail_complete
        self.failure_error = failure_error
        self.calls: list[CompletionRequest] = []

    async def list_models(self) -> list[ModelInfo]:
        return list(self._models)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if self.should_fail_complete:
            if self.failure_error is not None:
                raise self.failure_error
            raise LLMRateLimited(
                "Simulated rate limit",
                details={"secret_detail": "sensitive_raw_provider_internal_123"},
            )
        return CompletionResponse(
            text="OK",
            usage=Usage(tokens_in=5, tokens_out=1),
            model=request.model,
            provider=self.name,
        )


@dataclass(frozen=True, slots=True)
class ApiEnv:
    client: TestClient
    auth: TokenAuth
    headers: dict[str, str]
    vault: SecretVault
    registry: ModelRegistry
    router: LLMRouter
    session_factory: sessionmaker[Session]
    mock_provider: MockProvider
    failing_provider: MockProvider


@pytest.fixture
def ctx(tmp_path: Path) -> ApiEnv:
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    # Insert test project
    with session_factory() as session:
        proj = Project(
            id=PROJECT_ID,
            name="Test LLM Project",
            target_repo_path=str(tmp_path / "repo"),
            settings_json={},
        )
        session.add(proj)
        session.commit()

    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "vault_idx.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    auth = TokenAuth()
    headers = {"Authorization": f"Bearer {auth.token}"}

    mock_models = [
        ModelInfo(
            id="mock-standard-model",
            provider="mock_prov",
            context_window=8192,
            input_price_per_mtok=1.0,
            output_price_per_mtok=2.0,
            tags=["coding"],
        ),
        ModelInfo(
            id="mock-local-model",
            provider="mock_prov",
            context_window=4096,
            tags=["local"],
        ),
        ModelInfo(
            id="mock-training-model",
            provider="mock_prov",
            context_window=4096,
            tags=["free_tier_may_train"],
        ),
    ]
    mock_prov = MockProvider("mock_prov", models=mock_models)
    failing_prov = MockProvider(
        "failing_prov",
        models=[],
        should_fail_complete=True,
        failure_error=LLMRateLimited(
            "rate limit", details={"leak": "raw_sensitive_info"}
        ),
    )

    providers: dict[str, ProviderClient] = {
        "mock_prov": mock_prov,
        "failing_prov": failing_prov,
    }

    cache_path = tmp_path / "model_cache.json"
    registry = ModelRegistry(
        cache_path=cache_path,
        providers=providers,
    )
    # Pre-populate registry cache with mock models
    cache_payload = {
        "fetched_at": {"mock_prov": 1000.0},
        "models": [m.model_dump() for m in mock_models],
    }
    cache_path.write_text(json.dumps(cache_payload), encoding="utf-8")

    from app.llm.factory import load_routes_from_db, load_settings_from_db

    router = LLMRouter(
        providers=providers,
        registry=registry,
        session_factory=session_factory,
        routes_for=lambda pid: load_routes_from_db(session_factory, pid),
        settings_for=lambda pid: load_settings_from_db(session_factory, pid),
        clock=lambda: datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC),
    )

    from app.api.llm import build_llm_router
    from app.api.vault import build_vault_router

    vault_router = build_vault_router(token_auth=auth, vault=vault)
    llm_router = build_llm_router(
        token_auth=auth,
        registry=registry,
        router=router,
        providers=providers,
        session_factory=session_factory,
    )

    settings = Settings()
    app = create_app(
        settings=settings,
        token_auth=auth,
        routers=[vault_router, llm_router],
    )
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    return ApiEnv(
        client=client,
        auth=auth,
        headers=headers,
        vault=vault,
        registry=registry,
        router=router,
        session_factory=session_factory,
        mock_provider=mock_prov,
        failing_provider=failing_prov,
    )


def test_every_route_requires_auth(ctx: ApiEnv) -> None:
    """Verify that every vault and LLM API route returns 401 Unauthorized without auth token."""
    routes_to_test: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/api/vault", None),
        ("PUT", "/api/vault/test_key", {"value": "secret"}),
        ("DELETE", "/api/vault/test_key", None),
        ("GET", "/api/llm/models", None),
        ("POST", "/api/llm/models/refresh", {"provider": None, "force": False}),
        ("POST", "/api/llm/test", {"provider": "mock_prov", "model": "mock-standard-model"}),
        ("GET", f"/api/projects/{PROJECT_ID}/llm/routes", None),
        ("PUT", f"/api/projects/{PROJECT_ID}/llm/routes", {"routes": {}}),
        ("GET", f"/api/projects/{PROJECT_ID}/llm/privacy", None),
        (
            "PUT",
            f"/api/projects/{PROJECT_ID}/llm/privacy",
            {"local_only": False, "acknowledged_providers": []},
        ),
        ("GET", f"/api/projects/{PROJECT_ID}/llm/budget", None),
    ]

    for method, path, payload in routes_to_test:
        resp = ctx.client.request(method, path, json=payload)
        assert resp.status_code == 401, f"{method} {path} expected 401 but got {resp.status_code}"


def test_vault_never_returns_stored_secret_value(ctx: ApiEnv) -> None:
    """Store a distinctive secret value and verify that no API response ever leaks it."""
    responses: list[str] = []

    # 1. PUT canary secret
    put_resp = ctx.client.put(
        "/api/vault/my_api_key",
        headers=ctx.headers,
        json={"value": CANARY_SECRET},
    )
    assert put_resp.status_code == 204
    responses.append(put_resp.text)

    # 2. GET vault listing
    get_resp = ctx.client.get("/api/vault", headers=ctx.headers)
    assert get_resp.status_code == 200
    data = get_resp.json()
    assert "my_api_key" in data["names"]
    assert data["masked"]["my_api_key"] == MASK
    responses.append(get_resp.text)

    # 3. Call various other endpoints and verify canary never appears
    r3 = ctx.client.get("/api/llm/models", headers=ctx.headers)
    responses.append(r3.text)

    r4 = ctx.client.get(f"/api/projects/{PROJECT_ID}/llm/routes", headers=ctx.headers)
    responses.append(r4.text)

    r5 = ctx.client.get(f"/api/projects/{PROJECT_ID}/llm/privacy", headers=ctx.headers)
    responses.append(r5.text)

    r6 = ctx.client.get(f"/api/projects/{PROJECT_ID}/llm/budget", headers=ctx.headers)
    responses.append(r6.text)

    # 4. DELETE vault secret
    del_resp = ctx.client.delete("/api/vault/my_api_key", headers=ctx.headers)
    assert del_resp.status_code == 204
    responses.append(del_resp.text)

    # 5. Check all captured responses
    for body_text in responses:
        assert CANARY_SECRET not in body_text, f"Canary found in response: {body_text}"


def test_vault_put_then_get_shows_masked_entry_and_delete(ctx: ApiEnv) -> None:
    """Verify PUT stores secret, GET shows masked value, and DELETE removes it."""
    # Initially empty
    res0 = ctx.client.get("/api/vault", headers=ctx.headers)
    assert res0.status_code == 200
    assert res0.json() == {"names": [], "masked": {}}

    # PUT
    res_put = ctx.client.put(
        "/api/vault/llm.openai",
        headers=ctx.headers,
        json={"value": "sk-1234567890abcdef"},
    )
    assert res_put.status_code == 204

    # GET
    res_get = ctx.client.get("/api/vault", headers=ctx.headers)
    assert res_get.status_code == 200
    data = res_get.json()
    assert data["names"] == ["llm.openai"]
    assert data["masked"]["llm.openai"] == MASK

    # DELETE
    res_del = ctx.client.delete("/api/vault/llm.openai", headers=ctx.headers)
    assert res_del.status_code == 204

    # GET after delete
    res_get2 = ctx.client.get("/api/vault", headers=ctx.headers)
    assert res_get2.status_code == 200
    assert res_get2.json() == {"names": [], "masked": {}}

    # DELETE non-existent returns 404
    res_del_missing = ctx.client.delete("/api/vault/llm.openai", headers=ctx.headers)
    assert res_del_missing.status_code == 404


def test_vault_invalid_names_and_extra_fields(ctx: ApiEnv) -> None:
    """Verify 400/422 responses on invalid names and forbidden extra fields."""
    # Invalid name in PUT -> 400 ValidationFailure
    res1 = ctx.client.put(
        "/api/vault/INVALID_UPPERCASE",
        headers=ctx.headers,
        json={"value": "secret_123"},
    )
    assert res1.status_code == 400

    # Invalid name in DELETE -> 400 ValidationFailure
    res2 = ctx.client.delete(
        "/api/vault/INVALID_NAME!",
        headers=ctx.headers,
    )
    assert res2.status_code == 400

    # Extra fields forbidden -> 422 Unprocessable Entity
    res3 = ctx.client.put(
        "/api/vault/valid_name",
        headers=ctx.headers,
        json={"value": "secret_123", "extra_forbidden_key": "injected"},
    )
    assert res3.status_code == 422

    # Empty value (min_length=1) -> 422
    res4 = ctx.client.put(
        "/api/vault/valid_name",
        headers=ctx.headers,
        json={"value": ""},
    )
    assert res4.status_code == 422


@pytest.mark.asyncio
async def test_models_list_and_refresh_with_fake_provider(ctx: ApiEnv) -> None:
    """Verify POST /api/llm/models/refresh queries providers and updates registry."""
    # List models (merged seed + mock_prov cached models)
    res_list = ctx.client.get("/api/llm/models", headers=ctx.headers)
    assert res_list.status_code == 200
    models = res_list.json()
    assert len(models) >= 3
    ids = [m["id"] for m in models]
    assert "mock-standard-model" in ids

    # Filter by provider
    res_filter_prov = ctx.client.get(
        "/api/llm/models?provider=mock_prov", headers=ctx.headers
    )
    assert res_filter_prov.status_code == 200
    assert len(res_filter_prov.json()) == 3

    # Filter by tag
    res_filter_tag = ctx.client.get(
        "/api/llm/models?provider=mock_prov&tag=local", headers=ctx.headers
    )
    assert res_filter_tag.status_code == 200
    assert len(res_filter_tag.json()) == 1
    assert res_filter_tag.json()[0]["id"] == "mock-local-model"

    # Refresh endpoint
    res_refresh = ctx.client.post(
        "/api/llm/models/refresh",
        headers=ctx.headers,
        json={"provider": "mock_prov", "force": True},
    )
    assert res_refresh.status_code == 200
    status_data = res_refresh.json()
    assert status_data.get("mock_prov") == "ok"


def test_routes_validation_and_persistence(ctx: ApiEnv) -> None:
    """Verify route validation rules: purpose, provider, known model, custom override."""
    # 1. Unknown purpose -> 400
    bad_purpose_req = {
        "routes": {
            "invalid_purpose_name": {
                "provider": "mock_prov",
                "model": "mock-standard-model",
            }
        }
    }
    r1 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=ctx.headers,
        json=bad_purpose_req,
    )
    assert r1.status_code == 400

    # 2. Unknown provider -> 400
    bad_provider_req = {
        "routes": {
            "chat": {
                "provider": "nonexistent_provider",
                "model": "mock-standard-model",
            }
        }
    }
    r2 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=ctx.headers,
        json=bad_provider_req,
    )
    assert r2.status_code == 400

    # 3. Unknown model without custom=True -> 400
    bad_model_req = {
        "routes": {
            "chat": {
                "provider": "mock_prov",
                "model": "unregistered-model-id",
                "custom": False,
            }
        }
    }
    r3 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=ctx.headers,
        json=bad_model_req,
    )
    assert r3.status_code == 400

    # 4. Unknown model with custom=True -> 200
    custom_model_req = {
        "routes": {
            "chat": {
                "provider": "mock_prov",
                "model": "custom-unregistered-model",
                "custom": True,
            }
        }
    }
    r4 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=ctx.headers,
        json=custom_model_req,
    )
    assert r4.status_code == 200
    data4 = r4.json()
    assert data4["routes"]["chat"]["model"] == "custom-unregistered-model"
    assert data4["routes"]["chat"]["custom"] is True

    # 5. Valid known model without custom -> 200
    valid_req = {
        "routes": {
            "chat": {
                "provider": "mock_prov",
                "model": "mock-standard-model",
                "custom": False,
            },
            "decompose": {
                "provider": "mock_prov",
                "model": "mock-local-model",
                "custom": False,
            },
        }
    }
    r5 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=ctx.headers,
        json=valid_req,
    )
    assert r5.status_code == 200

    # 6. GET routes retrieves stored configuration
    r6 = ctx.client.get(
        f"/api/projects/{PROJECT_ID}/llm/routes", headers=ctx.headers
    )
    assert r6.status_code == 200
    routes = r6.json()["routes"]
    assert routes["chat"]["model"] == "mock-standard-model"
    assert routes["decompose"]["model"] == "mock-local-model"


@pytest.mark.asyncio
async def test_privacy_settings_persisted_and_honored_by_router(ctx: ApiEnv) -> None:
    """Verify privacy settings persistence and enforcement in LLMRouter."""
    # Configure project route: 'chat' -> 'mock-standard-model' (not local)
    routes_req = {
        "routes": {
            "chat": {
                "provider": "mock_prov",
                "model": "mock-standard-model",
            },
            "research": {
                "provider": "mock_prov",
                "model": "mock-training-model",
            },
        }
    }
    r_routes = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=ctx.headers,
        json=routes_req,
    )
    assert r_routes.status_code == 200

    # 1. Enable local_only via PUT privacy
    privacy_req = {
        "local_only": True,
        "acknowledged_providers": [],
    }
    r_priv1 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/privacy",
        headers=ctx.headers,
        json=privacy_req,
    )
    assert r_priv1.status_code == 200
    assert r_priv1.json()["local_only"] is True

    # GET verifies persisted value
    r_get = ctx.client.get(
        f"/api/projects/{PROJECT_ID}/llm/privacy", headers=ctx.headers
    )
    assert r_get.status_code == 200
    assert r_get.json()["local_only"] is True

    # Router complete on 'chat' (model not local) must raise PrivacyBlocked
    with pytest.raises(PrivacyBlocked, match="local_only policy active"):
        await ctx.router.complete(
            PROJECT_ID,
            "chat",
            [LLMMessage(role="user", content="Ping")],
        )

    # 2. Disable local_only, but attempt calling 'research' (tagged free_tier_may_train)
    # without acknowledging mock_prov
    privacy_req2 = {
        "local_only": False,
        "acknowledged_providers": [],
    }
    r_priv2 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/privacy",
        headers=ctx.headers,
        json=privacy_req2,
    )
    assert r_priv2.status_code == 200

    with pytest.raises(PrivacyBlocked, match="free-tier provider may train"):
        await ctx.router.complete(
            PROJECT_ID,
            "research",
            [LLMMessage(role="user", content="Ping")],
        )

    # 3. Acknowledge mock_prov in privacy settings
    privacy_req3 = {
        "local_only": False,
        "acknowledged_providers": ["mock_prov"],
    }
    r_priv3 = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/llm/privacy",
        headers=ctx.headers,
        json=privacy_req3,
    )
    assert r_priv3.status_code == 200

    # Now router complete succeeds
    resp = await ctx.router.complete(
        PROJECT_ID,
        "research",
        [LLMMessage(role="user", content="Ping")],
    )
    assert resp.text == "OK"


def test_llm_test_endpoint_success_and_failure(ctx: ApiEnv) -> None:
    """Verify POST /api/llm/test returns sanitized status, latency, and no raw provider details."""
    # 1. Success
    res_ok = ctx.client.post(
        "/api/llm/test",
        headers=ctx.headers,
        json={"provider": "mock_prov", "model": "mock-standard-model"},
    )
    assert res_ok.status_code == 200
    data_ok = res_ok.json()
    assert data_ok["ok"] is True
    assert data_ok["error_code"] is None
    assert isinstance(data_ok["latency_ms"], int)
    assert data_ok["latency_ms"] >= 0

    # 2. Failure on provider with sensitive exception detail
    res_err = ctx.client.post(
        "/api/llm/test",
        headers=ctx.headers,
        json={"provider": "failing_prov", "model": "mock-standard-model"},
    )
    assert res_err.status_code == 200
    data_err = res_err.json()
    assert data_err["ok"] is False
    assert data_err["error_code"] in {"RATE_LIMITED", "LLM_RATE_LIMITED"}
    assert isinstance(data_err["latency_ms"], int)
    # Never leak sensitive detail in raw JSON
    assert "raw_sensitive_info" not in res_err.text

    # 3. Provider not configured
    res_missing = ctx.client.post(
        "/api/llm/test",
        headers=ctx.headers,
        json={"provider": "unconfigured_prov", "model": "test-model"},
    )
    assert res_missing.status_code == 200
    data_missing = res_missing.json()
    assert data_missing["ok"] is False
    assert data_missing["error_code"] == "PROVIDER_NOT_CONFIGURED"


def test_budget_endpoint(ctx: ApiEnv) -> None:
    """Verify GET /api/projects/{project_id}/llm/budget returns budget status."""
    res = ctx.client.get(
        f"/api/projects/{PROJECT_ID}/llm/budget", headers=ctx.headers
    )
    assert res.status_code == 200
    data = res.json()
    assert "spent_today" in data
    assert "budget" in data
    assert "remaining" in data
    assert "share_used" in data
    assert "warn" in data


def test_build_providers_wires_vault_at_call_time(tmp_path: Path) -> None:
    """Verify build_providers creates all 13 live providers and reads vault dynamically."""
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "factory_vault.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    providers = build_providers(vault)
    expected_names = {
        "anthropic",
        "openai",
        "gemini",
        "deepseek",
        "zhipu",
        "xai",
        "mistral",
        "qwen",
        "groq",
        "openrouter",
        "ollama",
        "codex_cli",
        "claude_cli",
    }
    assert set(providers.keys()) == expected_names

    openai_prov = providers["openai"]
    assert isinstance(openai_prov, OpenAICompatProvider)
    assert callable(openai_prov.key_getter)

    # Key initially missing -> None
    assert openai_prov.key_getter() is None

    # Key set in vault -> dynamically returns new value
    vault.set(VAULT_KEY_NAMES["openai"], "test-key-v1")
    assert openai_prov.key_getter() == "test-key-v1"

    # Key updated in vault -> dynamically returns updated value
    vault.set(VAULT_KEY_NAMES["openai"], "test-key-v2")
    assert openai_prov.key_getter() == "test-key-v2"

    # Key deleted -> dynamically returns None
    vault.delete(VAULT_KEY_NAMES["openai"])
    assert openai_prov.key_getter() is None

    # Ollama is keyless preset
    ollama_prov = providers["ollama"]
    assert isinstance(ollama_prov, OpenAICompatProvider)
    assert ollama_prov.key_getter() is None


def test_custom_endpoint_validation_and_wiring(tmp_path: Path) -> None:
    """Verify validation of custom endpoints: collisions, invalid names, unconfirmed remote."""
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "custom_vault.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    # 1. Collision with built-in provider name
    with pytest.raises(ValidationFailure, match="collides with built-in"):
        CustomEndpoint(name="openai", base_url="http://127.0.0.1:8000")

    with pytest.raises(ValidationFailure, match="collides with built-in"):
        CustomEndpoint(name="ollama", base_url="http://127.0.0.1:8000")

    # 2. Invalid custom endpoint name
    with pytest.raises(ValidationFailure, match="must match"):
        CustomEndpoint(name="INVALID_NAME!", base_url="http://127.0.0.1:8000")

    with pytest.raises(ValidationFailure, match="must match"):
        CustomEndpoint(name="a", base_url="http://127.0.0.1:8000")

    # 3. Unconfirmed remote endpoint rejected by build_providers
    unconfirmed_remote_ep = CustomEndpoint(
        name="custom-remote",
        base_url="https://api.example.com",
        confirmed_remote=False,
    )
    with pytest.raises(PrivacyBlocked, match="remote endpoint requires explicit confirmation"):
        build_providers(vault, custom_endpoints=[unconfirmed_remote_ep])

    # 4. Valid local and confirmed remote custom endpoints
    local_ep = CustomEndpoint(
        name="local-custom",
        base_url="http://127.0.0.1:11434/v1",
        keyless=True,
    )
    confirmed_remote_ep = CustomEndpoint(
        name="remote-custom",
        base_url="https://api.customllm.com/v1",
        vault_key="llm.custom",
        confirmed_remote=True,
    )

    all_providers = build_providers(
        vault, custom_endpoints=[local_ep, confirmed_remote_ep]
    )
    assert "local-custom" in all_providers
    assert "remote-custom" in all_providers

    remote_prov = all_providers["remote-custom"]
    assert isinstance(remote_prov, OpenAICompatProvider)

    # Check key resolution for custom remote endpoint
    vault.set("llm.custom", "custom-secret-key")
    assert remote_prov.key_getter() == "custom-secret-key"


def test_build_router_convenience_wiring(tmp_path: Path) -> None:
    """Verify build_router wires ModelRegistry, providers, and database loaders."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "conv_vault.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    cache_path = tmp_path / "conv_cache.json"
    router = build_router(
        vault=vault,
        session_factory=session_factory,
        cache_path=cache_path,
    )
    assert isinstance(router, LLMRouter)
    assert isinstance(router.registry, ModelRegistry)
    assert "openai" in router.providers
    assert "ollama" in router.providers
