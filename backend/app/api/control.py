"""FastAPI router for project lifecycle, control commands, diffs, and state resync.

This module provides authenticated endpoints for listing, creating, and inspecting
projects, dispatching triage commands to the Commander, querying run state,
fetching git diffs between module checkpoints, and querying the event ledger.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.chats import cancel_chat_jobs
from app.api.health import register_active_task_counter
from app.core.auth import TokenAuth
from app.core.enums import RunState
from app.core.errors import IllegalTransition, NotFoundError, ValidationFailure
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
from app.workers.base import DispatchHandle

logger = logging.getLogger(__name__)

__all__ = [
    "CommandResponse",
    "CreateProjectRequest",
    "DeleteProjectResponse",
    "EditModuleRequest",
    "FileDiff",
    "ForcePassRequest",
    "HaltReportResponse",
    "ModuleDiffResponse",
    "ModuleSummary",
    "PatchProjectRequest",
    "ProjectItemResponse",
    "ProjectPermissionsPayload",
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


def _coerce_dispatch_handle(dispatch_data: Any) -> DispatchHandle | None:
    """Convert stored dispatch metadata into a DispatchHandle when possible."""
    if isinstance(dispatch_data, DispatchHandle):
        return dispatch_data
    if not isinstance(dispatch_data, Mapping):
        return None
    raw_started = dispatch_data.get("started_at")
    started_at = datetime.now(UTC)
    if isinstance(raw_started, datetime):
        started_at = raw_started
    elif isinstance(raw_started, str):
        try:
            started_at = datetime.fromisoformat(raw_started)
        except ValueError:
            started_at = datetime.now(UTC)
    raw_pid = dispatch_data.get("pid")
    proc_pid = raw_pid if isinstance(raw_pid, int) else None
    raw_extra = dispatch_data.get("extra")
    extra: dict[str, Any] = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}
    return DispatchHandle(
        handle_id=str(dispatch_data.get("handle_id", "")),
        adapter=str(dispatch_data.get("adapter", "")),
        started_at=started_at,
        pid=proc_pid,
        extra=extra,
    )


async def _stop_project_runtime(
    commander: Commander,
    project_id: str,
    dispatch_data: Any,
) -> None:
    """Stop any active orchestrator runner and cancel pending worker waits for project_id."""
    orchestrator = getattr(commander, "_orchestrator", None)
    runner: Any = None
    if orchestrator is not None:
        runners = getattr(orchestrator, "_runners", None)
        lock = getattr(orchestrator, "_lock", None)
        if isinstance(runners, dict):
            if lock is not None:
                with lock:
                    runner = runners.pop(project_id, None)
            else:
                runner = runners.pop(project_id, None)

    if runner is not None and hasattr(runner, "stop_loop"):
        try:
            maybe_awaitable = runner.stop_loop()
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
        except Exception as exc:
            logger.warning("Failed stopping runner for deleted project %s: %s", project_id, exc)

    services = getattr(commander, "_services", None)
    if services is None:
        return

    handle = _coerce_dispatch_handle(dispatch_data)
    if handle is not None and hasattr(services, "worker"):
        try:
            maybe_cancel = services.worker.cancel(handle)
            if inspect.isawaitable(maybe_cancel):
                await maybe_cancel
        except Exception as exc:
            logger.warning("Failed cancelling worker for deleted project %s: %s", project_id, exc)

    completion = getattr(services, "completion", None)
    if completion is not None and hasattr(completion, "cancel_wait"):
        try:
            completion.cancel_wait(project_id)
        except Exception as exc:
            logger.debug("Ignoring completion cancel error for %s: %s", project_id, exc)

    cancel_chat_jobs(project_id)


_ALLOWED_STAGE_KEYS: frozenset[str] = frozenset({"planning", "coder", "tester", "reviewer"})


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


def _is_project_prepared(project: models_core.Project) -> bool:
    """Return True once pre-flight analysis/indexing and Brain Rules seeding have completed."""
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


class DeleteProjectResponse(FrozenModel):
    deleted: bool
    project_id: str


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

    mutation_mode: Literal["off", "warn", "block"] = "off"
    red_team: Literal["off", "advisory", "block_high"] = "advisory"
    visual_gate: Literal["off", "auto", "on"] = "auto"
    strict_mode: bool = True


class PatchProjectRequest(FrozenModel):
    """Partial update payload for project permissions, policy, and stage model routing."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    auto_pilot: bool | None = None
    execution_policy: Literal["turbo", "manual"] | None = None
    model_preference: str | None = None
    reviewer_preference: str | None = None
    stage_models: dict[str, str] | None = None
    permissions: ProjectPermissionsPayload | None = None
    safety: SafetyModesPayload | None = None


def build_control_router(
    *,
    token_auth: TokenAuth,
    commander: Commander,
    session_factory: sessionmaker[Session],
    allowed_project_roots: Sequence[Path],
) -> APIRouter:
    """Build and configure the authenticated control API router."""
    _active_run_states = (
        RunState.WORKING,
        RunState.VERIFYING,
        RunState.PREPARING,
        RunState.DISPATCHED,
    )

    def _count_active_runs() -> int:
        with session_scope(session_factory) as session:
            count = session.scalar(
                select(func.count())
                .select_from(models_core.Project)
                .where(models_core.Project.run_state.in_(_active_run_states))
            )
            return int(count or 0)

    register_active_task_counter("commander", _count_active_runs)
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
            return [_project_to_item_response(p) for p in projects]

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
                settings_json={"onboarding": onboarding, "prepared": False},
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

            return _project_to_item_response(proj)

    @router.patch("/api/projects/{pid}", response_model=ProjectItemResponse)
    async def patch_project(pid: str, body: PatchProjectRequest) -> ProjectItemResponse:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")

            s_json: dict[str, Any] = (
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

            if body.safety is not None:
                safety_payload = body.safety.model_dump()
                s_json["safety"] = safety_payload
                safety_fallback[pid] = dict(safety_payload)

            project.settings_json = s_json
            session.flush()
            return _project_to_item_response(project)

    @router.delete("/api/projects/{pid}", response_model=DeleteProjectResponse)
    async def delete_project(pid: str) -> DeleteProjectResponse:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")
            dispatch_data = (
                project.settings_json.get("dispatch")
                if isinstance(project.settings_json, dict)
                else None
            )

        await _stop_project_runtime(commander, pid, dispatch_data)

        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")
            # Deleting only the DB row preserves target_repo_path and all files on disk.
            session.delete(project)

        safety_fallback.pop(pid, None)
        return DeleteProjectResponse(deleted=True, project_id=pid)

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

    def _current_state_value(pid: str) -> str:
        with session_scope(session_factory) as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"project '{pid}' not found")
            return (
                project.run_state.value
                if isinstance(project.run_state, RunState)
                else str(project.run_state)
            )

    @router.post("/api/projects/{pid}/pause", response_model=CommandResponse)
    async def pause_project(pid: str) -> CommandResponse:
        return await control_command(pid, "pause")

    @router.post("/api/projects/{pid}/emergency-stop", response_model=CommandResponse)
    async def emergency_stop_project(pid: str) -> CommandResponse:
        return await control_command(pid, "abort")

    @router.post("/api/projects/{pid}/control/{command}", response_model=CommandResponse)
    async def control_command(pid: str, command: str) -> CommandResponse:
        cmd = command.lower().strip()
        actor = _actor()
        if cmd == "start":
            res = commander.start(pid, actor=actor)
        elif cmd == "pause":
            cancelled = cancel_chat_jobs(pid)
            try:
                res = commander.pause(pid, actor=actor)
            except IllegalTransition:
                if cancelled > 0:
                    return CommandResponse(
                        ok=True,
                        state=_current_state_value(pid),
                        message=f"Paused and cancelled {cancelled} active chat job(s)",
                    )
                raise
        elif cmd == "resume":
            res = commander.resume(pid, actor=actor)
        elif cmd == "approve":
            res = commander.approve(pid, actor=actor)
        elif cmd == "abort":
            cancelled = cancel_chat_jobs(pid)
            try:
                res = commander.abort(pid, actor=actor)
            except IllegalTransition:
                if cancelled > 0:
                    return CommandResponse(
                        ok=True,
                        state=_current_state_value(pid),
                        message=f"Emergency stopped {cancelled} active chat job(s)",
                    )
                raise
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
