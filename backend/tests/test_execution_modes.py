"""Tests for runtime global & per-project execution modes and vendor isolation."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path

from keyring.backend import KeyringBackend
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.llm import build_llm_router
from app.core.auth import TokenAuth
from app.core.config import ExecutionMode, Settings
from app.core.security import SecretVault
from app.core.types import ProbeResult
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.llm.execution_mode import (
    configured_api_brands,
    evaluate_execution_mode_preflight,
    resolve_mode_default_routes,
    resolve_project_execution_mode,
)
from app.llm.factory import PROVIDER_BRANDS, VAULT_KEY_NAMES
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    ProviderClient,
    Usage,
)
from app.main import create_app
from app.workers.base import DispatchHandle, TaskPackage, WorkerAdapter, WorkerPoll, WorkerState
from app.workers.registry import AdapterRegistry

PROJECT_ID = "0123456789abcdef0123456789abcdef"


class InMemoryKeyring(KeyringBackend):
    """Offline keyring backend for execution-mode Vault tests."""

    priority = 1

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._store.pop((service, username), None)


class StubProvider(ProviderClient):
    """Minimal offline ProviderClient stub."""

    def __init__(
        self,
        name: str,
        models: list[ModelInfo] | None = None,
        *,
        keyless: bool = False,
        cli_provider: bool = False,
        available: bool = True,
    ) -> None:
        self.name = name
        self.keyless = keyless
        self.cli_provider = cli_provider
        self._available = available
        self._models = list(models) if models is not None else []

    def is_available(self) -> bool:
        return self._available

    async def list_models(self) -> list[ModelInfo]:
        return list(self._models)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="ok",
            usage=Usage(tokens_in=4, tokens_out=2),
            model=request.model,
            provider=self.name,
        )


class StubWorkerAdapter(WorkerAdapter):
    """Offline WorkerAdapter stub for probing readiness."""

    def __init__(self, name: str, *, ok: bool = True) -> None:
        self.name = name
        self.ok = ok

    def probe(self) -> ProbeResult:
        detail = f"{self.name} v1.0.0" if self.ok else f"{self.name} binary not installed"
        return ProbeResult(name=self.name, ok=self.ok, detail=detail)

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        raise AssertionError(f"dispatch should not be called in {self.name}")

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        _ = handle
        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="",
            exit_code=0,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        _ = handle


@dataclass(slots=True)
class ModeTestEnv:
    client: TestClient
    headers: dict[str, str]
    vault: SecretVault
    session_factory: sessionmaker[Session]
    saved_modes: list[ExecutionMode]
    worker_adapter: StubWorkerAdapter
    providers: dict[str, ProviderClient]
    registry: ModelRegistry


def _make_env(
    tmp_path: Path,
    *,
    initial_mode: ExecutionMode = "hybrid",
    cli_worker_ok: bool = True,
) -> ModeTestEnv:
    engine = make_engine(tmp_path / "modes.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    with session_factory() as session:
        session.add(
            Project(
                id=PROJECT_ID,
                name="Mode Test Project",
                target_repo_path=str(tmp_path / "repo"),
                settings_json={},
            )
        )
        session.commit()

    vault = SecretVault(
        index_path=tmp_path / "vault.json",
        backend=InMemoryKeyring(),
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    cli_models = [
        ModelInfo(
            id="claude-sonnet-4-6",
            provider="antigravity_cli",
            context_window=200000,
            tags=["coding", "reasoning", "cli_session"],
        ),
        ModelInfo(
            id="gemini-2.5-flash",
            provider="antigravity_cli",
            context_window=1000000,
            tags=["fast", "cheap", "cli_session"],
        ),
    ]
    openai_models = [
        ModelInfo(
            id="gpt-4o",
            provider="openai",
            context_window=128000,
            tags=["coding"],
        )
    ]
    providers: dict[str, ProviderClient] = {
        "antigravity_cli": StubProvider(
            "antigravity_cli",
            cli_models,
            keyless=True,
            cli_provider=True,
            available=True,
        ),
        "openai": StubProvider("openai", openai_models),
    }

    cache_path = tmp_path / "models.json"
    all_models = [*cli_models, *openai_models]
    cache_path.write_text(
        json.dumps(
            {
                "fetched_at": {"antigravity_cli": 1000.0, "openai": 1000.0},
                "models": [m.model_dump() for m in all_models],
            }
        ),
        encoding="utf-8",
    )
    registry = ModelRegistry(cache_path=cache_path, providers=providers)

    worker_adapter = StubWorkerAdapter("agy_headless", ok=cli_worker_ok)
    worker_registry = AdapterRegistry(
        {"agy_headless": worker_adapter},
        priority=["agy_headless"],
        aliases={"antigravity": "agy_headless"},
    )

    state_holder: list[Settings] = [Settings(execution_mode=initial_mode)]
    saved_modes: list[ExecutionMode] = []

    def _save_mode(new_mode: ExecutionMode) -> None:
        saved_modes.append(new_mode)
        state_dict = state_holder[0].model_dump()
        state_dict["execution_mode"] = new_mode
        state_holder[0] = Settings(**state_dict)

    from app.llm.factory import load_routes_from_db, load_settings_from_db

    llm_router = LLMRouter(
        providers=providers,
        registry=registry,
        session_factory=session_factory,
        routes_for=lambda pid: load_routes_from_db(session_factory, pid),
        settings_for=lambda pid: load_settings_from_db(session_factory, pid),
    )

    token_auth = TokenAuth()
    api_router = build_llm_router(
        token_auth=token_auth,
        registry=registry,
        router=llm_router,
        providers=providers,
        session_factory=session_factory,
        vault=vault,
        settings_store=lambda: state_holder[0],
        save_execution_mode=_save_mode,
        worker_registry=worker_registry,
    )
    app = create_app(settings=state_holder[0], routers=[api_router], token_auth=token_auth)
    return ModeTestEnv(
        client=TestClient(app, base_url="http://127.0.0.1:8420"),
        headers={"Authorization": f"Bearer {token_auth.token}"},
        vault=vault,
        session_factory=session_factory,
        saved_modes=saved_modes,
        worker_adapter=worker_adapter,
        providers=providers,
        registry=registry,
    )


def test_global_execution_mode_switches_at_runtime_without_restart(tmp_path: Path) -> None:
    """Verify GET/PUT /api/llm/execution-mode updates mode & effective project routes live."""
    env = _make_env(tmp_path, initial_mode="hybrid")

    res0 = env.client.get("/api/llm/execution-mode", headers=env.headers)
    assert res0.status_code == 200
    assert res0.json()["mode"] == "hybrid"
    assert res0.json()["available_modes"] == ["cli", "direct_api", "hybrid"]
    assert res0.json()["available_cli_providers"] == ["antigravity_cli"]

    # Switch globally to direct_api with no vault keys -> preflight must block cleanly
    res_put = env.client.put(
        "/api/llm/execution-mode",
        headers=env.headers,
        json={"mode": "direct_api"},
    )
    assert res_put.status_code == 200
    assert res_put.json()["mode"] == "direct_api"
    assert env.saved_modes == ["direct_api"]

    routes_direct = env.client.get(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=env.headers,
    ).json()
    assert routes_direct["execution_mode"] == "direct_api"
    assert routes_direct["default_source"] == "unset"
    assert routes_direct["effective_routes"] == {}

    # Switch globally to cli -> auto-routes to CLI immediately without restart
    res_cli = env.client.put(
        "/api/llm/execution-mode",
        headers=env.headers,
        json={"mode": "cli"},
    )
    assert res_cli.status_code == 200
    assert res_cli.json()["mode"] == "cli"
    routes_cli = env.client.get(
        f"/api/projects/{PROJECT_ID}/llm/routes",
        headers=env.headers,
    ).json()
    assert routes_cli["execution_mode"] == "cli"
    assert routes_cli["default_source"] == "antigravity_cli"
    assert routes_cli["effective_routes"]["decompose"]["provider"] == "antigravity_cli"


def test_per_project_mode_override_and_direct_api_strict_key_gate(tmp_path: Path) -> None:
    """Verify per-project override, use_global reset, and strict direct_api key gating."""
    env = _make_env(tmp_path, initial_mode="cli", cli_worker_ok=True)

    # Inherited global 'cli' mode is ready with 0 API keys
    pref0 = env.client.get(
        f"/api/projects/{PROJECT_ID}/execution-mode",
        headers=env.headers,
    ).json()
    assert pref0["mode"] == "cli"
    assert pref0["source"] == "global"
    assert pref0["preflight"]["ready"] is True
    assert pref0["preflight"]["status"] == "ready"
    assert pref0["preflight"]["active_cli_provider"] == "antigravity_cli"

    # Override project to direct_api -> strictly requires Vault API key even if CLI exists
    over_res = env.client.put(
        f"/api/projects/{PROJECT_ID}/execution-mode",
        headers=env.headers,
        json={"mode": "direct_api"},
    )
    assert over_res.status_code == 200
    over_data = over_res.json()
    assert over_data["mode"] == "direct_api"
    assert over_data["source"] == "project"
    assert over_data["preflight"]["ready"] is False
    assert over_data["preflight"]["status"] == "action_required"
    assert len(over_data["preflight"]["missing_requirements"]) >= 1

    # Preflight endpoint reflects exact same blocker
    pf_blocked = env.client.get(
        f"/api/projects/{PROJECT_ID}/execution-mode/preflight",
        headers=env.headers,
    )
    assert pf_blocked.status_code == 200
    assert pf_blocked.json()["ready"] is False

    # Add an API key in Vault -> direct_api preflight becomes ready immediately
    env.vault.set(VAULT_KEY_NAMES["openai"], "sk-test-1234567890")
    assert configured_api_brands(env.vault, VAULT_KEY_NAMES) == ["openai"]
    pf_ready = env.client.get(
        f"/api/projects/{PROJECT_ID}/execution-mode/preflight",
        headers=env.headers,
    )
    assert pf_ready.status_code == 200
    assert pf_ready.json()["ready"] is True
    assert pf_ready.json()["configured_api_providers"] == ["openai"]

    # Reset back to global mode
    reset_res = env.client.put(
        f"/api/projects/{PROJECT_ID}/execution-mode",
        headers=env.headers,
        json={"use_global": True},
    )
    assert reset_res.status_code == 200
    assert reset_res.json()["mode"] == "cli"
    assert reset_res.json()["source"] == "global"


def test_project_execution_mode_validation_errors(tmp_path: Path) -> None:
    """Verify invalid CLI provider or empty mode updates are rejected cleanly."""
    env = _make_env(tmp_path)

    bad_empty = env.client.put(
        f"/api/projects/{PROJECT_ID}/execution-mode",
        headers=env.headers,
        json={"use_global": False},
    )
    assert bad_empty.status_code == 400

    bad_cli = env.client.put(
        f"/api/projects/{PROJECT_ID}/execution-mode",
        headers=env.headers,
        json={"mode": "cli", "cli_provider": "nonexistent_cli"},
    )
    assert bad_cli.status_code == 400


def test_cli_mode_preflight_reports_missing_worker_binary(tmp_path: Path) -> None:
    """Verify cli preflight detects unavailable CLI worker binary with clear requirements."""
    env = _make_env(tmp_path, initial_mode="cli", cli_worker_ok=False)

    pf = env.client.get(
        f"/api/projects/{PROJECT_ID}/execution-mode/preflight",
        headers=env.headers,
    ).json()
    assert pf["mode"] == "cli"
    assert pf["ready"] is False
    assert pf["status"] == "action_required"
    assert any("CLI" in item or "agy" in item.lower() for item in pf["missing_requirements"])

    # Also validate resolve_project_execution_mode & resolve_mode_default_routes directly
    resolved_mode, src, _pref = resolve_project_execution_mode(
        {"execution": {"mode": "direct_api"}},
        global_mode="hybrid",
    )
    assert (resolved_mode, src) == ("direct_api", "project")

    routes_direct, source_direct = resolve_mode_default_routes(
        s_json={"execution_mode": "direct_api"},
        vault=env.vault,
        providers=env.providers,
        brands=PROVIDER_BRANDS,
        vault_key_names=VAULT_KEY_NAMES,
        models=env.registry.list(),
        global_mode="cli",
    )
    assert routes_direct == {}
    assert source_direct == "direct_api"

    direct_preflight = evaluate_execution_mode_preflight(
        s_json={},
        global_mode="hybrid",
        vault=env.vault,
        providers=env.providers,
        brands=PROVIDER_BRANDS,
        vault_key_names=VAULT_KEY_NAMES,
        worker_probes={"agy_headless": ProbeResult(name="agy_headless", ok=True, detail="ok")},
    )
    assert direct_preflight.ready is True


def test_router_and_execution_mode_remain_vendor_agnostic() -> None:
    """Guard architecture isolation: router.py and execution_mode.py contain zero antigravity refs."""
    backend_llm = Path(__file__).resolve().parents[1] / "app" / "llm"
    for filename in ("router.py", "execution_mode.py"):
        src_path = backend_llm / filename
        text = src_path.read_text(encoding="utf-8")
        lowered = text.lower()
        assert "antigravity" not in lowered, f"{filename} must not reference antigravity"
        assert "agy_headless" not in lowered, f"{filename} must not reference agy_headless"

        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "antigravity" not in node.module.lower()
