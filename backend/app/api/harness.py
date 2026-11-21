"""Authenticated REST endpoints for V5 Harness UPDATE mode, staged Apply/Rollback, and CPAC telemetry."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.provider import CodeGraph
from app.core.auth import TokenAuth
from app.core.errors import NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.db import models_core
from app.db.models_ext import CostLedger
from app.db.session import session_scope
from app.harness.diff_reviewer import CrossModelDiffReviewer
from app.harness.engine import ChangeResult, HarnessEngine, HarnessRouter
from app.harness.update_mode import AskResponse, UpdateModeController, detect_update_intent
from app.harness.verify_loop import StageCommand


def autodetect_verify_commands(
    repo_root: Path,
    *,
    isolated_worktree: bool = False,
) -> list[StageCommand]:
    """Discover zero-config local type/lint verification commands for a project repository."""
    commands: list[StageCommand] = []
    if not repo_root.is_dir():
        return commands

    # TypeScript check requires node_modules visible in cwd (skip in detached temp worktree
    # where gitignored node_modules is absent; Stage 0 tree-sitter TS/TSX AST guard still runs)
    if not isolated_worktree and (repo_root / "tsconfig.json").is_file():
        for rel_bin in (
            Path("node_modules") / ".bin" / "tsc.cmd",
            Path("node_modules") / ".bin" / "tsc",
        ):
            tsc_bin = repo_root / rel_bin
            if tsc_bin.is_file():
                commands.append(
                    StageCommand(
                        stage="stage_1_lint_type",
                        tool="tsc",
                        argv=[str(tsc_bin), "--noEmit"],
                        timeout_s=90.0,
                    )
                )
                break

    # Python ruff lint works cleanly in detached worktrees without site-packages
    if (repo_root / "pyproject.toml").is_file():
        for rel_bin in (
            Path(".venv") / "Scripts" / "ruff.exe",
            Path(".venv") / "bin" / "ruff",
        ):
            ruff_bin = repo_root / rel_bin
            if ruff_bin.is_file():
                commands.append(
                    StageCommand(
                        stage="stage_1_lint_type",
                        tool="ruff",
                        argv=[str(ruff_bin), "check", "."],
                        timeout_s=60.0,
                    )
                )
                break

    return commands


class HarnessUpdateRequest(FrozenModel):
    """Request payload for running a verified UPDATE or read-only ask turn via HarnessEngine."""

    prompt: str = Field(min_length=1, max_length=32_000)
    session_key: str = Field(default="default", min_length=1, max_length=64)
    mode: Literal["auto", "ask", "update"] = "update"
    target_files: list[str] = Field(default_factory=list)
    acceptance_criteria: str = ""
    verify_commands: list[StageCommand] = Field(default_factory=list)
    max_attempts: int = Field(default=3, ge=1, le=10)
    stage_in_worktree: bool = True
    task_id: str | None = None


class HarnessUpdateResponse(FrozenModel):
    """Response from POST /api/projects/{project_id}/harness/update."""

    resolved_mode: Literal["ask", "update"]
    stage_id: str | None = None
    change_result: ChangeResult | None = None
    ask_response: AskResponse | None = None


class StagedActionRequest(FrozenModel):
    """Request payload targeting a staged worktree change for apply or rollback."""

    stage_id: str = Field(min_length=1, max_length=64)


class StagedActionResponse(FrozenModel):
    """Outcome of applying or rolling back a staged harness worktree diff."""

    stage_id: str
    status: Literal["staged", "applied", "rolled_back"]
    files_touched: list[str] = Field(default_factory=list)


class HarnessTelemetryResponse(FrozenModel):
    """Live rolling CPAC, cache hit ratio, and net savings telemetry from CostLedger."""

    project_id: str
    total_calls: int = Field(ge=0)
    accepted_tasks: int = Field(ge=0)
    cpac_usd: float | None = None
    total_cost_usd: float = Field(ge=0.0)
    cache_savings_usd: float = 0.0
    cache_hit_ratio: float = Field(ge=0.0, le=1.0)
    first_pass_rate: float = Field(ge=0.0, le=1.0)
    tokens_in: int = Field(ge=0)
    tokens_cache_read: int = Field(ge=0)
    tokens_cache_write: int = Field(ge=0)
    tokens_out: int = Field(ge=0)


def build_harness_router(
    *,
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    router: HarnessRouter,
    controller: UpdateModeController | None = None,
    diff_reviewer: CrossModelDiffReviewer | None = None,
    graph_for: Callable[[str], CodeGraph | None] | None = None,
) -> APIRouter:
    """Build the authenticated FastAPI router exposing V5 Harness UPDATE, Apply/Rollback, and Telemetry."""
    active_controller = (
        controller
        if controller is not None
        else UpdateModeController(HarnessEngine(router=router, diff_reviewer=diff_reviewer))
    )

    api_router = APIRouter(
        prefix="/api/projects/{project_id}/harness",
        tags=["harness"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    def _require_project(session: Session, project_id: str) -> models_core.Project:
        project = session.get(models_core.Project, project_id)
        if project is None:
            raise NotFoundError(f"project '{project_id}' not found")
        return project

    @api_router.post("/update", response_model=HarnessUpdateResponse)
    async def harness_update(
        project_id: str,
        body: HarnessUpdateRequest,
    ) -> HarnessUpdateResponse:
        if not body.prompt.strip():
            raise ValidationFailure("prompt must not be blank")

        with session_scope(session_factory) as session:
            project = _require_project(session, project_id)
            repo_root = Path(project.target_repo_path)

        resolved_graph = graph_for(project_id) if graph_for is not None else None
        resolved_mode = detect_update_intent(body.prompt, requested=body.mode)
        if resolved_mode == "ask":
            ask_res = await active_controller.run_ask(
                project_id=project_id,
                session_key=body.session_key,
                repo_root=repo_root,
                prompt=body.prompt,
                target_symbols=[(f, None) for f in body.target_files],
                graph=resolved_graph,
            )
            return HarnessUpdateResponse(
                resolved_mode="ask",
                ask_response=ask_res,
            )

        if body.stage_in_worktree and not (repo_root / ".git").exists():
            raise ValidationFailure(
                "Isolated staging requires a Git repository in the project folder "
                "(run 'git init' and make an initial commit first)."
            )

        effective_verify = (
            list(body.verify_commands)
            if body.verify_commands
            else autodetect_verify_commands(
                repo_root,
                isolated_worktree=body.stage_in_worktree,
            )
        )

        change_res, staged = await active_controller.run_update(
            project_id=project_id,
            session_key=body.session_key,
            repo_root=repo_root,
            prompt=body.prompt,
            target_files=body.target_files,
            acceptance_criteria=body.acceptance_criteria,
            verify_commands=effective_verify,
            max_attempts=body.max_attempts,
            task_id=body.task_id,
            stage_in_worktree=body.stage_in_worktree,
            graph=resolved_graph,
        )
        return HarnessUpdateResponse(
            resolved_mode="update",
            stage_id=staged.stage_id if staged is not None else None,
            change_result=change_res,
        )

    @api_router.post("/apply", response_model=StagedActionResponse)
    async def harness_apply(
        project_id: str,
        body: StagedActionRequest,
    ) -> StagedActionResponse:
        with session_scope(session_factory) as session:
            _require_project(session, project_id)

        staged = active_controller.get_staged(body.stage_id)
        if staged.project_id != project_id:
            raise NotFoundError(f"Staged change '{body.stage_id}' not found in project '{project_id}'")

        updated = await active_controller.apply_staged(body.stage_id)
        return StagedActionResponse(
            stage_id=updated.stage_id,
            status=updated.status,
            files_touched=updated.files_touched,
        )

    @api_router.post("/rollback", response_model=StagedActionResponse)
    async def harness_rollback(
        project_id: str,
        body: StagedActionRequest,
    ) -> StagedActionResponse:
        with session_scope(session_factory) as session:
            _require_project(session, project_id)

        staged = active_controller.get_staged(body.stage_id)
        if staged.project_id != project_id:
            raise NotFoundError(f"Staged change '{body.stage_id}' not found in project '{project_id}'")

        updated = await active_controller.rollback_staged(body.stage_id)
        return StagedActionResponse(
            stage_id=updated.stage_id,
            status=updated.status,
            files_touched=updated.files_touched,
        )

    @api_router.get("/telemetry", response_model=HarnessTelemetryResponse)
    def harness_telemetry(project_id: str) -> HarnessTelemetryResponse:
        with session_scope(session_factory) as session:
            _require_project(session, project_id)
            rows = list(
                session.scalars(
                    select(CostLedger).where(CostLedger.project_id == project_id)
                ).all()
            )

        total_calls = len(rows)
        tokens_in = sum(r.tokens_in for r in rows)
        tokens_cache_read = sum(r.tokens_cache_read for r in rows)
        tokens_cache_write = sum(r.tokens_cache_write for r in rows)
        tokens_out = sum(r.tokens_out for r in rows)
        total_cost = round(sum(r.estimated_cost_usd for r in rows), 10)
        cache_savings = round(sum(r.cache_savings_usd for r in rows), 10)

        total_all_in = tokens_in + tokens_cache_read + tokens_cache_write
        cache_hit = (tokens_cache_read / total_all_in) if total_all_in > 0 else 0.0

        # Group by task_id when available to compute rolling CPAC and first-pass rate
        task_attempts: dict[str, int] = {}
        for idx, row in enumerate(rows):
            tid = row.task_id if row.task_id else f"call-{idx}"
            task_attempts[tid] = task_attempts.get(tid, 0) + 1

        accepted_tasks = len(task_attempts)
        first_pass_count = sum(1 for attempts in task_attempts.values() if attempts == 1)
        first_pass_rate = (first_pass_count / accepted_tasks) if accepted_tasks > 0 else 0.0
        cpac_usd = round(total_cost / accepted_tasks, 10) if accepted_tasks > 0 else None

        return HarnessTelemetryResponse(
            project_id=project_id,
            total_calls=total_calls,
            accepted_tasks=accepted_tasks,
            cpac_usd=cpac_usd,
            total_cost_usd=total_cost,
            cache_savings_usd=cache_savings,
            cache_hit_ratio=cache_hit,
            first_pass_rate=first_pass_rate,
            tokens_in=tokens_in,
            tokens_cache_read=tokens_cache_read,
            tokens_cache_write=tokens_cache_write,
            tokens_out=tokens_out,
        )

    return api_router
