"""API router for code map operations, status, ad-hoc queries, and reports."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session, sessionmaker

from app.api.health import register_active_task_counter
from app.codemap.freshness import MapManager, trusted_map_dir
from app.codemap.provider import QueryResult
from app.codemap.service import CodeMapService
from app.core.auth import TokenAuth
from app.core.config import DataDirs
from app.core.errors import ExecError, NotFoundError
from app.core.middleware import make_auth_dependency
from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run
from app.core.types import FrozenModel
from app.db import models_core
from app.db.models_ext import CodeMapState
from app.memory.brain_store import validate_project_id

logger = logging.getLogger(__name__)

MAX_REPORT_BYTES: Final[int] = 200 * 1024
_SNAPSHOT_COMMIT_SHA: Final[str] = "0" * 40
_ON_DEMAND_TIMEOUT_S: Final[float] = 20.0
_COMMIT_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{7,64}$")


@dataclass(frozen=True, slots=True)
class _GraphNode:
    id: str
    label: str
    kind: str
    file: str


@dataclass(frozen=True, slots=True)
class _GraphEdge:
    source: str
    target: str
    kind: str


def _parse_graph_json(raw: Mapping[str, object]) -> tuple[list[_GraphNode], list[_GraphEdge]]:
    """Extract normalized nodes and edges from builtin_python or graphify graph.json."""
    raw_nodes = raw.get("nodes")
    raw_edges = raw.get("edges") if isinstance(raw.get("edges"), list) else raw.get("links")

    nodes: list[_GraphNode] = []
    seen_ids: set[str] = set()
    if isinstance(raw_nodes, list):
        for item in raw_nodes:
            if not isinstance(item, Mapping):
                continue
            nid = str(item.get("id") or "").strip()
            if not nid or nid in seen_ids:
                continue
            seen_ids.add(nid)
            label = str(item.get("name") or item.get("label") or nid).strip()
            kind = str(
                item.get("kind") or item.get("file_type") or item.get("type") or "NODE"
            ).strip()
            file_path = str(item.get("file") or item.get("source_file") or "").strip()
            nodes.append(_GraphNode(id=nid, label=label, kind=kind, file=file_path))

    edges: list[_GraphEdge] = []
    if isinstance(raw_edges, list):
        for item in raw_edges:
            if not isinstance(item, Mapping):
                continue
            src = str(item.get("source") or "").strip()
            tgt = str(item.get("target") or "").strip()
            if not src or not tgt:
                continue
            rel = str(item.get("kind") or item.get("relation") or item.get("type") or "EDGE").strip()
            edges.append(_GraphEdge(source=src, target=tgt, kind=rel))

    return nodes, edges


def _render_report_md_from_json(
    data: Mapping[str, object],
    *,
    project_id: str,
    commit_sha: str,
    provider: str | None = None,
) -> str:
    """Deterministically synthesize GRAPH_REPORT.md from graph.json."""
    nodes, edges = _parse_graph_json(data)
    degree: dict[str, int] = {n.id: 0 for n in nodes}
    file_of_id: dict[str, str] = {n.id: n.file for n in nodes if n.file}
    file_sym_counts: dict[str, int] = {}
    for n in nodes:
        if n.file:
            file_sym_counts[n.file] = file_sym_counts.get(n.file, 0) + 1

    file_degree: dict[str, int] = {}
    for edge in edges:
        if edge.source in degree:
            degree[edge.source] += 1
        if edge.target in degree:
            degree[edge.target] += 1
        src_file = file_of_id.get(edge.source)
        tgt_file = file_of_id.get(edge.target)
        if src_file:
            file_degree[src_file] = file_degree.get(src_file, 0) + 1
        if tgt_file and tgt_file != src_file:
            file_degree[tgt_file] = file_degree.get(tgt_file, 0) + 1

    top_files = sorted(
        file_sym_counts.items(),
        key=lambda item: (-file_degree.get(item[0], 0), -item[1], item[0]),
    )[:15]
    top_nodes = sorted(
        nodes,
        key=lambda n: (-degree.get(n.id, 0), n.file, n.label, n.id),
    )[:20]

    provider_label = provider or str(data.get("provider") or "codemap")
    lines: list[str] = [
        "# Code Map Report",
        "",
        "## Summary",
        f"- Project: `{project_id}`",
        f"- Provider: `{provider_label}`",
        f"- Commit: `{commit_sha[:12]}`",
        f"- Symbols (nodes): {len(nodes)}",
        f"- Relationships (edges): {len(edges)}",
        "",
        "## Top Connected Files",
    ]
    if top_files:
        for fpath, cnt in top_files:
            lines.append(f"- `{fpath}` ({cnt} symbols, {file_degree.get(fpath, 0)} connections)")
    else:
        lines.append("- No source files indexed.")

    lines.extend(["", "## Top Connected Symbols"])
    if top_nodes:
        for node in top_nodes:
            loc = f" in `{node.file}`" if node.file else ""
            lines.append(f"- `{node.label}` ({node.kind}){loc} — {degree.get(node.id, 0)} connections")
    else:
        lines.append("- No symbols indexed.")

    return "\n".join(lines) + "\n"


class QueryRequestBody(FrozenModel):
    """Payload for code map ad-hoc semantic questions."""

    question: str


class PathRequestBody(FrozenModel):
    """Payload for dependency path queries between symbols."""

    source: str
    target: str


class ExplainRequestBody(FrozenModel):
    """Payload for symbol explanation queries."""

    symbol: str


def build_codemap_router(
    *,
    token_auth: TokenAuth,
    service: CodeMapService,
    map_manager: MapManager,
    session_factory: sessionmaker[Session],
    resolve_repo_state: Callable[[str], tuple[Path, Path, str]] | None = None,
) -> APIRouter:
    """Build and configure FastAPI router for code map endpoints."""

    def _verify_project(project_id: str) -> str:
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(models_core.Project, valid_id)
            if proj is None:
                raise NotFoundError(f"project {valid_id} not found")
        return valid_id

    def _default_resolve_repo(project_id: str) -> tuple[Path, Path, str]:
        with session_factory() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            repo_str = getattr(proj, "repo_path", getattr(proj, "target_repo_path", ""))
            repo = Path(repo_str)
        head_sha = _SNAPSHOT_COMMIT_SHA
        if repo.is_dir():
            try:
                res = safe_run(["git", "rev-parse", "HEAD"], cwd=repo, timeout_s=15.0)
                if res.returncode == 0:
                    candidate = res.stdout.strip().lower()
                    if _COMMIT_SHA_RE.match(candidate):
                        head_sha = candidate
            except (ExecError, OSError):
                head_sha = _SNAPSHOT_COMMIT_SHA
        return (repo, repo, head_sha)

    def _get_dirs() -> DataDirs | None:
        dirs = getattr(map_manager, "dirs", getattr(map_manager, "_dirs", None))
        return dirs if isinstance(dirs, DataDirs) else None

    async def _ensure_map_ready(
        project_id: str,
        *,
        accept_files: tuple[str, ...] = ("graph.json",),
    ) -> CodeMapState | None:
        """Return latest OK/DEGRADED state with expected artifacts on disk, building on demand if missing."""
        dirs = _get_dirs()
        latest = map_manager.latest_ok(project_id)
        if latest is not None:
            if dirs is None:
                return latest
            trusted_dir = trusted_map_dir(dirs, project_id, latest.commit_sha)
            if any((trusted_dir / fname).is_file() for fname in accept_files):
                return latest

        try:
            if resolve_repo_state is not None:
                repo, checkout, head_sha = resolve_repo_state(project_id)
            else:
                repo, checkout, head_sha = _default_resolve_repo(project_id)
        except Exception:
            logger.warning("On-demand repo resolution failed for project %s", project_id, exc_info=True)
            return latest

        if not checkout.is_dir():
            return latest

        try:
            await map_manager.ensure_fresh(
                project_id,
                repo,
                checkout,
                head_sha,
                wait_s=_ON_DEMAND_TIMEOUT_S,
            )
        except Exception:
            logger.warning("On-demand code map build failed for project %s", project_id, exc_info=True)

        return map_manager.latest_ok(project_id)

    router = APIRouter(
        prefix="/api/projects/{project_id}/codemap",
        dependencies=[Depends(make_auth_dependency(token_auth))],
        tags=["codemap"],
    )

    @router.get("/status")
    async def get_status(project_id: str) -> dict[str, object]:
        valid_id = _verify_project(project_id)
        await _ensure_map_ready(valid_id, accept_files=("graph.json", "GRAPH_REPORT.md"))
        return service.status(valid_id)

    @router.post("/query")
    async def post_query(project_id: str, body: QueryRequestBody) -> QueryResult:
        valid_id = _verify_project(project_id)
        await _ensure_map_ready(valid_id)
        return service.query(valid_id, body.question)

    @router.post("/path")
    async def post_path(project_id: str, body: PathRequestBody) -> QueryResult:
        valid_id = _verify_project(project_id)
        await _ensure_map_ready(valid_id)
        return service.path(valid_id, body.source, body.target)

    @router.post("/explain")
    async def post_explain(project_id: str, body: ExplainRequestBody) -> QueryResult:
        valid_id = _verify_project(project_id)
        await _ensure_map_ready(valid_id)
        return service.explain(valid_id, body.symbol)

    @router.get("/report", response_class=PlainTextResponse)
    async def get_report(project_id: str) -> Response:
        valid_id = _verify_project(project_id)
        latest = await _ensure_map_ready(valid_id, accept_files=("GRAPH_REPORT.md", "graph.json"))
        if latest is None:
            raise NotFoundError("no code map report available")

        dirs = _get_dirs()
        if dirs is None:
            raise NotFoundError("code map data directory not configured")

        trusted_dir = trusted_map_dir(dirs, valid_id, latest.commit_sha)
        report_file = trusted_dir / "GRAPH_REPORT.md"
        if report_file.is_file():
            try:
                content = report_file.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise NotFoundError(f"unable to read GRAPH_REPORT.md: {exc}") from exc
        else:
            graph_json_file = trusted_dir / "graph.json"
            if not graph_json_file.is_file():
                raise NotFoundError("GRAPH_REPORT.md not found")
            try:
                raw_json = graph_json_file.read_text(encoding="utf-8", errors="replace")
                parsed = json.loads(raw_json)
            except (OSError, json.JSONDecodeError) as exc:
                raise NotFoundError(f"unable to read graph.json: {exc}") from exc
            if not isinstance(parsed, Mapping):
                raise NotFoundError("graph.json root must be an object")

            content = _render_report_md_from_json(
                parsed,
                project_id=valid_id,
                commit_sha=latest.commit_sha,
                provider=latest.provider,
            )
            try:
                report_file.write_text(content, encoding="utf-8", newline="\n")
            except OSError:
                logger.warning(
                    "Unable to cache synthesized GRAPH_REPORT.md at %s",
                    report_file,
                    exc_info=True,
                )

        if len(content) > MAX_REPORT_BYTES:
            content = content[:MAX_REPORT_BYTES]

        clean_content = get_redactor().redact(content)
        return PlainTextResponse(clean_content)

    active_refresh_tasks: set[asyncio.Task[None]] = set()
    register_active_task_counter("codemap_refresh", lambda: len(active_refresh_tasks))

    @router.post("/refresh", status_code=202)
    async def post_refresh(
        project_id: str,
        request: Request,
    ) -> dict[str, str]:
        valid_id = _verify_project(project_id)

        async def _do_refresh() -> None:
            try:
                if resolve_repo_state is not None:
                    repo, checkout, head_sha = resolve_repo_state(valid_id)
                else:
                    repo, checkout, head_sha = _default_resolve_repo(valid_id)
                await map_manager.ensure_fresh(
                    valid_id,
                    repo,
                    checkout,
                    head_sha,
                    wait_s=_ON_DEMAND_TIMEOUT_S,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background code map refresh failed for project %s", valid_id)

        task = asyncio.create_task(_do_refresh())
        active_refresh_tasks.add(task)
        task.add_done_callback(active_refresh_tasks.discard)
        app_tasks = getattr(getattr(request, "app", None), "state", None)
        tracked_set = getattr(app_tasks, "active_tasks", None)
        if isinstance(tracked_set, set):
            tracked_set.add(task)
            task.add_done_callback(tracked_set.discard)

        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=_ON_DEMAND_TIMEOUT_S)
        except TimeoutError:
            logger.warning(
                "Code map refresh timed out awaiting completion for project %s; continuing in background",
                valid_id,
            )
        return {"status": "started"}

    return router
