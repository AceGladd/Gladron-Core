"""Workspace onboarding API: folder picking, inspection, allowed roots, analysis.

The router is built but registered by the composition root (M14.8). Every
handler is authenticated and every filesystem effect is bounded.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Protocol

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.api.health import register_active_task_counter
from app.codemap.freshness import MapResult, write_graph_ignore
from app.codemap.registry import ProviderRegistry
from app.core.auth import TokenAuth
from app.core.deep_analyzer import (
    ANALYSIS_REPORT_FILE,
    DeepAnalysisReport,
    DeepAnalyzer,
    SynthesisLLMRouter,
    ToolCheckRecord,
)
from app.core.enums import RunState
from app.core.errors import (
    ExecError,
    ExecTimeoutError,
    GladronError,
    NotFoundError,
    ValidationFailure,
)
from app.core.event_log import EventLog
from app.core.event_schema import ProjectCreated, emit
from app.core.ids import new_id, to_iso_z, utcnow
from app.core.middleware import make_auth_dependency
from app.core.paths import resolve_within
from app.core.safe_exec import ExecResult, safe_run
from app.core.types import FrozenModel
from app.core.winapi import is_windows
from app.core.workspace import (
    FolderInspection,
    WorkspaceRoots,
    check_user_folder,
    inspect_folder,
    is_skipped_dir,
)
from app.db import models_core, models_ext
from app.db.session import session_scope
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore

logger = logging.getLogger(__name__)

__all__ = [
    "AddRootRequest",
    "AddRootResponse",
    "AnalysisStatusResponse",
    "ApproveAnalysisRequest",
    "ApproveAnalysisResponse",
    "CreateProjectRequest",
    "DeleteProjectResponse",
    "FolderInspectionResponse",
    "InspectRequest",
    "MapBuilder",
    "PatchProjectRequest",
    "PickFolderResponse",
    "PrepareProjectRequest",
    "PrepareProjectStatusResponse",
    "ProjectItemResponse",
    "ProjectPermissionsPayload",
    "build_workspace_router",
]

_ALLOWED_STAGE_KEYS: Final[frozenset[str]] = frozenset({"planning", "coder", "tester", "reviewer"})


class ProjectPermissionsPayload(FrozenModel):
    """Per-project workspace access and execution sandbox permissions."""

    workspace_scope: Literal["repo_only", "repo_and_docs", "custom"] = "custom"
    allow_external_dirs: bool = True
    terminal_sandbox: Literal["workspace_write", "read_only", "unrestricted"] = "unrestricted"
    network_access: bool = True
    enforce_git_hooks: bool = True


class CreateProjectRequest(FrozenModel):
    name: str = Field(min_length=1, max_length=200)
    repo_path: str = Field(min_length=1)
    base_branch: str = Field(default="main", min_length=1)


class ProjectItemResponse(FrozenModel):
    id: str
    name: str
    repo_path: str
    base_branch: str
    created_at: str
    onboarding_status: str = "ready"
    is_existing_codebase: bool = False
    auto_pilot: bool = False
    execution_policy: Literal["turbo", "manual"] = "manual"
    is_prepared: bool = False
    model_preference: str | None = None
    reviewer_preference: str | None = None
    stage_models: dict[str, str] = Field(default_factory=dict)
    permissions: ProjectPermissionsPayload = Field(default_factory=ProjectPermissionsPayload)


class DeleteProjectResponse(FrozenModel):
    deleted: bool
    project_id: str


class PatchProjectRequest(FrozenModel):
    """Partial update payload for project permissions, policy, and stage model routing."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    auto_pilot: bool | None = None
    execution_policy: Literal["turbo", "manual"] | None = None
    model_preference: str | None = None
    reviewer_preference: str | None = None
    stage_models: dict[str, str] | None = None
    permissions: ProjectPermissionsPayload | None = None


def _onboarding_summary(project: models_core.Project) -> tuple[str, bool]:
    raw = project.settings_json or {}
    block = raw.get("onboarding")
    if not isinstance(block, dict):
        return ("ready", False)
    status = block.get("status")
    onboarding_status = status if isinstance(status, str) else "ready"
    is_existing = block.get("is_existing_codebase") is True
    return (onboarding_status, is_existing)


def _is_project_prepared(project: models_core.Project) -> bool:
    settings_map = project.settings_json if isinstance(project.settings_json, dict) else {}
    raw_prepared = settings_map.get("prepared")
    if isinstance(raw_prepared, bool):
        return raw_prepared
    onboarding = settings_map.get("onboarding")
    return bool(
        isinstance(onboarding, Mapping)
        and onboarding.get("status") == "ready"
        and onboarding.get("analyzed_at")
    )


def _project_to_item_response(project: models_core.Project) -> ProjectItemResponse:
    onboarding_status, is_existing = _onboarding_summary(project)
    settings_map = project.settings_json if isinstance(project.settings_json, dict) else {}

    raw_policy = settings_map.get("execution_policy")
    execution_policy: Literal["turbo", "manual"] = (
        "turbo"
        if raw_policy == "turbo" or (raw_policy is None and bool(project.auto_pilot))
        else "manual"
    )

    raw_model_pref = settings_map.get("model_preference")
    model_preference = (
        raw_model_pref.strip() if isinstance(raw_model_pref, str) and raw_model_pref.strip() else None
    )
    raw_reviewer_pref = settings_map.get("reviewer_preference")
    reviewer_preference = (
        raw_reviewer_pref.strip()
        if isinstance(raw_reviewer_pref, str) and raw_reviewer_pref.strip()
        else None
    )

    raw_stage_models = settings_map.get("stage_models")
    stage_models: dict[str, str] = {}
    if isinstance(raw_stage_models, Mapping):
        for k, v in raw_stage_models.items():
            if isinstance(k, str) and k in _ALLOWED_STAGE_KEYS and isinstance(v, str) and v.strip():
                stage_models[k] = v.strip()

    permissions = ProjectPermissionsPayload()
    raw_perms = settings_map.get("permissions")
    if isinstance(raw_perms, Mapping):
        try:
            permissions = ProjectPermissionsPayload.model_validate(dict(raw_perms))
        except Exception as exc:
            logger.debug("Ignoring invalid permissions metadata for %s: %s", project.id, exc)

    return ProjectItemResponse(
        id=project.id,
        name=project.name,
        repo_path=str(project.target_repo_path),
        base_branch=project.base_branch,
        created_at=to_iso_z(project.created_at),
        onboarding_status=onboarding_status,
        is_existing_codebase=is_existing,
        auto_pilot=bool(project.auto_pilot),
        execution_policy=execution_policy,
        is_prepared=_is_project_prepared(project),
        model_preference=model_preference,
        reviewer_preference=reviewer_preference,
        stage_models=stage_models,
        permissions=permissions,
    )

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
    "app/main.py",
    "app/launcher.py",
    "manage.py",
    "run.py",
    "index.js",
    "index.ts",
    "main.js",
    "main.ts",
    "src/main.py",
    "src/main.ts",
    "src/main.tsx",
    "src/main.rs",
    "src/lib.rs",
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
    tool_checks: list[ToolCheckRecord] = Field(default_factory=list)
    brain_ready: bool = False
    repomap_tokens: int = 0
    codemap_nodes: int = 0
    codemap_edges: int = 0
    deepening_in_background: bool = False
    retrieval_indexed_files: int = 0
    co_change_edges: int = 0


class PrepareProjectRequest(FrozenModel):
    init_git: bool = False
    initial_commit: bool = False
    force: bool = False


class PrepareProjectStatusResponse(FrozenModel):
    project_id: str
    status: Literal["idle", "preparing", "ready", "failed"]
    is_prepared: bool
    stage: str
    detail: str | None = None
    error_code: str | None = None
    summary_markdown: str | None = None
    tool_checks: list[ToolCheckRecord] = Field(default_factory=list)
    brain_ready: bool = False
    repomap_tokens: int = 0
    codemap_nodes: int = 0
    codemap_edges: int = 0
    deepening_in_background: bool = False
    retrieval_indexed_files: int = 0
    co_change_edges: int = 0


_SNAPSHOT_COMMIT_SHA: Final[str] = "0" * 40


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
    seen = 0
    for _dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [name for name in dirnames if not is_skipped_dir(name)]
        for name in filenames:
            seen += 1
            if seen > max_entries:
                return False
            if fnmatch.fnmatch(name.lower(), pattern):
                return True
    return False


def _candidate_roots(repo: Path) -> list[Path]:
    """Return repository root plus non-skipped depth-1 monorepo subdirectories."""
    roots: list[Path] = [repo]
    try:
        children = sorted(repo.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return roots
    roots.extend(
        child for child in children if child.is_dir() and not is_skipped_dir(child.name)
    )
    return roots


def _detect_test_frameworks(repo: Path) -> list[str]:
    found: list[str] = []
    for sub in _candidate_roots(repo):
        pyproject = _read_text(sub / "pyproject.toml").lower()
        package = _read_text(sub / "package.json").lower()
        cargo = _read_text(sub / "Cargo.toml").lower()

        if (
            "pytest" in pyproject
            or (sub / "pytest.ini").is_file()
            or (sub / "conftest.py").is_file()
            or (sub / "tox.ini").is_file()
            or (sub / "tests").is_dir()
        ):
            found.append("pytest")
        if "jest" in package:
            found.append("jest")
        if "vitest" in package:
            found.append("vitest")
        if (
            "playwright" in package
            or (sub / "playwright.config.ts").is_file()
            or (sub / "playwright.config.js").is_file()
        ):
            found.append("playwright")
        if (sub / "Cargo.toml").is_file() and (
            "test" in cargo or (sub / "tests").is_dir() or (sub / "src").is_dir()
        ):
            found.append("cargo test")
        if (sub / "go.mod").is_file() and _has_glob(sub, "*_test.go"):
            found.append("go test")
        if (sub / "pom.xml").is_file() or (sub / "build.gradle").is_file():
            found.append("junit")
        if any(sub.glob("*.csproj")) and (sub / "tests").is_dir():
            found.append("dotnet test")
        if (sub / "phpunit.xml").is_file() or (sub / "phpunit.xml.dist").is_file():
            found.append("phpunit")
        if (sub / ".rspec").is_file():
            found.append("rspec")
    return sorted(set(found))


def _find_entry_points(repo: Path) -> list[str]:
    found: set[str] = set()
    for sub in _candidate_roots(repo):
        for relative in _ENTRY_CANDIDATES:
            candidate = sub / relative
            if candidate.is_file():
                found.add(candidate.relative_to(repo).as_posix())
        for candidate in sorted(sub.glob("cmd/*/main.go")):
            found.add(candidate.relative_to(repo).as_posix())
    return sorted(found)


def _render_tree(repo: Path, *, max_depth: int = TREE_MAX_DEPTH, max_lines: int = TREE_MAX_LINES) -> str:
    lines: list[str] = []
    truncated = False

    def _walk(current: Path, depth: int) -> None:
        nonlocal truncated
        if truncated:
            return
        try:
            children = sorted(current.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
        except OSError:
            return
        indent = "  " * depth
        for child in children:
            if child.name == ".git" or (child.is_dir() and is_skipped_dir(child.name)):
                continue
            if len(lines) >= max_lines:
                truncated = True
                return
            if child.is_dir():
                lines.append(f"{indent}{child.name}/")
                if depth + 1 < max_depth:
                    _walk(child, depth + 1)
            else:
                lines.append(f"{indent}{child.name}")

    _walk(repo, 0)
    if truncated:
        lines.append("... (tree truncated)")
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


def _top_architectural_modules(
    map_result: MapResult | None,
    entry_points: Sequence[str],
    *,
    limit: int = 10,
) -> list[str]:
    """Identify key architectural modules from code-graph degree/symbols or entry points."""
    candidates: list[tuple[int, int, str]] = []
    out_dir = map_result.out_dir if map_result is not None else None
    if out_dir is not None:
        graph_file = out_dir / "graph.json"
        if graph_file.is_file():
            try:
                data = json.loads(graph_file.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                data = None
            if isinstance(data, Mapping):
                nodes = data.get("nodes")
                edges = data.get("edges")
                if isinstance(nodes, list):
                    symbols_by_file: dict[str, int] = {}
                    file_of_node: dict[str, str] = {}
                    for n in nodes:
                        if isinstance(n, Mapping):
                            nid = n.get("id")
                            fpath = n.get("file")
                            if isinstance(fpath, str) and fpath:
                                symbols_by_file[fpath] = symbols_by_file.get(fpath, 0) + 1
                                if isinstance(nid, str) and nid:
                                    file_of_node[nid] = fpath
                    degree_by_file: dict[str, int] = {}
                    if isinstance(edges, list):
                        for e in edges:
                            if isinstance(e, Mapping):
                                src = file_of_node.get(str(e.get("source", "")))
                                dst = file_of_node.get(str(e.get("target", "")))
                                if src and dst and src != dst:
                                    degree_by_file[dst] = degree_by_file.get(dst, 0) + 2
                                    degree_by_file[src] = degree_by_file.get(src, 0) + 1
                    for fpath, sym_count in symbols_by_file.items():
                        lowered = fpath.lower()
                        if "/tests/" in lowered or lowered.startswith("tests/") or ".test." in lowered:
                            continue
                        candidates.append((degree_by_file.get(fpath, 0) + sym_count, sym_count, fpath))

    if candidates:
        candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
        top: list[str] = []
        seen_paths: set[str] = set()
        for entry in entry_points:
            if entry not in seen_paths and len(top) < limit:
                seen_paths.add(entry)
                syms = next((s for _, s, p in candidates if p == entry), 0)
                top.append(f"{entry} ({syms} symbols)" if syms else entry)
        for _score, sym_count, fpath in candidates:
            if fpath not in seen_paths and len(top) < limit:
                seen_paths.add(fpath)
                top.append(f"{fpath} ({sym_count} symbols)")
        if top:
            return top
    return list(entry_points[:limit])


def _is_rules_empty(brain: BrainStore) -> bool:
    """Return True when Brain `Rules.md` is missing or contains only empty/default header."""
    try:
        content = brain.read_text("Rules.md")
    except GladronError:
        return True
    stripped = content.strip()
    if not stripped:
        return True
    normalized = stripped.lstrip("#").strip().lower()
    return normalized == "rules"


def _trim_on_word_boundary(text: str, max_len: int) -> str:
    """Trim text cleanly on a word boundary with '...' if it exceeds max_len."""
    if len(text) <= max_len:
        return text
    budget = max(1, max_len - 3)
    cut = text[:budget]
    if " " in cut:
        candidate = cut.rsplit(" ", 1)[0].rstrip(" ,;:-([`")
        if len(candidate) >= max(8, budget // 2):
            return f"{candidate}..."
    return f"{cut.rstrip(' ,;:-([`')}..."


def _is_incomplete_toml_value(rhs: str) -> bool:
    """Return True if a TOML RHS starts a multi-line array, table, or string."""
    val = rhs.strip()
    if not val:
        return True
    if val.endswith(("[", "{")):
        return True
    if val.count("[") != val.count("]") or val.count("{") != val.count("}"):
        return True
    if val.startswith('"""') and val.count('"""') < 2:
        return True
    return val.startswith("'''") and val.count("'''") < 2


def _extract_rule_bullets(text: str, *, limit: int = 8) -> list[str]:
    """Extract concise, self-contained bullet or directive lines from markdown/toml config."""
    bullets: list[str] = []
    bracket_depth = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("<!--"):
            continue
        if bracket_depth > 0:
            bracket_depth += line.count("[") + line.count("{") - line.count("]") - line.count("}")
            bracket_depth = max(0, bracket_depth)
            continue
        if line.startswith(("- ", "* ")):
            cleaned = " ".join(line[2:].split())
            if cleaned and len(cleaned) >= 8:
                bullets.append(_trim_on_word_boundary(cleaned, 140))
        elif "=" in line and not line.startswith("["):
            _, _, rhs = line.partition("=")
            if _is_incomplete_toml_value(rhs):
                delta = rhs.count("[") + rhs.count("{") - rhs.count("]") - rhs.count("}")
                if delta > 0:
                    bracket_depth += delta
                continue
            cleaned = " ".join(line.split())
            if cleaned:
                bullets.append(_trim_on_word_boundary(cleaned, 120))
        if len(bullets) >= limit:
            break
    return bullets


def _verify_commands_for(repo: Path, frameworks: Sequence[str]) -> list[str]:
    """Derive concise verification/test commands from detected frameworks and manifests."""
    cmds: list[str] = []
    if "pytest" in frameworks:
        cmds.append("pytest")
    if "ruff" in _read_text(repo / "pyproject.toml").lower() or "ruff" in _read_text(
        repo / "backend" / "pyproject.toml"
    ).lower():
        cmds.append("ruff check")
    if "mypy" in _read_text(repo / "pyproject.toml").lower() or "mypy" in _read_text(
        repo / "backend" / "pyproject.toml"
    ).lower():
        cmds.append("mypy --strict")
    for pkg_rel in ("package.json", "frontend/package.json"):
        raw_pkg = _read_text(repo / pkg_rel)
        if not raw_pkg:
            continue
        try:
            pkg_data = json.loads(raw_pkg)
        except json.JSONDecodeError:
            pkg_data = None
        if isinstance(pkg_data, Mapping):
            scripts = pkg_data.get("scripts")
            if isinstance(scripts, Mapping):
                prefix = "frontend: " if pkg_rel.startswith("frontend/") else ""
                cmds.extend(
                    f"{prefix}npm run {key}"
                    for key in ("lint", "build", "test", "typecheck")
                    if key in scripts
                )
    if "vitest" in frameworks and not any("vitest" in c or "npm run test" in c for c in cmds):
        cmds.append("npx vitest run")
    if "playwright" in frameworks:
        cmds.append("npx playwright test")
    if "cargo test" in frameworks:
        cmds.append("cargo test")
    if "go test" in frameworks:
        cmds.append("go test ./...")
    return list(dict.fromkeys(cmds))


def _synthesize_brain_docs(
    repo: Path,
    inspection: FolderInspection,
    frameworks: Sequence[str],
    entry_points: Sequence[str],
) -> tuple[str, str]:
    """Synthesize token-compact Brain `Rules.md` and `CONVENTIONS.md` from repo sources."""
    doc_sources = ("AGENTS.md", "CLAUDE.md", "GLADRON_MASTER_SPEC.md", "policy.toml", "architecture.toml")
    present_docs = [name for name in doc_sources if (repo / name).is_file()]
    rule_lines: list[str] = ["# Rules", ""]
    if present_docs:
        rule_lines.append(f"- Repository rule authorities: {', '.join(present_docs)}")
    extracted_count = 0
    for name in ("AGENTS.md", "CLAUDE.md", "policy.toml", "architecture.toml"):
        if not (repo / name).is_file():
            continue
        bullets = _extract_rule_bullets(_read_text(repo / name, max_bytes=32_000), limit=5)
        for bullet in bullets:
            rule_lines.append(f"- [{name}] {bullet}")
            extracted_count += 1
            if extracted_count >= 12:
                break
        if extracted_count >= 12:
            break

    verify_cmds = _verify_commands_for(repo, frameworks)
    if verify_cmds:
        rule_lines.extend(["", "## Verification commands", *[f"- `{cmd}`" for cmd in verify_cmds]])
    if len(rule_lines) <= 2:
        rule_lines.append(
            "- Follow project conventions, strict types, and passing tests before finalizing edits."
        )
    rule_lines.append("")

    conv_lines: list[str] = ["# Conventions", ""]
    if inspection.languages:
        langs = ", ".join(f"{lang} ({cnt})" for lang, cnt in inspection.languages.items())
        conv_lines.append(f"- Languages: {langs}")
    if inspection.manifests:
        conv_lines.append(f"- Manifests: {', '.join(inspection.manifests[:10])}")
    if entry_points:
        conv_lines.append(f"- Entry points: {', '.join(entry_points[:8])}")
    if frameworks:
        conv_lines.append(f"- Test frameworks: {', '.join(frameworks)}")
    if verify_cmds:
        conv_lines.append(f"- Verify gates: {', '.join(verify_cmds[:8])}")
    if len(conv_lines) <= 2:
        conv_lines.append("- Keep changes minimal, tested, and consistent with existing module structure.")
    conv_lines.append("")
    return "\n".join(rule_lines), "\n".join(conv_lines)


def _populate_brain_if_empty(
    brain: BrainStore,
    repo: Path,
    inspection: FolderInspection,
    frameworks: Sequence[str],
    entry_points: Sequence[str],
) -> None:
    """Populate `Rules.md` and `CONVENTIONS.md` in internal Brain and repo `.gladron_brain`."""
    rules_md, conventions_md = _synthesize_brain_docs(repo, inspection, frameworks, entry_points)
    actor = UserActor(name="preflight-analyzer", channel="api")

    repo_brain = BrainStore(repo / ".gladron_brain")
    for store in (brain, repo_brain):
        try:
            store.scaffold()
            if _is_rules_empty(store):
                store.write_protected("Rules.md", rules_md, actor=actor)
            if not store.exists("CONVENTIONS.md") or not store.read_text("CONVENTIONS.md").strip():
                store.write_text("CONVENTIONS.md", conventions_md)
        except OSError as exc:
            logger.debug("Skipping brain seed for %s: %s", store, exc)


def _render_analysis(
    repo: Path,
    inspection: FolderInspection,
    map_result: MapResult | None,
    *,
    now: datetime,
    entry_points: Sequence[str] | None = None,
    frameworks: Sequence[str] | None = None,
    top_modules_override: Sequence[str] | None = None,
    report: DeepAnalysisReport | None = None,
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
    resolved_entries = list(entry_points) if entry_points is not None else _find_entry_points(repo)
    if resolved_entries:
        lines.extend(f"- {entry}" for entry in resolved_entries)
    else:
        lines.append("- none detected")

    lines.extend(["", "## Test frameworks", ""])
    resolved_frameworks = (
        list(frameworks) if frameworks is not None else _detect_test_frameworks(repo)
    )
    if resolved_frameworks:
        lines.extend(f"- {framework}" for framework in resolved_frameworks)
    else:
        lines.append("- none detected")

    top_modules = (
        list(top_modules_override)
        if top_modules_override is not None
        else _top_architectural_modules(map_result, resolved_entries)
    )
    lines.extend(["", "## Key architectural modules", ""])
    if top_modules:
        lines.extend(f"- {mod}" for mod in top_modules)
    else:
        lines.append("- none detected")

    lines.extend(["", "## Code map", ""])
    lines.extend(_code_map_section(map_result))

    if report is not None and report.tool_checks:
        lines.extend(["", "## Open-source tool checks", ""])
        for chk in report.tool_checks:
            repair_tag = (
                f" (auto-repaired: {chk.repair_note})"
                if chk.repair_attempted and chk.repair_note
                else ""
            )
            lines.append(f"- **{chk.tool_id}** [{chk.status}]: {chk.summary}{repair_tag}")
        lines.extend(
            [
                "",
                "## Brain readiness",
                "",
                f"- self_check_passed: {'yes' if report.self_check_passed else 'no'}",
                f"- llm_synthesized: {'yes' if report.brain_llm_synthesized else 'no'}",
                f"- repomap_tokens: {report.repomap_tokens} ({report.repomap_files} ranked files)",
            ]
        )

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
    codemap_registry: ProviderRegistry | None = None,
    llm_router: SynthesisLLMRouter | None = None,
    event_log: EventLog | None = None,
) -> APIRouter:
    """Build the authenticated workspace onboarding router."""
    picker = folder_picker if folder_picker is not None else _default_folder_picker
    running: set[str] = set()
    active_tasks: set[asyncio.Task[None]] = set()
    register_active_task_counter("workspace_analysis", lambda: len(active_tasks))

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

    prepare_state: dict[str, dict[str, str | None]] = {}

    def _set_onboarding(
        pid: str,
        block: dict[str, object],
        *,
        prepared: bool | None = None,
    ) -> None:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                return
            settings_json = dict(project.settings_json or {})
            settings_json["onboarding"] = dict(block)
            if prepared is not None:
                settings_json["prepared"] = prepared
            project.settings_json = settings_json

    deep_analyzer = DeepAnalyzer(
        map_manager=map_manager,
        brain_for=brain_for,
        codemap_registry=codemap_registry,
        llm_router=llm_router,
    )

    def _load_persisted_report(pid: str, repo: Path) -> DeepAnalysisReport | None:
        for candidate in (
            brain_for(pid).root / ANALYSIS_REPORT_FILE,
            repo / BRAIN_DIR_NAME / ANALYSIS_REPORT_FILE,
        ):
            if candidate.is_file():
                try:
                    raw = json.loads(candidate.read_text(encoding="utf-8"))
                    return DeepAnalysisReport.model_validate(raw)
                except Exception as exc:
                    logger.debug("Skipping unreadable analysis report %s: %s", candidate, exc)
        return None

    async def _run_analysis(
        pid: str,
        repo: Path,
        *,
        init_git: bool,
        initial_commit: bool,
        allow_snapshot_map: bool = True,
    ) -> None:
        _ = allow_snapshot_map
        try:
            async def _on_stage(stage: str, detail: str) -> None:
                prepare_state[pid] = {
                    "status": "preparing",
                    "stage": stage,
                    "detail": detail,
                    "error_code": None,
                }
                if event_log is not None:
                    try:
                        with session_scope(session_factory) as session:
                            rec = event_log.append(
                                session,
                                project_id=pid,
                                type="analysis_stage",
                                payload={"stage": stage, "detail": detail},
                            )
                        event_log.publish(rec)
                    except Exception as exc:
                        logger.debug("Ignoring analysis stage event error for %s: %s", pid, exc)

            await _on_stage("initializing", "Inspecting workspace structure and ignore rules...")
            await asyncio.to_thread(repo.mkdir, parents=True, exist_ok=True)
            has_git = await asyncio.to_thread((repo / ".git").exists)
            if init_git and not has_git:
                await asyncio.to_thread(_init_git, repo)
                has_git = True
            if initial_commit and has_git:
                await asyncio.to_thread(_initial_commit, repo)

            await asyncio.to_thread(write_graph_ignore, repo)
            inspection = await asyncio.to_thread(inspect_folder, repo)
            brain_dir = repo / BRAIN_DIR_NAME
            await asyncio.to_thread(brain_dir.mkdir, parents=True, exist_ok=True)
            entry_points = await asyncio.to_thread(_find_entry_points, repo)
            frameworks = await asyncio.to_thread(_detect_test_frameworks, repo)
            commit_sha = await asyncio.to_thread(_head_sha, repo)

            base_rules_bullets: list[str] = []
            for doc_name in ("AGENTS.md", "CLAUDE.md", "policy.toml", "architecture.toml"):
                if (repo / doc_name).is_file():
                    bullets = _extract_rule_bullets(_read_text(repo / doc_name, max_bytes=32_000), limit=5)
                    for b in bullets:
                        base_rules_bullets.append(f"[{doc_name}] {b}")
                        if len(base_rules_bullets) >= 12:
                            break
                if len(base_rules_bullets) >= 12:
                    break

            report, map_result, _code_graph, top_modules = await deep_analyzer.analyze(
                project_id=pid,
                repo=repo,
                commit_sha=commit_sha,
                entry_points=entry_points,
                frameworks=frameworks,
                base_rules_bullets=base_rules_bullets,
                on_stage=_on_stage,
            )

            await _on_stage("writing_analysis", "Writing PROJECT_ANALYSIS.md summary...")
            markdown = await asyncio.to_thread(
                _render_analysis,
                repo,
                inspection,
                map_result,
                now=datetime.now(UTC),
                entry_points=entry_points,
                frameworks=frameworks,
                top_modules_override=top_modules,
                report=report,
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
                prepared=True,
            )
            prepare_state[pid] = {
                "status": "ready",
                "stage": "ready",
                "detail": (
                    f"Deep Analysis complete: {report.codemap_provider} ({report.codemap_nodes} symbols), "
                    f"RepoMap ({report.repomap_tokens} tok), Brain verified."
                ),
                "error_code": None,
            }
        except GladronError as exc:
            logger.warning("onboarding analysis failed for %s: %s", pid, exc.message)
            _set_onboarding(pid, {"status": "failed", "error_code": exc.code}, prepared=False)
            prepare_state[pid] = {
                "status": "failed",
                "stage": "failed",
                "detail": exc.message,
                "error_code": exc.code,
            }
        except OSError as exc:
            logger.warning("onboarding analysis failed for %s: %s", pid, exc)
            _set_onboarding(pid, {"status": "failed", "error_code": "OS_ERROR"}, prepared=False)
            prepare_state[pid] = {
                "status": "failed",
                "stage": "failed",
                "detail": str(exc),
                "error_code": "OS_ERROR",
            }
        except Exception:
            logger.exception("onboarding analysis crashed for %s", pid)
            _set_onboarding(pid, {"status": "failed", "error_code": "ANALYSIS_ERROR"}, prepared=False)
            prepare_state[pid] = {
                "status": "failed",
                "stage": "failed",
                "detail": "Unexpected analysis error",
                "error_code": "ANALYSIS_ERROR",
            }
        finally:
            running.discard(pid)

    router = APIRouter(
        tags=["workspace"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.get("/api/projects", response_model=list[ProjectItemResponse])
    async def list_projects() -> list[ProjectItemResponse]:
        with session_scope(session_factory) as session:
            projects = session.scalars(
                select(models_core.Project).order_by(models_core.Project.created_at.asc())
            ).all()
            return [_project_to_item_response(p) for p in projects]

    @router.post("/api/projects", response_model=ProjectItemResponse)
    async def create_project(body: CreateProjectRequest) -> ProjectItemResponse:
        resolved = resolve_within(body.repo_path, roots, must_exist=False)
        inspection = await asyncio.to_thread(inspect_folder, resolved)
        existing_codebase = not inspection.is_empty
        onboarding_status = "pending_approval" if existing_codebase else "ready"

        if not existing_codebase:
            resolved.mkdir(parents=True, exist_ok=True)
            brain_dir = resolved / BRAIN_DIR_NAME
            brain_dir.mkdir(parents=True, exist_ok=True)

        onboarding: dict[str, object] = {
            "status": onboarding_status,
            "is_existing_codebase": existing_codebase,
        }

        pid = new_id()
        with session_scope(session_factory) as session:
            proj = models_core.Project(
                id=pid,
                name=body.name,
                target_repo_path=str(resolved),
                base_branch=body.base_branch,
                run_state=RunState.IDLE,
                run_version=1,
                auto_pilot=False,
                settings_json={"onboarding": onboarding, "prepared": False},
            )
            session.add(proj)
            session.flush()

            if event_log is not None:
                record = emit(
                    event_log,
                    session,
                    project_id=pid,
                    model=ProjectCreated(
                        project_id=pid,
                        name=proj.name,
                        repo_path=str(resolved),
                        base_branch=proj.base_branch,
                    ),
                )
                session.flush()
                if record is not None:
                    event_log.publish(record)

            return _project_to_item_response(proj)

    @router.patch("/api/projects/{pid}", response_model=ProjectItemResponse)
    async def patch_project(pid: str, body: PatchProjectRequest) -> ProjectItemResponse:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")

            s_json: dict[str, object] = (
                dict(project.settings_json)
                if isinstance(project.settings_json, dict)
                else {}
            )

            if body.name is not None:
                project.name = body.name.strip()

            if body.execution_policy is not None:
                project.auto_pilot = body.execution_policy == "turbo"
                s_json["execution_policy"] = body.execution_policy
            elif body.auto_pilot is not None:
                project.auto_pilot = body.auto_pilot
                s_json["execution_policy"] = "turbo" if body.auto_pilot else "manual"

            if body.stage_models is not None:
                sanitized_stages: dict[str, str] = {}
                for stage_key, route_val in body.stage_models.items():
                    clean_key = stage_key.strip()
                    if clean_key not in _ALLOWED_STAGE_KEYS:
                        raise ValidationFailure(
                            f"Unsupported stage key '{stage_key}'",
                            details={
                                "stage": stage_key,
                                "allowed": sorted(_ALLOWED_STAGE_KEYS),
                            },
                        )
                    clean_val = route_val.strip()
                    if clean_val:
                        sanitized_stages[clean_key] = clean_val
                s_json["stage_models"] = sanitized_stages

            if "model_preference" in body.model_fields_set:
                pref = body.model_preference.strip() if body.model_preference else ""
                if pref:
                    s_json["model_preference"] = pref
                else:
                    s_json.pop("model_preference", None)

            if "reviewer_preference" in body.model_fields_set:
                rev_pref = body.reviewer_preference.strip() if body.reviewer_preference else ""
                if rev_pref:
                    s_json["reviewer_preference"] = rev_pref
                else:
                    s_json.pop("reviewer_preference", None)

            if body.permissions is not None:
                s_json["permissions"] = body.permissions.model_dump()

            project.settings_json = s_json
            session.flush()
            return _project_to_item_response(project)

    @router.delete("/api/projects/{pid}", response_model=DeleteProjectResponse)
    async def delete_project(pid: str) -> DeleteProjectResponse:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")
            session.delete(project)
        return DeleteProjectResponse(deleted=True, project_id=pid)

    @router.get("/api/projects/{pid}/events")
    async def get_project_events(
        pid: str,
        since_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, object]]:
        clamped_limit = min(limit, 500)
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")

            events = session.scalars(
                select(models_ext.Event)
                .where(models_ext.Event.project_id == pid, models_ext.Event.seq > since_seq)
                .order_by(models_ext.Event.seq.asc())
                .limit(clamped_limit)
            ).all()

            return [
                {
                    "id": e.id,
                    "project_id": e.project_id,
                    "seq": e.seq,
                    "event_seq": e.seq,
                    "type": e.type,
                    "payload": e.payload_json,
                    "hash": e.hash,
                    "created_at": to_iso_z(e.created_at),
                }
                for e in events
            ]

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
    ) -> ApproveAnalysisResponse:
        project = _load_project(pid)
        repo = Path(project.target_repo_path)
        if pid in running or _onboarding(project).get("status") == "analyzing":
            return ApproveAnalysisResponse(status="analyzing")

        _set_onboarding(pid, {"status": "analyzing"})
        running.add(pid)
        task = asyncio.create_task(
            _run_analysis(
                pid,
                repo,
                init_git=body.init_git,
                initial_commit=body.initial_commit,
            )
        )
        active_tasks.add(task)
        task.add_done_callback(active_tasks.discard)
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
        persisted = await asyncio.to_thread(_load_persisted_report, pid, repo)
        return AnalysisStatusResponse(
            status=status,
            inspection=_inspection_response(inspection),
            summary_markdown=summary,
            error_code=error_code if isinstance(error_code, str) else None,
            tool_checks=persisted.tool_checks if persisted is not None else [],
            brain_ready=persisted.self_check_passed if persisted is not None else False,
            repomap_tokens=persisted.repomap_tokens if persisted is not None else 0,
            codemap_nodes=persisted.codemap_nodes if persisted is not None else 0,
            codemap_edges=persisted.codemap_edges if persisted is not None else 0,
        )

    @router.get("/api/projects/{pid}/analysis/report", response_model=DeepAnalysisReport)
    async def get_analysis_report(pid: str) -> DeepAnalysisReport:
        project = _load_project(pid)
        repo = Path(project.target_repo_path)
        persisted = await asyncio.to_thread(_load_persisted_report, pid, repo)
        if persisted is None:
            raise NotFoundError(f"deep analysis report for project '{pid}' not found")
        return persisted

    @router.post("/api/projects/{pid}/prepare", response_model=PrepareProjectStatusResponse)
    async def prepare_project(
        pid: str,
        body: PrepareProjectRequest | None = None,
    ) -> PrepareProjectStatusResponse:
        req = body if body is not None else PrepareProjectRequest()
        project = _load_project(pid)
        repo = Path(project.target_repo_path)
        settings_map = project.settings_json if isinstance(project.settings_json, dict) else {}
        already_prepared = settings_map.get("prepared") is True
        analysis_path = repo / BRAIN_DIR_NAME / ANALYSIS_FILE

        if pid in running or _onboarding(project).get("status") == "analyzing":
            cur = prepare_state.get(pid, {})
            return PrepareProjectStatusResponse(
                project_id=pid,
                status="preparing",
                is_prepared=False,
                stage=str(cur.get("stage") or "preparing"),
                detail=cur.get("detail") or "Preparation in progress...",
                error_code=None,
            )

        if already_prepared and not req.force and analysis_path.is_file():
            raw = await asyncio.to_thread(
                analysis_path.read_text, encoding="utf-8", errors="replace"
            )
            return PrepareProjectStatusResponse(
                project_id=pid,
                status="ready",
                is_prepared=True,
                stage="ready",
                detail="Project already prepared.",
                summary_markdown=raw[:SUMMARY_MAX_BYTES],
            )

        _set_onboarding(pid, {"status": "analyzing"}, prepared=False)
        prepare_state[pid] = {
            "status": "preparing",
            "stage": "initializing",
            "detail": "Starting project preparation...",
            "error_code": None,
        }
        running.add(pid)
        task = asyncio.create_task(
            _run_analysis(
                pid,
                repo,
                init_git=req.init_git,
                initial_commit=req.initial_commit,
                allow_snapshot_map=True,
            )
        )
        active_tasks.add(task)
        task.add_done_callback(active_tasks.discard)
        return PrepareProjectStatusResponse(
            project_id=pid,
            status="preparing",
            is_prepared=False,
            stage="initializing",
            detail="Starting project preparation...",
        )

    @router.get(
        "/api/projects/{pid}/prepare/status",
        response_model=PrepareProjectStatusResponse,
    )
    async def get_prepare_status(pid: str) -> PrepareProjectStatusResponse:
        project = _load_project(pid)
        repo = Path(project.target_repo_path)
        settings_map = project.settings_json if isinstance(project.settings_json, dict) else {}
        onboarding = _onboarding(project)
        analysis_path = repo / BRAIN_DIR_NAME / ANALYSIS_FILE
        summary: str | None = None
        if analysis_path.is_file():
            raw = await asyncio.to_thread(
                analysis_path.read_text, encoding="utf-8", errors="replace"
            )
            summary = raw[:SUMMARY_MAX_BYTES]

        is_prepared = settings_map.get("prepared") is True or (
            onboarding.get("status") == "ready" and bool(onboarding.get("analyzed_at"))
        )
        cur = prepare_state.get(pid, {})
        ob_status = onboarding.get("status")
        if pid in running or ob_status == "analyzing":
            return PrepareProjectStatusResponse(
                project_id=pid,
                status="preparing",
                is_prepared=False,
                stage=str(cur.get("stage") or "preparing"),
                detail=cur.get("detail") or "Preparing project workspace...",
                error_code=None,
                summary_markdown=summary,
            )
        if ob_status == "failed":
            err = onboarding.get("error_code")
            return PrepareProjectStatusResponse(
                project_id=pid,
                status="failed",
                is_prepared=False,
                stage="failed",
                detail=cur.get("detail") or "Preparation failed.",
                error_code=err if isinstance(err, str) else "ANALYSIS_ERROR",
                summary_markdown=summary,
            )
        persisted = await asyncio.to_thread(_load_persisted_report, pid, repo)
        extra_kwargs: dict[str, object] = (
            {
                "tool_checks": persisted.tool_checks,
                "brain_ready": persisted.self_check_passed,
                "repomap_tokens": persisted.repomap_tokens,
                "codemap_nodes": persisted.codemap_nodes,
                "codemap_edges": persisted.codemap_edges,
            }
            if persisted is not None
            else {}
        )
        if is_prepared:
            return PrepareProjectStatusResponse(
                project_id=pid,
                status="ready",
                is_prepared=True,
                stage="ready",
                detail=cur.get("detail") or "Project prepared and ready.",
                error_code=None,
                summary_markdown=summary,
                tool_checks=persisted.tool_checks if persisted is not None else [],
                brain_ready=persisted.self_check_passed if persisted is not None else False,
                repomap_tokens=persisted.repomap_tokens if persisted is not None else 0,
                codemap_nodes=persisted.codemap_nodes if persisted is not None else 0,
                codemap_edges=persisted.codemap_edges if persisted is not None else 0,
            )
        _ = extra_kwargs
        return PrepareProjectStatusResponse(
            project_id=pid,
            status="idle",
            is_prepared=False,
            stage="idle",
            detail="Click Analyze & Prepare Project to index codebase and seed Brain Rules.",
            error_code=None,
            summary_markdown=summary,
        )

    def _collect_stale_projects() -> list[tuple[str, Path]]:
        with session_scope(session_factory) as session:
            projects = session.query(models_core.Project).all()
            candidates: list[tuple[str, Path]] = []
            for project in projects:
                if project.id in running:
                    continue
                onboarding = _onboarding(project)
                ob_status = onboarding.get("status")
                if ob_status in ("pending_approval", "analyzing"):
                    continue
                repo = Path(project.target_repo_path)
                if not repo.is_dir():
                    continue
                analysis_path = repo / BRAIN_DIR_NAME / ANALYSIS_FILE
                analysis_text = _read_text(analysis_path) if analysis_path.is_file() else ""
                stale = "- truncated: yes" in analysis_text or "- status: degraded" in analysis_text
                if not stale and ob_status == "ready":
                    inspection = inspect_folder(repo)
                    if not inspection.is_empty and (
                        not analysis_path.is_file() or _is_rules_empty(brain_for(project.id))
                    ):
                        stale = True
                if stale:
                    candidates.append((project.id, repo))
            return candidates

    async def _startup_refresh_stale_projects() -> None:
        """Auto-refresh existing ready projects whose analysis or Brain rules are stale."""
        try:
            candidates = await asyncio.to_thread(_collect_stale_projects)
        except Exception:
            logger.debug("Skipping startup workspace refresh scan", exc_info=True)
            return

        for pid, repo in candidates:
            if pid in running:
                continue
            _set_onboarding(pid, {"status": "analyzing"})
            running.add(pid)
            task = asyncio.create_task(
                _run_analysis(pid, repo, init_git=False, initial_commit=False)
            )
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)

    router.on_startup.append(_startup_refresh_stale_projects)
    return router
