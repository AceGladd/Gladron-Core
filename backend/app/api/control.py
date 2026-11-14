"""FastAPI router for project lifecycle, control commands, diffs, and state resync.

This module provides authenticated endpoints for listing, creating, and inspecting
projects, dispatching triage commands to the Commander, querying run state,
fetching git diffs between module checkpoints, and querying the event ledger.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.enums import RunState
from app.core.errors import NotFoundError
from app.core.event_schema import ProjectCreated, emit
from app.core.ids import new_id, to_iso_z
from app.core.middleware import make_auth_dependency
from app.core.paths import resolve_within
from app.core.triage import Commander
from app.core.types import FrozenModel
from app.core.workspace import inspect_folder
from app.db import models_core, models_ext
from app.db.session import session_scope
from app.git.repo import GitRepo
from app.memory.actor import UserActor
from app.memory.brain_store import validate_project_id

logger = logging.getLogger(__name__)

__all__ = [
    "CommandResponse",
    "CreateProjectRequest",
    "EditModuleRequest",
    "FileDiff",
    "ForcePassRequest",
    "HaltReportResponse",
    "ModuleDiffResponse",
    "ModuleSummary",
    "ProjectItemResponse",
    "ProjectStateResponse",
    "RetryFromLevelRequest",
    "SafetyModesPayload",
    "SkipModuleRequest",
    "TimeMachineRequest",
    "ToggleAutoPilotRequest",
    "WhisperRequest",
    "build_control_router",
]


def _actor() -> UserActor:
    """The only construction site of UserActor for control commands."""
    return UserActor(name="local-user", channel="api")


def _onboarding_summary(project: models_core.Project) -> tuple[str, bool]:
    """Read onboarding metadata from a project, tolerating legacy rows."""
    raw = project.settings_json or {}
    block = raw.get("onboarding")
    if not isinstance(block, dict):
        return ("ready", False)
    status = block.get("status")
    onboarding_status = status if isinstance(status, str) else "ready"
    is_existing = block.get("is_existing_codebase") is True
    return (onboarding_status, is_existing)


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


class FileDiff(FrozenModel):
    path: str
    old_content: str | None
    new_content: str | None
    truncated: bool


class ModuleDiffResponse(FrozenModel):
    base_ref: str
    head_ref: str
    files: list[FileDiff]


class CommandResponse(FrozenModel):
    ok: bool
    state: str
    message: str


class RetryFromLevelRequest(FrozenModel):
    level: int = Field(ge=2, le=5)


class WhisperRequest(FrozenModel):
    text: str = Field(min_length=1)


class TimeMachineRequest(FrozenModel):
    level: int | None = Field(default=None, ge=1, le=5)
    edited_spec: dict[str, Any] | None = None


class ForcePassRequest(FrozenModel):
    reason: str = Field(min_length=1)


class SkipModuleRequest(FrozenModel):
    reason: str = Field(min_length=1)


class EditModuleRequest(FrozenModel):
    patch: dict[str, Any]


class ToggleAutoPilotRequest(FrozenModel):
    enabled: bool
    confirm: bool = False


class ModuleSummary(FrozenModel):
    id: str
    order_index: int
    title: str
    status: str
    code_attempts: int
    kind: str


class ProjectStateResponse(FrozenModel):
    run_state: str
    run_version: int
    current_module_id: str | None
    auto_pilot: bool
    pause: dict[str, Any] | None
    last_event_seq: int
    modules: list[ModuleSummary]


class HaltReportResponse(FrozenModel):
    path: str
    content: str


class SafetyModesPayload(FrozenModel):
    """Per-project verification safety policy configuration."""

    mutation_mode: Literal["off", "warn", "block"] = "warn"
    red_team: Literal["off", "advisory", "block_high"] = "advisory"
    visual_gate: Literal["off", "auto", "on"] = "auto"
    strict_mode: bool = True


def build_control_router(
    *,
    token_auth: TokenAuth,
    commander: Commander,
    session_factory: sessionmaker[Session],
    allowed_project_roots: Sequence[Path],
) -> APIRouter:
    """Build and configure the authenticated control API router."""
    safety_fallback: dict[str, dict[str, Any]] = {}
    router = APIRouter(
        tags=["control"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.get("/api/projects", response_model=list[ProjectItemResponse])
    async def list_projects() -> list[ProjectItemResponse]:
        with session_scope(session_factory) as session:
            projects = session.scalars(
                select(models_core.Project).order_by(models_core.Project.created_at.asc())
            ).all()
            items: list[ProjectItemResponse] = []
            for p in projects:
                onboarding_status, is_existing = _onboarding_summary(p)
                items.append(
                    ProjectItemResponse(
                        id=p.id,
                        name=p.name,
                        repo_path=str(p.target_repo_path),
                        base_branch=p.base_branch,
                        created_at=to_iso_z(p.created_at),
                        onboarding_status=onboarding_status,
                        is_existing_codebase=is_existing,
                    )
                )
            return items

    @router.post("/api/projects", response_model=ProjectItemResponse)
    async def create_project(body: CreateProjectRequest) -> ProjectItemResponse:
        resolved = resolve_within(body.repo_path, allowed_project_roots, must_exist=False)
        inspection = await asyncio.to_thread(inspect_folder, resolved)
        existing_codebase = not inspection.is_empty
        onboarding_status = "pending_approval" if existing_codebase else "ready"

        if not existing_codebase:
            resolved.mkdir(parents=True, exist_ok=True)
            brain_dir = resolved / ".gladron_brain"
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
                settings_json={"onboarding": onboarding},
            )
            session.add(proj)
            session.flush()

            if hasattr(commander, "_services") and hasattr(commander._services, "event_log"):
                record = emit(
                    commander._services.event_log,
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
                if hasattr(commander._services.event_log, "publish") and record is not None:
                    commander._services.event_log.publish(record)

            return ProjectItemResponse(
                id=proj.id,
                name=proj.name,
                repo_path=str(proj.target_repo_path),
                base_branch=proj.base_branch,
                created_at=to_iso_z(proj.created_at),
                onboarding_status=onboarding_status,
                is_existing_codebase=existing_codebase,
            )

    @router.get("/api/projects/{pid}/modules/{mid}/diff", response_model=ModuleDiffResponse)
    async def get_module_diff(pid: str, mid: str) -> ModuleDiffResponse:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")

            module = session.get(models_core.Module, mid)
            if module is None or module.project_id != pid:
                raise NotFoundError(f"module '{mid}' not found in project '{pid}'")

            base_ref = module.checkpoint_ref or project.base_branch or "main"
            head_ref = module.passed_ref or module.branch_name or f"gladron/mod-{mid}"

            diff_files: list[FileDiff] = []
            repo_path = Path(project.target_repo_path)
            if (repo_path / ".git").exists():
                try:
                    repo = GitRepo(repo_path)
                    changed = repo.changed_files(base_ref, head_ref)
                    for fpath in changed:
                        old_raw = repo.show_file(base_ref, fpath)
                        new_raw = repo.show_file(head_ref, fpath)
                        truncated = False
                        if old_raw is not None and len(old_raw) > 100_000:
                            old_raw = old_raw[:100_000]
                            truncated = True
                        if new_raw is not None and len(new_raw) > 100_000:
                            new_raw = new_raw[:100_000]
                            truncated = True
                        diff_files.append(
                            FileDiff(
                                path=fpath,
                                old_content=old_raw,
                                new_content=new_raw,
                                truncated=truncated,
                            )
                        )
                except Exception as exc:
                    logger.debug("Failed extracting diff for %s / %s: %s", pid, mid, exc)

            return ModuleDiffResponse(
                base_ref=base_ref,
                head_ref=head_ref,
                files=diff_files,
            )

    @router.post("/api/projects/{pid}/control/retry_from_level", response_model=CommandResponse)
    async def control_retry_from_level(pid: str, body: RetryFromLevelRequest) -> CommandResponse:
        res = commander.retry_from_level(pid, body.level, actor=_actor())
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/whisper", response_model=CommandResponse)
    async def control_whisper(pid: str, body: WhisperRequest) -> CommandResponse:
        res = commander.whisper(pid, body.text, actor=_actor())
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/time_machine", response_model=CommandResponse)
    async def control_time_machine(pid: str, body: TimeMachineRequest) -> CommandResponse:
        res = commander.time_machine(pid, actor=_actor(), level=body.level, edited_spec=body.edited_spec)
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/manual_fix_continue", response_model=CommandResponse)
    async def control_manual_fix_continue(pid: str) -> CommandResponse:
        res = commander.manual_fix_continue(pid, actor=_actor())
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/force_pass", response_model=CommandResponse)
    async def control_force_pass(pid: str, body: ForcePassRequest) -> CommandResponse:
        res = commander.force_pass(pid, body.reason, actor=_actor())
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/skip_module", response_model=CommandResponse)
    async def control_skip_module(pid: str, body: SkipModuleRequest) -> CommandResponse:
        res = commander.skip_module(pid, body.reason, actor=_actor())
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/edit_module_and_retry", response_model=CommandResponse)
    async def control_edit_module_and_retry(pid: str, body: EditModuleRequest) -> CommandResponse:
        res = commander.edit_module_and_retry(pid, body.patch, actor=_actor())
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/toggle_auto_pilot", response_model=CommandResponse)
    async def control_toggle_auto_pilot(pid: str, body: ToggleAutoPilotRequest) -> CommandResponse:
        res = commander.toggle_auto_pilot(pid, body.enabled, actor=_actor(), confirm=body.confirm)
        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.post("/api/projects/{pid}/control/{command}", response_model=CommandResponse)
    async def control_command(pid: str, command: str) -> CommandResponse:
        cmd = command.lower().strip()
        actor = _actor()
        if cmd == "start":
            res = commander.start(pid, actor=actor)
        elif cmd == "pause":
            res = commander.pause(pid, actor=actor)
        elif cmd == "resume":
            res = commander.resume(pid, actor=actor)
        elif cmd == "approve":
            res = commander.approve(pid, actor=actor)
        elif cmd == "abort":
            res = commander.abort(pid, actor=actor)
        elif cmd == "acknowledge_override":
            res = commander.acknowledge_override(pid, actor=actor)
        else:
            raise NotFoundError(f"unknown command: '{command}'")

        state_val = res.state.value if hasattr(res.state, "value") else str(res.state)
        return CommandResponse(ok=res.ok, state=state_val, message=res.message)

    @router.get("/api/projects/{pid}/state", response_model=ProjectStateResponse)
    async def get_project_state(pid: str) -> ProjectStateResponse:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")

            last_seq = (
                session.query(func.max(models_ext.Event.seq))
                .filter(models_ext.Event.project_id == pid)
                .scalar()
            ) or 0

            modules = session.scalars(
                select(models_core.Module)
                .where(models_core.Module.project_id == pid)
                .order_by(models_core.Module.order_index.asc())
            ).all()

            pause_dict: dict[str, Any] | None = None
            if project.settings_json and isinstance(project.settings_json.get("pause"), dict):
                pause_dict = dict(project.settings_json["pause"])

            return ProjectStateResponse(
                run_state=project.run_state.value,
                run_version=project.run_version,
                current_module_id=project.current_module_id,
                auto_pilot=project.auto_pilot,
                pause=pause_dict,
                last_event_seq=last_seq,
                modules=[
                    ModuleSummary(
                        id=m.id,
                        order_index=m.order_index,
                        title=m.title,
                        status=m.status.value,
                        code_attempts=m.code_attempts,
                        kind=m.kind.value,
                    )
                    for m in modules
                ],
            )

    @router.get("/api/projects/{pid}/events")
    async def get_project_events(
        pid: str,
        since_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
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

    @router.get("/api/projects/{pid}/halt-report", response_model=HaltReportResponse)
    async def get_latest_halt_report(pid: str) -> HaltReportResponse:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")
            target_repo = Path(project.target_repo_path)

        reports_dir = target_repo / ".gladron_brain" / "halt-reports"
        if not reports_dir.exists():
            raise NotFoundError(f"no halt report found for project '{pid}'")

        md_files = [f for f in reports_dir.glob("*.md") if f.is_file()]
        if not md_files:
            raise NotFoundError(f"no halt report found for project '{pid}'")

        latest = sorted(md_files, key=lambda f: f.name)[-1]
        content = latest.read_text(encoding="utf-8")
        rel_path = str(latest.relative_to(target_repo / ".gladron_brain")).replace("\\", "/")
        return HaltReportResponse(path=rel_path, content=content)

    @router.get("/api/projects/{project_id}/safety")
    async def get_project_safety(project_id: str) -> dict[str, Any]:
        """Return verification safety modes for a project."""
        valid_id = validate_project_id(project_id)
        stored: dict[str, Any] | None = None
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, valid_id)
            if project is not None and isinstance(project.settings_json, dict):
                raw_safety = project.settings_json.get("safety")
                if isinstance(raw_safety, dict):
                    stored = dict(raw_safety)

        if stored is None:
            stored = safety_fallback.get(valid_id)
        if stored is not None:
            try:
                return SafetyModesPayload.model_validate(stored).model_dump()
            except Exception as exc:
                logger.debug(
                    "Invalid safety config for project %s: %s",
                    valid_id,
                    exc.__class__.__name__,
                )
        return SafetyModesPayload().model_dump()

    @router.put("/api/projects/{project_id}/safety")
    async def put_project_safety(
        project_id: str,
        body: SafetyModesPayload,
    ) -> dict[str, Any]:
        """Persist verification safety modes for a project and return them."""
        valid_id = validate_project_id(project_id)
        payload = body.model_dump()
        safety_fallback[valid_id] = dict(payload)
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, valid_id)
            if project is not None:
                s_json = (
                    dict(project.settings_json)
                    if isinstance(project.settings_json, dict)
                    else {}
                )
                s_json["safety"] = dict(payload)
                project.settings_json = s_json
        return payload

    return router
