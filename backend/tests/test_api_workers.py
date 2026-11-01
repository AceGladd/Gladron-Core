"""Tests for workers and repository hooks API routes."""

from __future__ import annotations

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
from app.core.security import SecretVault
from app.core.types import ProbeResult
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.main import create_app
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

    router = build_workers_router(
        token_auth=auth,
        registry=registry,
        settings_store=lambda: settings,
        save_priority=save_priority,
        vault=vault,
        session_factory=session_factory,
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
