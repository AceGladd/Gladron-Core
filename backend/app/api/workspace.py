"""Workspace onboarding API: folder picking, inspection, allowed roots, analysis.

The router is built but registered by the composition root (M14.8). Every
handler is authenticated and every filesystem effect is bounded.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import os
import shutil
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapResult
from app.core.auth import TokenAuth
from app.core.errors import (
    ExecError,
    ExecTimeoutError,
    GladronError,
    NotFoundError,
)
from app.core.ids import to_iso_z, utcnow
from app.core.middleware import make_auth_dependency
from app.core.paths import resolve_within
from app.core.safe_exec import ExecResult, safe_run
from app.core.types import FrozenModel
from app.core.winapi import is_windows
from app.core.workspace import FolderInspection, WorkspaceRoots, check_user_folder, inspect_folder
from app.db import models_core
from app.db.session import session_scope
from app.memory.brain_store import BrainStore

logger = logging.getLogger(__name__)

__all__ = [
    "AddRootRequest",
    "AddRootResponse",
    "AnalysisStatusResponse",
    "ApproveAnalysisRequest",
    "ApproveAnalysisResponse",
    "FolderInspectionResponse",
    "InspectRequest",
    "MapBuilder",
    "PickFolderResponse",
    "build_workspace_router",
]

ANALYSIS_FILE: Final[str] = "PROJECT_ANALYSIS.md"
BRAIN_DIR_NAME: Final[str] = ".gladron_brain"
PICKER_TIMEOUT_S: Final[float] = 120.0
GIT_TIMEOUT_S: Final[float] = 120.0
TREE_MAX_DEPTH: Final[int] = 2
TREE_MAX_LINES: Final[int] = 200
SUMMARY_MAX_BYTES: Final[int] = 200_000

ANALYSIS_STATUSES: Final[frozenset[str]] = frozenset({
    "pending_approval",
    "analyzing",
    "ready",
    "failed",
})

_PICK_FOLDER_SCRIPT: Final[str] = (
    "Add-Type -AssemblyName System.Windows.Forms;"
    "$dialog = New-Object System.Windows.Forms.FolderBrowserDialog;"
    "$dialog.Description = 'Select a project folder';"
    "$dialog.ShowNewFolderButton = $true;"
    "$result = $dialog.ShowDialog();"
    "if ($result -eq [System.Windows.Forms.DialogResult]::OK) {"
    " [Console]::Out.Write($dialog.SelectedPath)"
    "}"
)

_ENTRY_CANDIDATES: Final[tuple[str, ...]] = (
    "main.py",
    "__main__.py",
    "app.py",
    "manage.py",
    "run.py",
    "index.js",
    "index.ts",
    "main.js",
    "main.ts",
    "src/main.py",
    "src/main.ts",
    "src/main.tsx",
    "src/index.js",
    "src/index.ts",
    "src/index.tsx",
    "src/App.tsx",
    "Program.cs",
    "main.go",
    "cmd/main.go",
    "lib/main.dart",
    "bin/main.dart",
)


class MapBuilder(Protocol):
    """Structural subset of `MapManager` used during onboarding analysis."""

    async def build_trusted(
        self,
        project_id: str,
        checkout: Path,
        commit: str,
        *,
        incremental: bool = True,
    ) -> MapResult: ...


class PickFolderResponse(FrozenModel):
    cancelled: bool
    path: str | None = None


class InspectRequest(FrozenModel):
    path: str


class FolderInspectionResponse(FrozenModel):
    exists: bool
    is_empty: bool
    file_count: int
    truncated: bool
    has_git: bool
    languages: dict[str, int]
    manifests: list[str]
    size_bytes: int
    requires_approval: bool


class AddRootRequest(FrozenModel):
    path: str


class AddRootResponse(FrozenModel):
    added: str
    roots: list[str]


class ApproveAnalysisRequest(FrozenModel):
    init_git: bool = False
    initial_commit: bool = False


class ApproveAnalysisResponse(FrozenModel):
    status: str


class AnalysisStatusResponse(FrozenModel):
    status: str
    inspection: FolderInspectionResponse
    summary_markdown: str | None
    error_code: str | None


def _inspection_response(inspection: FolderInspection) -> FolderInspectionResponse:
    return FolderInspectionResponse(
        exists=inspection.exists,
        is_empty=inspection.is_empty,
        file_count=inspection.file_count,
        truncated=inspection.truncated,
        has_git=inspection.has_git,
        languages=dict(inspection.languages),
        manifests=list(inspection.manifests),
        size_bytes=inspection.size_bytes,
        requires_approval=not inspection.is_empty,
    )


def _default_folder_picker() -> Path | None:
    """Show the native Windows folder dialog through the safe executor."""
    if not is_windows():
        raise ExecError("the native folder picker is only available on Windows")
    powershell = shutil.which("powershell") or "powershell"
    result: ExecResult = safe_run(
        [powershell, "-STA", "-NoProfile", "-NonInteractive", "-Command", _PICK_FOLDER_SCRIPT],
        cwd=Path.home(),
        timeout_s=PICKER_TIMEOUT_S,
    )
    if result.timed_out:
        raise ExecTimeoutError("folder picker timed out")
    if result.returncode != 0:
        raise ExecError(
            "folder picker failed",
            details={"returncode": result.returncode, "stderr": result.stderr[:500]},
        )
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    return Path(lines[-1]).resolve(strict=False)


def _run_git(repo: Path, args: Sequence[str]) -> ExecResult:
    return safe_run(["git", *args], cwd=repo, timeout_s=GIT_TIMEOUT_S)


def _init_git(repo: Path) -> None:
    result = _run_git(repo, ["init"])
    if result.returncode != 0:
        raise ExecError(
            "git init failed",
            details={"returncode": result.returncode, "stderr": result.stderr[:500]},
        )


def _initial_commit(repo: Path) -> None:
    added = _run_git(repo, ["add", "-A"])
    if added.returncode != 0:
        logger.warning("git add -A failed during onboarding: %s", added.stderr[:500])
        return
    committed = _run_git(repo, ["commit", "-m", "Initial commit"])
    if committed.returncode != 0:
        logger.warning("git initial commit failed during onboarding: %s", committed.stderr[:500])


def _head_sha(repo: Path) -> str | None:
    if not (repo / ".git").exists():
        return None
    result = _run_git(repo, ["rev-parse", "--verify", "HEAD"])
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def _read_text(path: Path, *, max_bytes: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:max_bytes]
    except OSError:
        return ""


def _has_glob(repo: Path, pattern: str, *, max_entries: int = 2_000) -> bool:
    """Bounded recursive filename match used by the test-framework heuristics."""
    skip = {"node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".next", ".git"}
    seen = 0
    for _dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [name for name in dirnames if name not in skip]
        for name in filenames:
            seen += 1
            if seen > max_entries:
                return False
            if fnmatch.fnmatch(name.lower(), pattern):
                return True
    return False


def _detect_test_frameworks(repo: Path) -> list[str]:
    found: list[str] = []
    pyproject = _read_text(repo / "pyproject.toml").lower()
    package = _read_text(repo / "package.json").lower()
    cargo = _read_text(repo / "Cargo.toml").lower()

    if (
        "pytest" in pyproject
        or (repo / "pytest.ini").is_file()
        or (repo / "conftest.py").is_file()
        or (repo / "tox.ini").is_file()
        or (repo / "tests").is_dir()
    ):
        found.append("pytest")
    if "jest" in package:
        found.append("jest")
    if "vitest" in package:
        found.append("vitest")
    if (repo / "playwright.config.ts").is_file() or (repo / "playwright.config.js").is_file():
        found.append("playwright")
    if "test" in cargo and (repo / "tests").is_dir():
        found.append("cargo test")
    if (repo / "go.mod").is_file() and _has_glob(repo, "*_test.go"):
        found.append("go test")
    if (repo / "pom.xml").is_file() or (repo / "build.gradle").is_file():
        found.append("junit")
    if any(repo.glob("*.csproj")) and (repo / "tests").is_dir():
        found.append("dotnet test")
    if (repo / "phpunit.xml").is_file() or (repo / "phpunit.xml.dist").is_file():
        found.append("phpunit")
    if (repo / ".rspec").is_file():
        found.append("rspec")
    return sorted(set(found))


def _find_entry_points(repo: Path) -> list[str]:
    found = [relative for relative in _ENTRY_CANDIDATES if (repo / relative).is_file()]
    found.extend(
        candidate.relative_to(repo).as_posix()
        for candidate in sorted(repo.glob("cmd/*/main.go"))
    )
    return sorted(set(found))


def _render_tree(repo: Path, *, max_depth: int = TREE_MAX_DEPTH, max_lines: int = TREE_MAX_LINES) -> str:
    lines: list[str] = []
    stack: list[tuple[Path, int]] = [(repo, 0)]
    skip = {"node_modules", ".venv", "venv", "dist", "build", "target", "__pycache__", ".next"}
    while stack and len(lines) < max_lines:
        current, depth = stack.pop()
        try:
            children = sorted(current.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
        except OSError:
            continue
        for child in children:
            if child.name == ".git":
                continue
            if len(lines) >= max_lines:
                lines.append("... (tree truncated)")
                return "\n".join(lines)
            indent = "  " * depth
            if child.is_dir():
                if child.name in skip:
                    continue
                lines.append(f"{indent}{child.name}/")
                if depth + 1 < max_depth:
                    stack.append((child, depth + 1))
            else:
                lines.append(f"{indent}{child.name}")
    return "\n".join(lines)


def _code_map_section(result: MapResult | None) -> list[str]:
    if result is None:
        return ["- status: degraded (no git commit available)"]
    if not result.ok:
        return [f"- status: degraded ({result.message})"]
    lines = [
        f"- status: {'degraded' if result.degraded else 'ok'}",
        f"- provider: {result.provider}",
    ]
    summary = result.summary
    if summary is not None:
        lines.extend([
            f"- nodes: {summary.node_count}",
            f"- edges: {summary.edge_count}",
            f"- languages: {', '.join(summary.languages) if summary.languages else 'unknown'}",
        ])
    if result.degraded and result.message:
        lines.append(f"- note: {result.message}")
    return lines


def _render_analysis(
    repo: Path,
    inspection: FolderInspection,
    map_result: MapResult | None,
    *,
    now: datetime,
) -> str:
    lines: list[str] = [
        "# Project Analysis",
        "",
        f"- repository: {repo}",
        f"- analyzed_at: {to_iso_z(now)}",
        f"- files: {inspection.file_count}",
        f"- size_bytes: {inspection.size_bytes}",
        f"- truncated: {'yes' if inspection.truncated else 'no'}",
        f"- git: {'yes' if inspection.has_git else 'no'}",
        "",
        "## Languages",
        "",
    ]
    if inspection.languages:
        for language, count in inspection.languages.items():
            lines.append(f"- {language}: {count}")
    else:
        lines.append("- none detected")

    lines.extend(["", "## Manifests", ""])
    if inspection.manifests:
        lines.extend(f"- {manifest}" for manifest in inspection.manifests)
    else:
        lines.append("- none detected")

    lines.extend(["", "## Top-level tree (depth 2)", "", "```text"])
    tree = _render_tree(repo)
    lines.append(tree if tree else "(empty)")
    lines.extend(["```", "", "## Entry points", ""])
    entry_points = _find_entry_points(repo)
    if entry_points:
        lines.extend(f"- {entry}" for entry in entry_points)
    else:
        lines.append("- none detected")

    lines.extend(["", "## Test frameworks", ""])
    frameworks = _detect_test_frameworks(repo)
    if frameworks:
        lines.extend(f"- {framework}" for framework in frameworks)
    else:
        lines.append("- none detected")

    lines.extend(["", "## Code map", ""])
    lines.extend(_code_map_section(map_result))
    lines.append("")
    return "\n".join(lines)


def build_workspace_router(
    *,
    token_auth: TokenAuth,
    roots: WorkspaceRoots,
    session_factory: sessionmaker[Session],
    map_manager: MapBuilder,
    brain_for: Callable[[str], BrainStore],
    folder_picker: Callable[[], Path | None] | None = None,
) -> APIRouter:
    """Build the authenticated workspace onboarding router."""
    picker = folder_picker if folder_picker is not None else _default_folder_picker
    running: set[str] = set()

    def _load_project(pid: str) -> models_core.Project:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")
            session.expunge(project)
            return project

    def _onboarding(project: models_core.Project) -> dict[str, object]:
        raw = project.settings_json or {}
        block = raw.get("onboarding")
        return dict(block) if isinstance(block, dict) else {}

    def _status_for(project: models_core.Project, inspection: FolderInspection) -> str:
        status = _onboarding(project).get("status")
        if isinstance(status, str) and status in ANALYSIS_STATUSES:
            return status
        return "ready" if inspection.is_empty else "pending_approval"

    def _set_onboarding(pid: str, block: dict[str, object]) -> None:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                return
            settings_json = dict(project.settings_json or {})
            settings_json["onboarding"] = dict(block)
            project.settings_json = settings_json

    async def _run_analysis(
        pid: str,
        repo: Path,
        *,
        init_git: bool,
        initial_commit: bool,
    ) -> None:
        try:
            await asyncio.to_thread(repo.mkdir, parents=True, exist_ok=True)
            has_git = await asyncio.to_thread((repo / ".git").exists)
            if init_git and not has_git:
                await asyncio.to_thread(_init_git, repo)
            if initial_commit and has_git:
                await asyncio.to_thread(_initial_commit, repo)

            inspection = await asyncio.to_thread(inspect_folder, repo)
            brain_dir = repo / BRAIN_DIR_NAME
            await asyncio.to_thread(brain_dir.mkdir, parents=True, exist_ok=True)

            commit_sha = await asyncio.to_thread(_head_sha, repo)
            map_result: MapResult | None = None
            if commit_sha is not None:
                try:
                    map_result = await map_manager.build_trusted(
                        pid, repo, commit_sha, incremental=False
                    )
                except GladronError as exc:
                    logger.warning("code map build degraded for %s: %s", pid, exc.message)
                    map_result = None
                except OSError as exc:
                    logger.warning("code map build degraded for %s: %s", pid, exc)
                    map_result = None

            markdown = await asyncio.to_thread(
                _render_analysis, repo, inspection, map_result, now=datetime.now(UTC)
            )
            await asyncio.to_thread(
                (brain_dir / ANALYSIS_FILE).write_text,
                markdown,
                encoding="utf-8",
                newline="\n",
            )
            _set_onboarding(
                pid,
                {
                    "status": "ready",
                    "analyzed_at": to_iso_z(utcnow()),
                    "is_existing_codebase": not inspection.is_empty,
                },
            )
        except GladronError as exc:
            logger.warning("onboarding analysis failed for %s: %s", pid, exc.message)
            _set_onboarding(pid, {"status": "failed", "error_code": exc.code})
        except OSError as exc:
            logger.warning("onboarding analysis failed for %s: %s", pid, exc)
            _set_onboarding(pid, {"status": "failed", "error_code": "OS_ERROR"})
        except Exception:
            logger.exception("onboarding analysis crashed for %s", pid)
            _set_onboarding(pid, {"status": "failed", "error_code": "ANALYSIS_ERROR"})
        finally:
            running.discard(pid)

    router = APIRouter(
        tags=["workspace"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.post("/api/workspace/pick-folder", response_model=PickFolderResponse)
    async def pick_folder() -> PickFolderResponse:
        selected = await asyncio.to_thread(picker)
        if selected is None:
            return PickFolderResponse(cancelled=True, path=None)
        resolved = await asyncio.to_thread(Path(selected).resolve, strict=False)
        return PickFolderResponse(cancelled=False, path=str(resolved))

    @router.post("/api/workspace/inspect", response_model=FolderInspectionResponse)
    async def inspect(body: InspectRequest) -> FolderInspectionResponse:
        resolved = resolve_within(body.path, roots, must_exist=False)
        inspection = await asyncio.to_thread(inspect_folder, resolved)
        return _inspection_response(inspection)

    @router.post("/api/workspace/roots", response_model=AddRootResponse)
    async def add_root(body: AddRootRequest) -> AddRootResponse:
        validated = await asyncio.to_thread(check_user_folder, body.path)
        target = validated.parent if validated.is_file() else validated
        added = await asyncio.to_thread(roots.add, target)
        return AddRootResponse(added=str(added), roots=[str(item) for item in roots])

    @router.post("/api/projects/{pid}/analysis/approve", response_model=ApproveAnalysisResponse)
    async def approve_analysis(
        pid: str,
        body: ApproveAnalysisRequest,
        background_tasks: BackgroundTasks,
    ) -> ApproveAnalysisResponse:
        project = _load_project(pid)
        repo = Path(project.target_repo_path)
        if pid in running or _onboarding(project).get("status") == "analyzing":
            return ApproveAnalysisResponse(status="analyzing")

        _set_onboarding(pid, {"status": "analyzing"})
        running.add(pid)
        background_tasks.add_task(
            _run_analysis,
            pid,
            repo,
            init_git=body.init_git,
            initial_commit=body.initial_commit,
        )
        return ApproveAnalysisResponse(status="analyzing")

    @router.get("/api/projects/{pid}/analysis", response_model=AnalysisStatusResponse)
    async def get_analysis(pid: str) -> AnalysisStatusResponse:
        project = _load_project(pid)
        repo = Path(project.target_repo_path)
        inspection = await asyncio.to_thread(inspect_folder, repo)
        onboarding = _onboarding(project)
        status = _status_for(project, inspection)

        summary: str | None = None
        analysis_path = repo / BRAIN_DIR_NAME / ANALYSIS_FILE
        if analysis_path.is_file():
            raw = await asyncio.to_thread(
                analysis_path.read_text, encoding="utf-8", errors="replace"
            )
            summary = raw[:SUMMARY_MAX_BYTES]

        error_code = onboarding.get("error_code")
        return AnalysisStatusResponse(
            status=status,
            inspection=_inspection_response(inspection),
            summary_markdown=summary,
            error_code=error_code if isinstance(error_code, str) else None,
        )

    return router
