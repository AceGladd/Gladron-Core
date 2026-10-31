"""API router for code map operations, status, ad-hoc queries, reports, and visual graphs."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Final

from fastapi import APIRouter, BackgroundTasks, Depends, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapManager, trusted_map_dir
from app.codemap.provider import QueryResult
from app.codemap.service import CodeMapService
from app.core.auth import TokenAuth
from app.core.config import DataDirs
from app.core.errors import NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run
from app.core.types import FrozenModel
from app.db import models_core
from app.memory.brain_store import validate_project_id

logger = logging.getLogger(__name__)

MAX_REPORT_BYTES: Final[int] = 200 * 1024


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
        res = safe_run(["git", "rev-parse", "HEAD"], cwd=repo, timeout_s=15.0)
        if res.returncode != 0:
            raise ValidationFailure(f"failed to resolve git HEAD in {repo}: {res.stderr}")
        head_sha = res.stdout.strip()
        return (repo, repo, head_sha)

    router = APIRouter(
        prefix="/api/projects/{project_id}/codemap",
        dependencies=[Depends(make_auth_dependency(token_auth))],
        tags=["codemap"],
    )

    @router.get("/status")
    def get_status(project_id: str) -> dict[str, object]:
        valid_id = _verify_project(project_id)
        return service.status(valid_id)

    @router.post("/query")
    def post_query(project_id: str, body: QueryRequestBody) -> QueryResult:
        valid_id = _verify_project(project_id)
        return service.query(valid_id, body.question)

    @router.post("/path")
    def post_path(project_id: str, body: PathRequestBody) -> QueryResult:
        valid_id = _verify_project(project_id)
        return service.path(valid_id, body.source, body.target)

    @router.post("/explain")
    def post_explain(project_id: str, body: ExplainRequestBody) -> QueryResult:
        valid_id = _verify_project(project_id)
        return service.explain(valid_id, body.symbol)

    @router.get("/report", response_class=PlainTextResponse)
    def get_report(project_id: str) -> Response:
        valid_id = _verify_project(project_id)
        latest = map_manager.latest_ok(valid_id)
        if latest is None:
            raise NotFoundError("no code map report available")

        dirs = getattr(map_manager, "dirs", getattr(map_manager, "_dirs", None))
        if not isinstance(dirs, DataDirs):
            raise NotFoundError("code map data directory not configured")

        trusted_dir = trusted_map_dir(dirs, valid_id, latest.commit_sha)
        report_file = trusted_dir / "GRAPH_REPORT.md"
        if not report_file.is_file():
            raise NotFoundError("GRAPH_REPORT.md not found")

        try:
            content = report_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise NotFoundError(f"unable to read GRAPH_REPORT.md: {exc}") from exc

        if len(content) > MAX_REPORT_BYTES:
            content = content[:MAX_REPORT_BYTES]

        clean_content = get_redactor().redact(content)
        return PlainTextResponse(clean_content)

    @router.get("/graph.html", response_class=HTMLResponse)
    def get_graph_html(project_id: str) -> Response:
        valid_id = _verify_project(project_id)
        latest = map_manager.latest_ok(valid_id)
        if latest is None:
            raise NotFoundError("no code map graph available")

        dirs = getattr(map_manager, "dirs", getattr(map_manager, "_dirs", None))
        if not isinstance(dirs, DataDirs):
            raise NotFoundError("code map data directory not configured")

        trusted_dir = trusted_map_dir(dirs, valid_id, latest.commit_sha)
        html_file = trusted_dir / "graph.html"
        if not html_file.is_file():
            raise NotFoundError("graph.html not found")

        try:
            html_content = html_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise NotFoundError(f"unable to read graph.html: {exc}") from exc

        headers = {
            "Content-Security-Policy": (
                "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; img-src data:"
            ),
            "X-Content-Type-Options": "nosniff",
        }
        return HTMLResponse(content=html_content, headers=headers)

    @router.post("/refresh", status_code=202)
    def post_refresh(
        project_id: str,
        background_tasks: BackgroundTasks,
    ) -> dict[str, str]:
        valid_id = _verify_project(project_id)

        async def _do_refresh() -> None:
            try:
                if resolve_repo_state is not None:
                    repo, checkout, head_sha = resolve_repo_state(valid_id)
                else:
                    repo, checkout, head_sha = _default_resolve_repo(valid_id)
                await map_manager.ensure_fresh(valid_id, repo, checkout, head_sha)
            except Exception:
                logger.exception("Background code map refresh failed for project %s", valid_id)

        background_tasks.add_task(_do_refresh)
        return {"status": "started"}

    return router
