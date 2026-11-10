"""Tests for workspace roots, folder inspection, brownfield onboarding, and analysis."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

import app.core.workspace as workspace_module
from app.api.control import build_control_router
from app.api.workspace import ANALYSIS_FILE, build_workspace_router
from app.codemap.freshness import MapResult
from app.codemap.provider import GraphSummary
from app.core.auth import TokenAuth
from app.core.config import Settings, load_settings
from app.core.enums import RunState
from app.core.errors import ValidationFailure
from app.core.ids import new_id
from app.core.triage import Commander
from app.core.workspace import (
    FolderInspection,
    WorkspaceRoots,
    check_user_folder,
    inspect_folder,
)
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.main import create_app
from app.memory.brain_store import BrainStore

AUTH_TOKEN = "0" * 32
AUTH_HEADER = {"Authorization": f"Bearer {AUTH_TOKEN}"}

DENY_VARS = (
    "WINDIR",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramData",
    "APPDATA",
    "LOCALAPPDATA",
    "GLADRON_DATA_DIR",
)


class FakeMapManager:
    """Deterministic stand-in for `MapManager.build_trusted`."""

    def __init__(
        self,
        *,
        summary: GraphSummary | None = None,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, Path, str, bool]] = []
        self._summary = summary
        self._error = error

    async def build_trusted(
        self,
        project_id: str,
        checkout: Path,
        commit: str,
        *,
        incremental: bool = True,
    ) -> MapResult:
        self.calls.append((project_id, Path(checkout), commit, incremental))
        if self._error is not None:
            raise self._error
        return MapResult(
            ok=True,
            provider="fake",
            degraded=False,
            commit=commit,
            out_dir=None,
            summary=self._summary,
            message="ok",
        )


@pytest.fixture
def db_session_factory() -> sessionmaker[Session]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


@pytest.fixture
def token_auth() -> TokenAuth:
    return TokenAuth(AUTH_TOKEN)


@pytest.fixture
def deny_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Point every OS deny-list variable at an isolated directory tree."""
    values: dict[str, Path] = {
        "WINDIR": tmp_path / "Deny" / "Windows",
        "ProgramFiles": tmp_path / "Deny" / "Program Files",
        "ProgramFiles(x86)": tmp_path / "Deny" / "Program Files (x86)",
        "ProgramData": tmp_path / "Deny" / "ProgramData",
        "APPDATA": tmp_path / "Deny" / "Roaming",
        "LOCALAPPDATA": tmp_path / "Deny" / "Local",
        "GLADRON_DATA_DIR": tmp_path / "Deny" / "Gladron",
    }
    for name, value in values.items():
        value.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(value))
    return values


@pytest.fixture
def workspace_roots(tmp_path: Path) -> WorkspaceRoots:
    return WorkspaceRoots(Settings(), data_dir=tmp_path / "appdata")


def _make_client(token_auth: TokenAuth, routers: Sequence[Any]) -> TestClient:
    app = create_app(settings=Settings(), token_auth=token_auth, routers=routers)
    return TestClient(app, base_url="http://127.0.0.1:8420")


def _workspace_client(
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    roots: WorkspaceRoots,
    map_manager: FakeMapManager,
    tmp_path: Path,
    picker: Any = None,
) -> TestClient:
    router = build_workspace_router(
        token_auth=token_auth,
        roots=roots,
        session_factory=session_factory,
        map_manager=map_manager,
        brain_for=lambda pid: BrainStore(tmp_path / "brain_data"),
        folder_picker=picker,
    )
    return _make_client(token_auth, [router])


def _git(args: Sequence[str], cwd: Path) -> None:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _make_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init"], repo)
    _git(["add", "-A"], repo)
    _git(
        [
            "-c",
            "user.name=Gladron Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "init",
        ],
        repo,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert head.returncode == 0, head.stderr
    return head.stdout.strip()


def _make_junction(link: Path, target: Path) -> None:
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        link.symlink_to(target, target_is_directory=True)


def _insert_project(
    session_factory: sessionmaker[Session],
    *,
    repo: Path,
    onboarding: dict[str, object] | None = None,
) -> str:
    pid = new_id()
    settings_json: dict[str, object] = {}
    if onboarding is not None:
        settings_json["onboarding"] = onboarding
    with session_scope(session_factory) as session:
        session.add(
            models_core.Project(
                id=pid,
                name="Existing Codebase",
                target_repo_path=str(repo),
                base_branch="main",
                run_state=RunState.IDLE,
                run_version=1,
                auto_pilot=False,
                settings_json=settings_json,
            )
        )
    return pid


# ==============================================================================
# check_user_folder deny matrix
# ==============================================================================


def test_check_user_folder_deny_matrix(
    tmp_path: Path,
    deny_env: dict[str, Path],
) -> None:
    reserved = tmp_path / "Work" / "CON" / "src"
    cases: list[tuple[str, str]] = [
        ("empty", ""),
        ("whitespace", "   "),
        ("nul", f"{tmp_path}\\folder\x00name"),
        ("unc", r"\\server\share\project"),
        ("device", r"\\?\C:\Temp\project"),
        ("relative", "relative\\project"),
        ("drive_root", "C:\\"),
        ("reserved", str(reserved)),
        ("windows", str(deny_env["WINDIR"] / "System32")),
        ("program_files", str(deny_env["ProgramFiles"] / "app")),
        ("program_files_x86", str(deny_env["ProgramFiles(x86)"] / "app")),
        ("program_data", str(deny_env["ProgramData"] / "app")),
        ("appdata", str(deny_env["APPDATA"] / "app")),
        ("localappdata", str(deny_env["LOCALAPPDATA"] / "app")),
        ("gladron_data", str(deny_env["GLADRON_DATA_DIR"] / "projects")),
    ]
    for label, raw in cases:
        with pytest.raises(ValidationFailure) as excinfo:
            check_user_folder(raw)
        assert str(excinfo.value), label
        assert excinfo.value.code == "VALIDATION_FAILURE"


def test_check_user_folder_rejects_junction_escaping_into_denied_dir(
    tmp_path: Path,
    deny_env: dict[str, Path],
) -> None:
    target = deny_env["LOCALAPPDATA"] / "toolchain"
    target.mkdir(parents=True, exist_ok=True)
    link = tmp_path / "escape_link"
    _make_junction(link, target)

    assert link.is_dir()
    with pytest.raises(ValidationFailure) as excinfo:
        check_user_folder(str(link))
    assert "LOCALAPPDATA" in str(excinfo.value)


def test_check_user_folder_accepts_user_folder(
    tmp_path: Path,
    deny_env: dict[str, Path],
) -> None:
    assert deny_env
    folder = tmp_path / "Work" / "My Project"
    folder.mkdir(parents=True, exist_ok=True)

    resolved = check_user_folder(str(folder))
    assert resolved == folder.resolve()
    # Case-insensitive comparison must not turn a valid folder into a denial.
    assert check_user_folder(str(folder).upper()) == folder.resolve()


# ==============================================================================
# WorkspaceRoots sequence and persistence
# ==============================================================================


def test_workspace_roots_is_sequence_and_persists_add(
    tmp_path: Path,
    deny_env: dict[str, Path],
) -> None:
    assert deny_env
    data_dir = tmp_path / "appdata"
    roots = WorkspaceRoots(Settings(), data_dir=data_dir)
    assert len(roots) >= 2
    assert isinstance(roots[0], Path)
    assert list(iter(roots)) == [roots[index] for index in range(len(roots))]

    folder = tmp_path / "Work" / "Project A"
    folder.mkdir(parents=True, exist_ok=True)
    added = roots.add(folder)

    assert added == folder.resolve()
    assert added in roots
    saved = load_settings(data_dir)
    assert saved.allowed_project_roots == [str(added)]

    reloaded = WorkspaceRoots(saved, data_dir=data_dir)
    assert added in reloaded


def test_workspace_roots_rejects_denied_add(
    tmp_path: Path,
    deny_env: dict[str, Path],
) -> None:
    roots = WorkspaceRoots(Settings(), data_dir=tmp_path / "appdata")
    with pytest.raises(ValidationFailure):
        roots.add(deny_env["APPDATA"] / "project")
    assert not (tmp_path / "appdata" / "settings.toml").exists()


# ==============================================================================
# inspect_folder
# ==============================================================================


def test_inspect_folder_missing_and_empty(tmp_path: Path) -> None:
    missing = inspect_folder(tmp_path / "does-not-exist")
    assert missing.exists is False
    assert missing.is_empty is True
    assert missing.file_count == 0
    assert missing.truncated is False

    empty = tmp_path / "empty"
    empty.mkdir()
    inspection = inspect_folder(empty)
    assert inspection.exists is True
    assert inspection.is_empty is True
    assert inspection.has_git is False
    assert inspection.languages == {}
    assert inspection.manifests == ()
    assert inspection.size_bytes == 0


def test_inspect_folder_ignores_metadata_for_emptiness(tmp_path: Path) -> None:
    folder = tmp_path / "metadata-only"
    folder.mkdir()
    (folder / ".git").mkdir()
    (folder / ".gladron_brain").mkdir()
    (folder / "Thumbs.db").write_bytes(b"x")
    (folder / "desktop.ini").write_text("[x]\n", encoding="utf-8")
    (folder / ".DS_Store").write_bytes(b"x")

    inspection = inspect_folder(folder)
    assert inspection.is_empty is True
    assert inspection.file_count == 0
    assert inspection.has_git is True


def test_inspect_folder_collects_languages_manifests_and_skips_vendor_dirs(tmp_path: Path) -> None:
    folder = tmp_path / "populated"
    (folder / "src").mkdir(parents=True)
    (folder / "sub").mkdir()
    (folder / "node_modules" / "pkg").mkdir(parents=True)
    (folder / "src" / "a.py").write_text("print('a')\n", encoding="utf-8")
    (folder / "src" / "b.py").write_text("print('b')\n", encoding="utf-8")
    (folder / "src" / "c.ts").write_text("export const c = 1;\n", encoding="utf-8")
    (folder / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (folder / "sub" / "package.json").write_text("{}\n", encoding="utf-8")
    (folder / "node_modules" / "pkg" / "skip.js").write_text("x\n", encoding="utf-8")

    inspection = inspect_folder(folder)
    assert inspection.is_empty is False
    assert inspection.has_git is False
    assert inspection.languages == {"Python": 2, "TypeScript": 1}
    assert inspection.manifests == ("pyproject.toml", "sub/package.json")
    assert inspection.file_count == 5
    assert inspection.size_bytes > 0
    assert inspection.truncated is False


def test_inspect_folder_entry_limit_marks_truncated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "many"
    folder.mkdir()
    for index in range(10):
        (folder / f"file_{index}.py").write_text("x\n", encoding="utf-8")

    monkeypatch.setattr(workspace_module, "MAX_ENTRIES", 4)
    inspection = inspect_folder(folder)
    assert inspection.truncated is True
    assert inspection.file_count <= 4


def test_inspect_folder_time_budget_marks_truncated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "budget"
    folder.mkdir()
    (folder / "a.py").write_text("x\n", encoding="utf-8")

    monkeypatch.setattr(workspace_module, "TIME_BUDGET_S", 0.0)
    inspection = inspect_folder(folder)
    assert inspection.truncated is True
    assert inspection.file_count == 0


def test_inspect_folder_depth_limit_marks_truncated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deep = tmp_path / "deep" / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "leaf.py").write_text("x\n", encoding="utf-8")

    monkeypatch.setattr(workspace_module, "MAX_DEPTH", 1)
    inspection = inspect_folder(tmp_path / "deep")
    assert inspection.truncated is True
    assert inspection.file_count == 0


def test_inspect_folder_dataclass_is_frozen() -> None:
    inspection = FolderInspection(
        exists=True,
        is_empty=True,
        file_count=0,
        truncated=False,
        has_git=False,
    )
    with pytest.raises(AttributeError):
        inspection.exists = False  # type: ignore[misc]  # frozen dataclass rejects assignment


# ==============================================================================
# Control API: empty vs populated project folders
# ==============================================================================


class _FakeCommander:
    """Commander double that accepts no control command."""

    def start(self, pid: str, *, actor: Any) -> Any:
        raise AssertionError("control command not expected")


@pytest.fixture
def control_client(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> TestClient:
    router = build_control_router(
        token_auth=token_auth,
        commander=cast(Commander, _FakeCommander()),
        session_factory=db_session_factory,
        allowed_project_roots=[tmp_path],
    )
    return _make_client(token_auth, [router])


def test_create_project_on_populated_folder_writes_nothing(
    control_client: TestClient,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "existing"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    before = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*"))

    response = control_client.post(
        "/api/projects",
        headers=AUTH_HEADER,
        json={"name": "Existing", "repo_path": str(folder), "base_branch": "main"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["onboarding_status"] == "pending_approval"
    assert body["is_existing_codebase"] is True

    after = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*"))
    assert after == before
    assert not (folder / ".gladron_brain").exists()


def test_create_project_on_empty_folder_creates_brain(
    control_client: TestClient,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "brand-new"
    folder.mkdir()

    response = control_client.post(
        "/api/projects",
        headers=AUTH_HEADER,
        json={"name": "New", "repo_path": str(folder), "base_branch": "main"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["onboarding_status"] == "ready"
    assert body["is_existing_codebase"] is False
    assert (folder / ".gladron_brain").is_dir()


# ==============================================================================
# Workspace API: picker, inspection, roots
# ==============================================================================


def test_workspace_pick_folder_injectable(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    selected = workspace_roots[0] / "picked"
    selected.mkdir(parents=True, exist_ok=True)
    client = _workspace_client(
        token_auth,
        db_session_factory,
        workspace_roots,
        FakeMapManager(),
        tmp_path,
        picker=lambda: selected,
    )

    response = client.post("/api/workspace/pick-folder", headers=AUTH_HEADER)
    assert response.status_code == 200
    assert response.json() == {"cancelled": False, "path": str(selected.resolve())}

    unauth = client.post("/api/workspace/pick-folder")
    assert unauth.status_code == 401


def test_workspace_pick_folder_cancelled(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    client = _workspace_client(
        token_auth,
        db_session_factory,
        workspace_roots,
        FakeMapManager(),
        tmp_path,
        picker=lambda: None,
    )
    response = client.post("/api/workspace/pick-folder", headers=AUTH_HEADER)
    assert response.status_code == 200
    assert response.json() == {"cancelled": True, "path": None}


def test_workspace_inspect_reports_approval_requirement(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    client = _workspace_client(
        token_auth, db_session_factory, workspace_roots, FakeMapManager(), tmp_path
    )
    populated = workspace_roots[0] / "populated"
    populated.mkdir(parents=True, exist_ok=True)
    (populated / "app.py").write_text("print('x')\n", encoding="utf-8")
    empty = workspace_roots[0] / "empty"
    empty.mkdir(parents=True, exist_ok=True)

    populated_response = client.post(
        "/api/workspace/inspect", headers=AUTH_HEADER, json={"path": str(populated)}
    )
    assert populated_response.status_code == 200
    body = populated_response.json()
    assert body["is_empty"] is False
    assert body["requires_approval"] is True
    assert body["languages"] == {"Python": 1}

    empty_response = client.post(
        "/api/workspace/inspect", headers=AUTH_HEADER, json={"path": str(empty)}
    )
    assert empty_response.status_code == 200
    assert empty_response.json()["requires_approval"] is False

    outside = client.post(
        "/api/workspace/inspect", headers=AUTH_HEADER, json={"path": str(tmp_path / "outside")}
    )
    assert outside.status_code == 400
    assert outside.json()["error"]["code"] == "PATH_ESCAPE"


def test_workspace_add_root_persists_to_settings(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
    deny_env: dict[str, Path],
) -> None:
    assert deny_env
    data_dir = tmp_path / "appdata"
    roots = WorkspaceRoots(Settings(), data_dir=data_dir)
    client = _workspace_client(
        token_auth, db_session_factory, roots, FakeMapManager(), tmp_path
    )
    folder = tmp_path / "Work" / "Selected"
    folder.mkdir(parents=True, exist_ok=True)

    response = client.post(
        "/api/workspace/roots", headers=AUTH_HEADER, json={"path": str(folder)}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["added"] == str(folder.resolve())
    assert str(folder.resolve()) in body["roots"]

    saved = load_settings(data_dir)
    assert saved.allowed_project_roots == [str(folder.resolve())]

    denied = client.post(
        "/api/workspace/roots",
        headers=AUTH_HEADER,
        json={"path": str(deny_env["LOCALAPPDATA"] / "nope")},
    )
    assert denied.status_code == 400
    assert denied.json()["error"]["code"] == "VALIDATION_FAILURE"


# ==============================================================================
# Analysis approval flow
# ==============================================================================


def test_approve_analysis_transitions_to_ready(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "legacy"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        "[project]\nname = 'legacy'\n\n[tool.pytest.ini_options]\n", encoding="utf-8"
    )
    (repo / "main.py").write_text("def main() -> None:\n    return None\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_main.py").write_text("def test_ok() -> None:\n    assert 1\n", encoding="utf-8")
    head = _make_git_repo(repo)
    pid = _insert_project(
        db_session_factory,
        repo=repo,
        onboarding={"status": "pending_approval", "is_existing_codebase": True},
    )
    summary = GraphSummary(
        provider="fake",
        node_count=7,
        edge_count=9,
        languages=["Python"],
        degraded=False,
    )
    manager = FakeMapManager(summary=summary)
    client = _workspace_client(
        token_auth, db_session_factory, workspace_roots, manager, tmp_path
    )

    approve = client.post(
        f"/api/projects/{pid}/analysis/approve",
        headers=AUTH_HEADER,
        json={"init_git": False, "initial_commit": False},
    )
    assert approve.status_code == 200
    assert approve.json() == {"status": "analyzing"}

    status_response = client.get(f"/api/projects/{pid}/analysis", headers=AUTH_HEADER)
    assert status_response.status_code == 200
    body = status_response.json()
    assert body["status"] == "ready"
    assert body["error_code"] is None
    assert body["inspection"]["has_git"] is True
    markdown = body["summary_markdown"]
    assert isinstance(markdown, str)
    assert "## Languages" in markdown
    assert "Python" in markdown
    assert "pyproject.toml" in markdown
    assert "pytest" in markdown
    assert "nodes: 7" in markdown

    analysis_file = repo / ".gladron_brain" / ANALYSIS_FILE
    assert analysis_file.is_file()
    assert manager.calls == [(pid, repo, head, False)]

    with session_scope(db_session_factory) as session:
        project = session.get(models_core.Project, pid)
        assert project is not None
        onboarding = project.settings_json["onboarding"]
        assert onboarding["status"] == "ready"
        assert isinstance(onboarding["analyzed_at"], str)
        assert onboarding["is_existing_codebase"] is True


def test_approve_analysis_is_single_flight(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "in-flight"
    repo.mkdir(parents=True)
    (repo / "app.py").write_text("print('x')\n", encoding="utf-8")
    pid = _insert_project(
        db_session_factory,
        repo=repo,
        onboarding={"status": "analyzing", "is_existing_codebase": True},
    )
    manager = FakeMapManager()
    client = _workspace_client(
        token_auth, db_session_factory, workspace_roots, manager, tmp_path
    )

    response = client.post(
        f"/api/projects/{pid}/analysis/approve",
        headers=AUTH_HEADER,
        json={},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "analyzing"}
    assert manager.calls == []
    assert not (repo / ".gladron_brain" / ANALYSIS_FILE).exists()

    status_response = client.get(f"/api/projects/{pid}/analysis", headers=AUTH_HEADER)
    assert status_response.json()["status"] == "analyzing"
    assert status_response.json()["summary_markdown"] is None


def test_approve_analysis_missing_project(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    client = _workspace_client(
        token_auth, db_session_factory, workspace_roots, FakeMapManager(), tmp_path
    )
    response = client.post(
        f"/api/projects/{new_id()}/analysis/approve",
        headers=AUTH_HEADER,
        json={},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_analysis_status_pending_for_existing_codebase(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "unapproved"
    repo.mkdir(parents=True)
    (repo / "main.go").write_text("package main\n", encoding="utf-8")
    pid = _insert_project(db_session_factory, repo=repo)
    client = _workspace_client(
        token_auth, db_session_factory, workspace_roots, FakeMapManager(), tmp_path
    )

    response = client.get(f"/api/projects/{pid}/analysis", headers=AUTH_HEADER)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending_approval"
    assert body["inspection"]["is_empty"] is False
    assert body["inspection"]["languages"] == {"Go": 1}
    assert body["summary_markdown"] is None
    assert body["error_code"] is None


def test_analysis_status_ready_for_empty_legacy_project(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "empty-legacy"
    repo.mkdir(parents=True)
    pid = _insert_project(db_session_factory, repo=repo)
    client = _workspace_client(
        token_auth, db_session_factory, workspace_roots, FakeMapManager(), tmp_path
    )

    response = client.get(f"/api/projects/{pid}/analysis", headers=AUTH_HEADER)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["inspection"]["is_empty"] is True


def test_approve_analysis_failure_sets_error_code(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "blocked-repo"
    blocker.write_text("not a directory\n", encoding="utf-8")
    pid = _insert_project(
        db_session_factory,
        repo=blocker,
        onboarding={"status": "pending_approval", "is_existing_codebase": True},
    )
    client = _workspace_client(
        token_auth, db_session_factory, workspace_roots, FakeMapManager(), tmp_path
    )

    response = client.post(
        f"/api/projects/{pid}/analysis/approve", headers=AUTH_HEADER, json={}
    )
    assert response.status_code == 200

    status_response = client.get(f"/api/projects/{pid}/analysis", headers=AUTH_HEADER)
    body = status_response.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "OS_ERROR"
