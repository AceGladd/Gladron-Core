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


def test_project_prepare_lifecycle_and_rules_seed(tmp_path: Path) -> None:
    """New projects default to is_prepared=False and become ready with .gladron_brain/Rules.md on prepare."""
    from app.api.control import ProjectItemResponse

    engine = make_engine()
    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)
    roots = WorkspaceRoots(
        Settings(allowed_project_roots=[str(tmp_path)]),
        data_dir=tmp_path / "gladron_data",
    )

    repo = tmp_path / "sample_unprepared"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.ts").write_text(
        "export function hello(): string { return 'ok'; }\n",
        encoding="utf-8",
    )

    class _DummyCommander:
        def pause(self, pid: str, *, actor: object) -> object:
            return None

    class _FakeMapManager:
        def ensure_repo(self, _repo: Path, *, commit: str | None) -> MapResult:
            return MapResult(
                ok=True,
                provider="builtin_python",
                degraded=False,
                commit=commit,
                out_dir=_repo / ".codemap",
                summary=GraphSummary(provider="builtin_python", node_count=2, edge_count=1, degraded=False),
                message="ok",
            )

        def build_and_save(self, _repo: Path, *, commit: str | None) -> MapResult:
            return self.ensure_repo(_repo, commit=commit)

        async def build_trusted(self, *_args: object, **_kwargs: object) -> MapResult:
            return self.ensure_repo(repo, commit=None)

        def status(self, _repo: Path) -> str:
            return "fresh"

        def load(self, _repo: Path) -> None:
            return None

    token_auth = TokenAuth(AUTH_TOKEN)
    app = create_app(
        settings=Settings(),
        token_auth=token_auth,
        routers=[
            build_control_router(
                token_auth=token_auth,
                commander=cast(Commander, _DummyCommander()),
                session_factory=sf,
                allowed_project_roots=[tmp_path],
            ),
            build_workspace_router(
                token_auth=token_auth,
                roots=roots,
                session_factory=sf,
                map_manager=cast(Any, _FakeMapManager()),
                brain_for=lambda pid: BrainStore(tmp_path / "brains" / pid),
            ),
        ],
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        created_res = client.post(
            "/api/projects",
            headers=AUTH_HEADER,
            json={"name": "Sample", "repo_path": str(repo), "base_branch": "main"},
        )
        assert created_res.status_code == 200
        created = ProjectItemResponse.model_validate(created_res.json())
        assert created.is_prepared is False

        status_before = client.get(f"/api/projects/{created.id}/prepare/status", headers=AUTH_HEADER)
        assert status_before.status_code == 200
        assert status_before.json()["is_prepared"] is False

        import time

        prep_res = client.post(
            f"/api/projects/{created.id}/prepare",
            headers=AUTH_HEADER,
            json={"init_git": False, "initial_commit": False},
        )
        assert prep_res.status_code == 200
        assert prep_res.json()["status"] in {"preparing", "ready"}

        final_status: dict[str, Any] = prep_res.json()
        for _ in range(100):
            poll_res = client.get(
                f"/api/projects/{created.id}/prepare/status",
                headers=AUTH_HEADER,
            )
            assert poll_res.status_code == 200
            final_status = poll_res.json()
            if final_status["status"] in {"ready", "failed"}:
                break
            time.sleep(0.02)

        assert final_status["status"] == "ready"
        assert final_status["is_prepared"] is True
        assert (repo / ".gladron_brain" / "Rules.md").is_file()
        assert (repo / ".gladron_brain" / "PROJECT_ANALYSIS.md").is_file()

        listed = client.get("/api/projects", headers=AUTH_HEADER).json()
        assert listed[0]["is_prepared"] is True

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


def _wait_for_analysis_done(client: TestClient, pid: str) -> dict[str, Any]:
    """Poll GET /analysis until background create_task analysis leaves 'analyzing'."""
    import time

    for _ in range(100):
        resp = client.get(f"/api/projects/{pid}/analysis", headers=AUTH_HEADER)
        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        if body["status"] != "analyzing":
            return body
        time.sleep(0.02)
    raise AssertionError(f"analysis for {pid} stayed in 'analyzing'")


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
    with _workspace_client(
        token_auth, db_session_factory, workspace_roots, manager, tmp_path
    ) as client:
        approve = client.post(
            f"/api/projects/{pid}/analysis/approve",
            headers=AUTH_HEADER,
            json={"init_git": False, "initial_commit": False},
        )
        assert approve.status_code == 200
        assert approve.json() == {"status": "analyzing"}

        body = _wait_for_analysis_done(client, pid)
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
    with _workspace_client(
        token_auth, db_session_factory, workspace_roots, FakeMapManager(), tmp_path
    ) as client:
        response = client.post(
            f"/api/projects/{pid}/analysis/approve", headers=AUTH_HEADER, json={}
        )
        assert response.status_code == 200

        body = _wait_for_analysis_done(client, pid)
        assert body["status"] == "failed"
        assert body["error_code"] == "OS_ERROR"


def test_delete_project_removes_db_rows_stops_runner_and_keeps_disk_folder(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    repo = tmp_path / "keep-on-disk"
    repo.mkdir(parents=True)
    user_file = repo / "app.py"
    user_file.write_text("print('keep me')\n", encoding="utf-8")

    pid = _insert_project(db_session_factory, repo=repo)
    with session_scope(db_session_factory) as session:
        mod = models_core.Module(
            id=new_id(),
            project_id=pid,
            order_index=0,
            title="Core module",
        )
        session.add(mod)
        session.flush()
        session.add(
            models_core.Attempt(
                id=new_id(),
                module_id=mod.id,
                number=1,
            )
        )
        chat = models_core.ChatSession(id=new_id(), project_id=pid, title="Main")
        session.add(chat)
        session.flush()
        session.add(
            models_core.ChatMessage(
                id=new_id(),
                session_id=chat.id,
                project_id=pid,
                role="user",
                content="hi",
            )
        )

    stopped_pids: list[str] = []

    class _FakeRunner:
        async def stop_loop(self) -> None:
            stopped_pids.append(pid)

    class _FakeOrchestrator:
        def __init__(self) -> None:
            self._runners: dict[str, Any] = {pid: _FakeRunner()}

    class _ActiveCommander(_FakeCommander):
        def __init__(self) -> None:
            self._orchestrator = _FakeOrchestrator()

    cmdr = _ActiveCommander()
    router = build_control_router(
        token_auth=token_auth,
        commander=cast(Commander, cmdr),
        session_factory=db_session_factory,
        allowed_project_roots=[tmp_path],
    )
    client = _make_client(token_auth, [router])

    resp = client.delete(f"/api/projects/{pid}", headers=AUTH_HEADER)
    assert resp.status_code == 200
    assert resp.json() == {"deleted": True, "project_id": pid}
    assert stopped_pids == [pid]
    assert pid not in cmdr._orchestrator._runners

    listed = client.get("/api/projects", headers=AUTH_HEADER)
    assert listed.status_code == 200
    assert listed.json() == []

    with session_scope(db_session_factory) as session:
        assert session.get(models_core.Project, pid) is None
        assert session.query(models_core.Module).filter_by(project_id=pid).count() == 0
        assert session.query(models_core.ChatSession).filter_by(project_id=pid).count() == 0
        assert session.query(models_core.ChatMessage).filter_by(project_id=pid).count() == 0

    assert repo.is_dir()
    assert user_file.read_text(encoding="utf-8") == "print('keep me')\n"

    missing = client.delete(f"/api/projects/{pid}", headers=AUTH_HEADER)
    assert missing.status_code == 404


def test_approve_analysis_returns_immediately_without_blocking(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    import asyncio
    import threading
    import time

    repo = tmp_path / "slow-map"
    repo.mkdir(parents=True)
    (repo / "main.py").write_text("print('ok')\n", encoding="utf-8")
    _make_git_repo(repo)
    pid = _insert_project(
        db_session_factory,
        repo=repo,
        onboarding={"status": "pending_approval", "is_existing_codebase": True},
    )

    started = threading.Event()
    release = threading.Event()

    class _SlowMapManager(FakeMapManager):
        async def build_trusted(
            self,
            project_id: str,
            checkout: Path,
            commit: str,
            *,
            incremental: bool = True,
        ) -> MapResult:
            started.set()
            await asyncio.to_thread(release.wait, 5.0)
            return await super().build_trusted(
                project_id, checkout, commit, incremental=incremental
            )

    with _workspace_client(
        token_auth, db_session_factory, workspace_roots, _SlowMapManager(), tmp_path
    ) as client:
        t0 = time.monotonic()
        approve = client.post(
            f"/api/projects/{pid}/analysis/approve",
            headers=AUTH_HEADER,
            json={"init_git": False, "initial_commit": False},
        )
        elapsed = time.monotonic() - t0
        try:
            assert approve.status_code == 200
            assert approve.json() == {"status": "analyzing"}
            assert elapsed < 0.8
            assert started.wait(timeout=1.5)
        finally:
            release.set()

        body = _wait_for_analysis_done(client, pid)
        assert body["status"] == "ready"


def test_monorepo_analysis_skips_caches_renders_hierarchical_tree_and_detects_frameworks(
    tmp_path: Path,
) -> None:
    import app.api.workspace as api_workspace

    repo = tmp_path / "monorepo"
    (repo / "backend" / "app").mkdir(parents=True)
    (repo / "backend" / "tests").mkdir(parents=True)
    (repo / "backend" / "pyproject.toml").write_text("[project]\nname = 'b'\n", encoding="utf-8")
    (repo / "backend" / "app" / "main.py").write_text("app = object()\n", encoding="utf-8")
    (repo / "backend" / "app" / "launcher.py").write_text(
        "def main() -> int:\n    return 0\n",
        encoding="utf-8",
    )

    (repo / "frontend" / "src").mkdir(parents=True)
    (repo / "frontend" / "package.json").write_text(
        '{"devDependencies": {"vitest": "^5.0.0", "@playwright/test": "^1.0.0"}}\n',
        encoding="utf-8",
    )
    (repo / "frontend" / "src" / "App.tsx").write_text(
        "export function App() { return null; }\n",
        encoding="utf-8",
    )

    (repo / "src-tauri" / "src").mkdir(parents=True)
    (repo / "src-tauri" / "Cargo.toml").write_text("[package]\nname = 'app'\n", encoding="utf-8")
    (repo / "src-tauri" / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")

    # Virtualenvs and caches that must be completely skipped from inspection & tree
    for ignored in (
        ".venv-spikes",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".hypothesis",
        ".gladron_brain",
        "dev-venv",
    ):
        d = repo / ignored / "sub"
        d.mkdir(parents=True)
        (d / "noise.py").write_text("x = 1\n", encoding="utf-8")

    inspection = inspect_folder(repo)
    assert inspection.truncated is False
    assert inspection.file_count == 7

    tree = api_workspace._render_tree(repo)
    lines = tree.splitlines()
    assert lines.index("backend/") < lines.index("  app/") < lines.index("frontend/")
    assert lines.index("frontend/") < lines.index("  src/") < lines.index("src-tauri/")
    for ignored in (
        ".venv-spikes/",
        ".mypy_cache/",
        ".pytest_cache/",
        ".ruff_cache/",
        ".hypothesis/",
        ".gladron_brain/",
        "dev-venv/",
    ):
        assert ignored not in lines

    frameworks = api_workspace._detect_test_frameworks(repo)
    assert {"pytest", "vitest", "playwright", "cargo test"}.issubset(set(frameworks))

    entries = api_workspace._find_entry_points(repo)
    for expected in (
        "backend/app/main.py",
        "backend/app/launcher.py",
        "frontend/src/App.tsx",
        "src-tauri/src/main.rs",
    ):
        assert expected in entries


def test_preflight_creates_graphifyignore_and_populates_brain_rules(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    """Analysis creates .graphifyignore, populates Brain Rules/CONVENTIONS when empty, and lists modules."""
    repo = tmp_path / "preflight-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(
        "# AGENTS\n- Always run pytest and mypy --strict before commit.\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        "[project]\nname = 'preflight'\n[tool.mypy]\nstrict = true\n[tool.ruff]\n",
        encoding="utf-8",
    )
    (repo / "src" / "main.py").write_text("def run() -> None:\n    return None\n", encoding="utf-8")
    _make_git_repo(repo)
    pid = _insert_project(
        db_session_factory,
        repo=repo,
        onboarding={"status": "pending_approval", "is_existing_codebase": True},
    )
    brain = BrainStore(tmp_path / "brain_data")

    def _brain_for(_pid: str) -> BrainStore:
        return brain

    router = build_workspace_router(
        token_auth=token_auth,
        roots=workspace_roots,
        session_factory=db_session_factory,
        map_manager=FakeMapManager(),
        brain_for=_brain_for,
    )
    with _make_client(token_auth, [router]) as client:
        approve = client.post(
            f"/api/projects/{pid}/analysis/approve",
            headers=AUTH_HEADER,
            json={"init_git": False, "initial_commit": False},
        )
        assert approve.status_code == 200
        body = _wait_for_analysis_done(client, pid)

    assert body["status"] == "ready"
    assert (repo / ".graphifyignore").is_file()
    ignore_text = (repo / ".graphifyignore").read_text(encoding="utf-8")
    assert ".venv*" in ignore_text
    assert "target/" in ignore_text

    rules_text = brain.read_text("Rules.md")
    assert "AGENTS.md" in rules_text
    assert "mypy --strict" in rules_text
    conventions_text = brain.read_text("CONVENTIONS.md")
    assert "# Conventions" in conventions_text
    assert "## Key architectural modules" in (body["summary_markdown"] or "")


def test_startup_auto_refreshes_degraded_or_truncated_ready_project(
    token_auth: TokenAuth,
    db_session_factory: sessionmaker[Session],
    workspace_roots: WorkspaceRoots,
    tmp_path: Path,
) -> None:
    """Backend startup upgrades ready projects whose PROJECT_ANALYSIS.md was degraded/truncated."""
    repo = tmp_path / "stale-repo"
    repo.mkdir(parents=True)
    (repo / "main.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    (repo / ".gladron_brain").mkdir(parents=True)
    (repo / ".gladron_brain" / ANALYSIS_FILE).write_text(
        "# Project Analysis\n\n- truncated: yes\n\n## Code map\n\n- status: degraded\n",
        encoding="utf-8",
    )
    _make_git_repo(repo)
    pid = _insert_project(
        db_session_factory,
        repo=repo,
        onboarding={"status": "ready", "is_existing_codebase": True},
    )
    with _workspace_client(
        token_auth, db_session_factory, workspace_roots, FakeMapManager(), tmp_path
    ) as client:
        body = _wait_for_analysis_done(client, pid)

    refreshed = body["summary_markdown"] or ""
    assert "- truncated: no" in refreshed
    assert "- status: ok" in refreshed


def test_extract_rule_bullets_skips_incomplete_toml_and_trims_cleanly() -> None:
    """_extract_rule_bullets skips multi-line TOML headers and trims on word boundaries."""
    from app.api.workspace import _extract_rule_bullets

    sample = (
        "# Rules\n"
        "- **F2 ANTI-STUB = INSTANT FAILURE:** `TODO`, `FIXME`, `XXX`, `HACK`, "
        "`pass`/`...` as a function body, `raise NotImplementedError`, "
        "docstring-only functions, silent `except: pass`, commented-out code.\n"
        'name = "composition_root"\n'
        "paths = [\n"
        '  "backend/app/bootstrap.py",\n'
        '  inner_key = "ignored_inside_array",\n'
        "]\n"
        "nested = {\n"
        '  key = "ignored_inside_table",\n'
        "}\n"
        "binary_only_python = true\n"
    )
    bullets = _extract_rule_bullets(sample, limit=10)
    assert any(b.startswith("**F2 ANTI-STUB") for b in bullets)
    f2_bullet = next(b for b in bullets if b.startswith("**F2 ANTI-STUB"))
    assert len(f2_bullet) <= 140
    assert f2_bullet.endswith("...")
    assert not f2_bullet.endswith("docstring-...")
    assert 'name = "composition_root"' in bullets
    assert "binary_only_python = true" in bullets
    assert all("paths = [" not in b for b in bullets)
    assert all("nested = {" not in b for b in bullets)
    assert all("ignored_inside_" not in b for b in bullets)
