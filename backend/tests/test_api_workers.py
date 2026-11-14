"""Tests for workers and repository hooks API routes."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from keyring.backend import KeyringBackend
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.workers import build_workers_router
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.errors import ExecError
from app.core.safe_exec import ExecResult
from app.core.security import SecretVault
from app.core.types import ProbeResult
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.llm.registry import ModelRegistry
from app.main import create_app
from app.workers import cli_catalog
from app.workers.base import DispatchHandle, TaskPackage, WorkerAdapter, WorkerPoll, WorkerState
from app.workers.registry import AdapterRegistry

PROJECT_ID = "0123456789abcdef0123456789abcdef"
UNKNOWN_PROJECT_ID = "99999999999999999999999999999999"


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


class DummyAdapter(WorkerAdapter):
    """Worker adapter for probing tests."""

    def __init__(self, name: str, *, ok: bool = True, should_raise: bool = False) -> None:
        self.name = name
        self.ok = ok
        self.should_raise = should_raise

    def probe(self) -> ProbeResult:
        if self.should_raise:
            raise RuntimeError(f"Probe failure in {self.name}")
        return ProbeResult(name=self.name, ok=self.ok, detail=f"{self.name}_ready")

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        from datetime import UTC, datetime

        return DispatchHandle(
            handle_id=f"dummy_{self.name}",
            adapter=self.name,
            started_at=datetime.now(UTC),
            pid=None,
            extra={"prompt_path": str(task.prompt_path)},
        )

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="",
            exit_code=0,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        _ = handle
        return


class WorkersApiContext:
    def __init__(
        self,
        client: TestClient,
        auth: TokenAuth,
        vault: SecretVault,
        repo_dir: Path,
        session_factory: sessionmaker[Session],
        saved_priorities: list[list[str]],
    ) -> None:
        self.client = client
        self.auth = auth
        self.vault = vault
        self.repo_dir = repo_dir
        self.session_factory = session_factory
        self.saved_priorities = saved_priorities
        self.headers = {"Authorization": f"Bearer {auth.token}"}


@pytest.fixture
def ctx(tmp_path: Path) -> WorkersApiContext:
    db_file = tmp_path / "test.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(bind=engine)
    session_factory = make_session_factory(engine)

    # Initialize a real git repo
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "TestUser"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("# Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    with session_factory() as session:
        proj = Project(
            id=PROJECT_ID,
            name="Test Workers Project",
            target_repo_path=str(repo_dir),
            base_branch="main",
            spec_markdown="# Spec",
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

    adapter_ok = DummyAdapter("generic_cli", ok=True)
    adapter_err = DummyAdapter("mcp_file", should_raise=True)
    registry = AdapterRegistry(
        {"generic_cli": adapter_ok, "mcp_file": adapter_err},
        priority=["generic_cli", "mcp_file"],
    )

    saved_priorities: list[list[str]] = []

    def save_priority(p: Sequence[str]) -> None:
        saved_priorities.append(list(p))

    settings = Settings(
        allowed_project_roots=[str(tmp_path)],
        worker_priority=["generic_cli", "mcp_file"],
    )

    model_registry = ModelRegistry(
        cache_path=tmp_path / "workers_models_cache.json",
        providers={},
    )

    router = build_workers_router(
        token_auth=auth,
        registry=registry,
        settings_store=lambda: settings,
        save_priority=save_priority,
        vault=vault,
        session_factory=session_factory,
        model_registry=model_registry,
    )

    app = create_app(settings=settings, token_auth=auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    return WorkersApiContext(
        client=client,
        auth=auth,
        vault=vault,
        repo_dir=repo_dir,
        session_factory=session_factory,
        saved_priorities=saved_priorities,
    )


def test_unauthenticated_requests_return_401(ctx: WorkersApiContext) -> None:
    """Verify that every route returns 401 when the Authorization header is missing."""
    routes: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/api/workers/probe", None),
        ("GET", "/api/workers/priority", None),
        ("PUT", "/api/workers/priority", {"priority": ["generic_cli"]}),
        ("GET", "/api/workers/catalog", None),
        ("POST", "/api/workers/claude_code/verify", None),
        ("GET", f"/api/projects/{PROJECT_ID}/workers/config", None),
        (
            "PUT",
            f"/api/projects/{PROJECT_ID}/workers/config",
            {"active_tool_id": "claude_code", "active_model_id": "claude-sonnet-4-5"},
        ),
        ("POST", f"/api/projects/{PROJECT_ID}/hooks/install", None),
        ("POST", f"/api/projects/{PROJECT_ID}/hooks/uninstall", None),
        ("GET", f"/api/projects/{PROJECT_ID}/hooks/status", None),
    ]

    for method, path, json_body in routes:
        if method == "GET":
            resp = ctx.client.get(path)
        elif method == "PUT":
            resp = ctx.client.put(path, json=json_body)
        else:
            resp = ctx.client.post(path, json=json_body)
        assert resp.status_code == 401, f"{method} {path} did not return 401: {resp.text}"


def test_probe_returns_all_adapters_and_survives_raising_adapter(ctx: WorkersApiContext) -> None:
    """GET /api/workers/probe returns probe status for all adapters without raising."""
    resp = ctx.client.get("/api/workers/probe", headers=ctx.headers)
    assert resp.status_code == 200
    data = resp.json()

    assert "generic_cli" in data
    assert data["generic_cli"]["ok"] is True
    assert "generic_cli_ready" in data["generic_cli"]["detail"]

    # Raising adapter handled gracefully
    assert "mcp_file" in data
    assert data["mcp_file"]["ok"] is False


def test_priority_get_put_validation_and_persistence(ctx: WorkersApiContext) -> None:
    """GET/PUT /api/workers/priority tests validation, persistence callback, and updates."""
    # 1. GET current priority
    resp = ctx.client.get("/api/workers/priority", headers=ctx.headers)
    assert resp.status_code == 200
    assert resp.json() == {"priority": ["generic_cli", "mcp_file"]}

    # 2. PUT with unknown adapter returns 400
    resp_unknown = ctx.client.put(
        "/api/workers/priority",
        json={"priority": ["nonexistent_adapter"]},
        headers=ctx.headers,
    )
    assert resp_unknown.status_code == 400

    # 3. PUT with empty priority list returns 422
    resp_empty = ctx.client.put(
        "/api/workers/priority",
        json={"priority": []},
        headers=ctx.headers,
    )
    assert resp_empty.status_code == 422

    # 4. Valid PUT updates priority and triggers callback
    valid_payload = {"priority": ["mcp_file", "generic_cli"]}
    resp_ok = ctx.client.put(
        "/api/workers/priority",
        json=valid_payload,
        headers=ctx.headers,
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json() == {"priority": ["mcp_file", "generic_cli"]}
    assert ctx.saved_priorities == [["mcp_file", "generic_cli"]]


def test_hooks_install_status_uninstall_lifecycle(ctx: WorkersApiContext) -> None:
    """Test full hook lifecycle: install, status, and uninstall with secret hygiene."""
    common_git = ctx.repo_dir / ".git"

    # 1. Install hooks
    resp_install = ctx.client.post(
        f"/api/projects/{PROJECT_ID}/hooks/install",
        headers=ctx.headers,
    )
    assert resp_install.status_code == 200
    install_data = resp_install.json()
    assert "hooks" in install_data

    # Response must NEVER contain secrets
    install_json_str = resp_install.text.lower()
    assert "token" not in install_json_str
    assert "secret" not in install_json_str

    # Hook files and secrets must exist on disk
    hooks_dir = common_git / "hooks"
    assert (hooks_dir / "post-commit").is_file()
    assert (hooks_dir / "pre-push").is_file()
    assert (common_git / "gladron-hmac-secret").is_file()
    assert (common_git / "gladron-push-token").is_file()

    # Secret stored in vault under webhook.<project_id>
    vault_key = f"webhook.{PROJECT_ID}"
    assert ctx.vault.has(vault_key)

    # 2. Status of hooks
    resp_status = ctx.client.get(
        f"/api/projects/{PROJECT_ID}/hooks/status",
        headers=ctx.headers,
    )
    assert resp_status.status_code == 200
    status_data = resp_status.json()
    hooks_by_name = {h["name"]: h for h in status_data["hooks"]}
    assert hooks_by_name["post-commit"]["installed"] is True
    assert hooks_by_name["post-commit"]["managed"] is True
    assert hooks_by_name["pre-push"]["installed"] is True

    # 3. Uninstall hooks
    resp_uninstall = ctx.client.post(
        f"/api/projects/{PROJECT_ID}/hooks/uninstall",
        headers=ctx.headers,
    )
    assert resp_uninstall.status_code == 200

    # Vault secret deleted and files cleaned up
    assert not ctx.vault.has(vault_key)
    assert not (hooks_dir / "post-commit").is_file()
    assert not (hooks_dir / "pre-push").is_file()
    assert not (common_git / "gladron-hmac-secret").is_file()
    assert not (common_git / "gladron-push-token").is_file()


def test_repo_path_outside_allowed_project_roots_returns_400(
    ctx: WorkersApiContext,
    tmp_path: Path,
) -> None:
    """Project with target_repo_path outside allowed_project_roots returns 400."""
    outside_dir = tmp_path.parent / "completely_outside_repo"
    outside_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(outside_dir)], check=True, capture_output=True)

    outside_pid = "55555555555555555555555555555555"
    with ctx.session_factory() as session:
        proj = Project(
            id=outside_pid,
            name="Outside Project",
            target_repo_path=str(outside_dir),
            base_branch="main",
            spec_markdown="# Spec",
            settings_json={},
        )
        session.add(proj)
        session.commit()

    resp = ctx.client.post(
        f"/api/projects/{outside_pid}/hooks/install",
        headers=ctx.headers,
    )
    assert resp.status_code == 400


def test_unknown_project_returns_404(ctx: WorkersApiContext) -> None:
    """Unknown project IDs return 404 for all hook operations."""
    resp_install = ctx.client.post(
        f"/api/projects/{UNKNOWN_PROJECT_ID}/hooks/install",
        headers=ctx.headers,
    )
    assert resp_install.status_code == 404

    resp_status = ctx.client.get(
        f"/api/projects/{UNKNOWN_PROJECT_ID}/hooks/status",
        headers=ctx.headers,
    )
    assert resp_status.status_code == 404

    resp_uninstall = ctx.client.post(
        f"/api/projects/{UNKNOWN_PROJECT_ID}/hooks/uninstall",
        headers=ctx.headers,
    )
    assert resp_uninstall.status_code == 404


def test_workers_catalog_lists_six_tools_models_pricing_and_setup_guide(
    ctx: WorkersApiContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/workers/catalog returns all 6 CLI tools with 5-step setup and priced models."""
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)

    resp = ctx.client.get("/api/workers/catalog", headers=ctx.headers)
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data["synced_at"], str) and data["synced_at"]

    tools = data["tools"]
    expected_ids = ["opencode", "claude_code", "antigravity", "codex", "gemini_cli", "aider"]
    assert [t["tool_id"] for t in tools] == expected_ids

    by_id = {t["tool_id"]: t for t in tools}
    assert by_id["antigravity"]["binary_names"] == ["agy", "antigravity"]
    assert by_id["antigravity"]["default_model"] == "gemini-3.8-flash"
    assert by_id["claude_code"]["env_var_name"] == "ANTHROPIC_API_KEY"
    assert by_id["aider"]["setup_steps"][0]["command"] == "uv --version"
    assert by_id["aider"]["setup_steps"][1]["command"] == "uv tool install aider-chat"

    for tool_id, tool in by_id.items():
        steps = tool["setup_steps"]
        assert len(steps) == 5, f"Expected 5 setup steps for {tool_id}"
        assert [s["step_number"] for s in steps] == [1, 2, 3, 4, 5]
        assert tool["env_var_name"] in steps[2]["command"]
        assert "hooks install" in steps[3]["command"]
        assert f"{tool['binary_names'][0]} --version" == steps[4]["command"]

        models = tool["available_models"]
        assert len(models) >= 1, f"Expected live models for {tool_id}"
        for m in models:
            assert isinstance(m["input_price_per_mtok"], float)
            assert isinstance(m["output_price_per_mtok"], float)
            assert isinstance(m["context_window"], int) and m["context_window"] > 0
            assert m["brand"] == m["provider"]
        assert any(m["id"] == tool["default_model"] and m["recommended"] for m in models)


def test_verify_cli_tool_detects_binary_handles_errors_and_404s_unknown(
    ctx: WorkersApiContext, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """POST /api/workers/{tool_id}/verify probes versions cleanly and 404s unknown tools."""
    claude_bin = str(tmp_path / "claude.exe")
    opencode_bin = str(tmp_path / "opencode.exe")

    def fake_which(cmd: str) -> str | None:
        if cmd == "claude":
            return claude_bin
        if cmd == "opencode":
            return opencode_bin
        return None

    def fake_safe_run(args: Sequence[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        assert timeout_s == 5.0
        assert cwd.is_dir()
        if str(Path(opencode_bin)) in args[0]:
            raise ExecError("shim crashed")
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="claude 2.1.0\n",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.05,
        )

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(cli_catalog, "safe_run", fake_safe_run)

    # Installed tool with valid --version output
    res_ok = ctx.client.post("/api/workers/claude_code/verify", headers=ctx.headers)
    assert res_ok.status_code == 200
    body_ok = res_ok.json()
    assert body_ok["ready"] is True
    assert body_ok["tool"]["installed"] is True
    assert body_ok["tool"]["version"] == "claude 2.1.0"
    assert "claude 2.1.0" in body_ok["diagnostic"]

    # Installed binary whose --version invocation raises ExecError degrades gracefully
    res_err = ctx.client.post("/api/workers/opencode/verify", headers=ctx.headers)
    assert res_err.status_code == 200
    assert res_err.json()["ready"] is True
    assert res_err.json()["tool"]["version"] is None

    # Missing binary reports ready=False cleanly
    res_missing = ctx.client.post("/api/workers/codex/verify", headers=ctx.headers)
    assert res_missing.status_code == 200
    assert res_missing.json()["ready"] is False
    assert res_missing.json()["tool"]["installed"] is False

    # Unknown tool_id returns 404
    res_404 = ctx.client.post("/api/workers/unknown_tool/verify", headers=ctx.headers)
    assert res_404.status_code == 404


def test_project_worker_config_get_put_round_trip_and_validation(ctx: WorkersApiContext) -> None:
    """GET/PUT /api/projects/{project_id}/workers/config persists to DB and validates inputs."""
    # Default config when unset
    get_default = ctx.client.get(f"/api/projects/{PROJECT_ID}/workers/config", headers=ctx.headers)
    assert get_default.status_code == 200
    default_body = get_default.json()
    assert default_body["project_id"] == PROJECT_ID
    assert default_body["active_tool_id"] == "claude_code"
    assert default_body["active_model_id"] == "claude-sonnet-4-5"
    assert default_body["auto_sync_models"] is True
    assert isinstance(default_body["updated_at"], str) and default_body["updated_at"]

    # Update active tool and model and verify persistence in SQLite + GET response
    put_res = ctx.client.put(
        f"/api/projects/{PROJECT_ID}/workers/config",
        json={
            "active_tool_id": "antigravity",
            "active_model_id": "gemini-3.8-flash",
            "auto_sync_models": False,
        },
        headers=ctx.headers,
    )
    assert put_res.status_code == 200
    put_body = put_res.json()
    assert put_body["active_tool_id"] == "antigravity"
    assert put_body["active_model_id"] == "gemini-3.8-flash"
    assert put_body["auto_sync_models"] is False

    get_updated = ctx.client.get(f"/api/projects/{PROJECT_ID}/workers/config", headers=ctx.headers)
    assert get_updated.status_code == 200
    assert get_updated.json()["active_tool_id"] == "antigravity"
    assert get_updated.json()["active_model_id"] == "gemini-3.8-flash"
    assert get_updated.json()["auto_sync_models"] is False

    with ctx.session_factory() as session:
        proj = session.get(Project, PROJECT_ID)
        assert proj is not None
        assert proj.settings_json["cli_worker"]["active_tool_id"] == "antigravity"
        assert proj.settings_json["cli_worker"]["active_model_id"] == "gemini-3.8-flash"

    # In-memory fallback still works cleanly for a valid project_id absent from DB
    put_fallback = ctx.client.put(
        f"/api/projects/{UNKNOWN_PROJECT_ID}/workers/config",
        json={"active_tool_id": "aider", "active_model_id": "gpt-4o"},
        headers=ctx.headers,
    )
    assert put_fallback.status_code == 200
    get_fallback = ctx.client.get(
        f"/api/projects/{UNKNOWN_PROJECT_ID}/workers/config",
        headers=ctx.headers,
    )
    assert get_fallback.status_code == 200
    assert get_fallback.json()["active_tool_id"] == "aider"
    assert get_fallback.json()["active_model_id"] == "gpt-4o"

    # Validation errors return 400
    assert (
        ctx.client.get("/api/projects/not-a-valid-hex-id/workers/config", headers=ctx.headers)
    ).status_code == 400
    assert (
        ctx.client.put(
            f"/api/projects/{PROJECT_ID}/workers/config",
            json={"active_tool_id": "bad_cli", "active_model_id": "gpt-4o"},
            headers=ctx.headers,
        )
    ).status_code == 400
    assert (
        ctx.client.put(
            f"/api/projects/{PROJECT_ID}/workers/config",
            json={"active_tool_id": "codex", "active_model_id": "   "},
            headers=ctx.headers,
        )
    ).status_code == 400


def test_build_workers_router_without_model_registry_uses_default_seed_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calling build_workers_router without model_registry still serves live seed models."""
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    engine = make_engine(tmp_path / "default_reg.db")
    Base.metadata.create_all(bind=engine)
    session_factory = make_session_factory(engine)
    auth = TokenAuth()
    vault = SecretVault(
        index_path=tmp_path / "vault.json",
        backend=InMemoryKeyring(),
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )
    registry = AdapterRegistry(
        {"generic_cli": DummyAdapter("generic_cli")},
        priority=["generic_cli"],
    )
    settings = Settings(allowed_project_roots=[str(tmp_path)], worker_priority=["generic_cli"])
    router = build_workers_router(
        token_auth=auth,
        registry=registry,
        settings_store=lambda: settings,
        save_priority=lambda _p: None,
        vault=vault,
        session_factory=session_factory,
    )
    client = TestClient(
        create_app(settings=settings, token_auth=auth, routers=[router]),
        base_url="http://127.0.0.1:8420",
    )
    res = client.get("/api/workers/catalog", headers={"Authorization": f"Bearer {auth.token}"})
    assert res.status_code == 200
    assert len(res.json()["tools"]) == 6
