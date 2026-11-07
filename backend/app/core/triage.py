"""Human triage console commands, manual override controls, and run loop triage orchestrator.

This module provides the Commander class implementing triage actions defined in
master spec section 18: pausing, resuming, approving, aborting, retry-ladder manipulation,
whispering hints, time-machine rollbacks, manual-fix continuation, force-passing with
written justification and audit trails, skipping modules, spec patch editing, and rule additions.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleStatus, RunState
from app.core.errors import (
    IllegalTransition,
    NotFoundError,
    StaleStateError,
    ValidationFailure,
)
from app.core.event_schema import CommandEvent, ModuleStatusChanged, emit
from app.core.ladder import resume_code_attempts
from app.core.ports import RunServices
from app.core.redactor import get_redactor
from app.core.state_machine import is_halted, is_terminal
from app.db import models_core
from app.llm.plan import edit_module
from app.memory.actor import UserActor, require_user
from app.memory.brain_store import BrainStore
from app.workers.base import DispatchHandle

logger = logging.getLogger(__name__)

__all__ = [
    "CommandResult",
    "Commander",
    "sanitize_whisper_text",
]


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Consolidated outcome of executing a triage console command."""

    ok: bool
    state: RunState
    message: str


def sanitize_whisper_text(text: str) -> str:
    """Sanitize human whisper: strip markdown code fences, redact secrets, clamp <= 500 chars."""
    if not isinstance(text, str):
        raise ValidationFailure("whisper text must be a string")

    # Strip code fences
    clean = text.replace("```", "")
    # Redact secrets
    clean = get_redactor().redact(clean).strip()
    if not clean:
        raise ValidationFailure("whisper text cannot be empty after sanitization")
    if len(clean) > 500:
        clean = clean[:500].rstrip()
    return clean


class Commander:
    """Dispatches triage console commands, enforces user authentication, and coordinates FSM."""

    def __init__(
        self,
        services: RunServices,
        wake: Callable[[str], None],
        rules_adder: Callable[..., object] | None = None,
        brain_for: Callable[[str], BrainStore] | None = None,
    ) -> None:
        self._services = services
        self._wake = wake
        self._rules_adder = rules_adder
        self._brain_for = brain_for

    @contextmanager
    def _session(self) -> Iterator[Session]:
        """Context manager providing an active DB session from services.session_factory."""
        with self._services.session_factory() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    def _append_command_event(
        self,
        project_id: str,
        name: str,
        actor: UserActor,
        args: Mapping[str, object],
    ) -> None:
        """Append and publish a 'command' event before executing any state or data change."""
        with self._session() as session:
            record = emit(
                self._services.event_log,
                session,
                project_id,
                CommandEvent(
                    name=name,
                    actor=actor.name,
                    args=dict(args),
                ),
            )
        self._services.event_log.publish(record)

    def _write_journal_note(self, project_id: str, journal_line: str) -> None:
        """Append an entry to Journal.md in the project brain store."""
        if self._brain_for is not None:
            try:
                brain = self._brain_for(project_id)
                brain.append_text("Journal.md", journal_line)
                return
            except Exception:
                logger.exception("Failed to write Journal note via brain_for")

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            target_repo = proj.target_repo_path if proj else ""

        if target_repo:
            brain_dir = Path(target_repo) / ".gladron_brain"
            if brain_dir.exists():
                try:
                    brain = BrainStore(brain_dir)
                    brain.append_text("Journal.md", journal_line)
                except Exception:
                    logger.exception("Failed to write Journal note to BrainStore")

    def _get_current_module(
        self, session: Session, project: models_core.Project
    ) -> models_core.Module | None:
        """Find the active or most recent in-progress/halted module."""
        if project.current_module_id:
            mod = session.get(models_core.Module, project.current_module_id)
            if mod is not None:
                return mod
        return (
            session.query(models_core.Module)
            .filter(
                models_core.Module.project_id == project.id,
                models_core.Module.status.in_(
                    [
                        ModuleStatus.HALTED,
                        ModuleStatus.IN_PROGRESS,
                        ModuleStatus.READY,
                        ModuleStatus.DIRTY,
                    ]
                ),
            )
            .order_by(models_core.Module.order_index.desc())
            .first()
        )

    # -------------------------------------------------------------------------
    # Command Methods
    # -------------------------------------------------------------------------

    def start(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Start run loop from IDLE -> PREPARING."""
        act = require_user(actor or user)
        self._append_command_event(project_id, "start", act, {})

        current_state, version = self._services.fsm.get_state(project_id)
        if current_state != RunState.IDLE:
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot start from {current_state.value}; must be IDLE",
            )

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason="start",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(ok=True, state=RunState.PREPARING, message="started")

    def pause(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Pause run loop from WORKING/VERIFYING/PREPARING/DISPATCHED -> PAUSED."""
        act = require_user(actor or user)
        self._append_command_event(project_id, "pause", act, {})

        current_state, version = self._services.fsm.get_state(project_id)
        allowed_sources = {
            RunState.WORKING,
            RunState.VERIFYING,
            RunState.PREPARING,
            RunState.DISPATCHED,
        }
        if current_state not in allowed_sources:
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot pause from {current_state.value}",
            )

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            settings = dict(proj.settings_json or {})
            settings["pause"] = {"reason": "user"}
            proj.settings_json = settings
            session.commit()

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PAUSED,
                expected_version=version,
                reason="pause",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(ok=True, state=RunState.PAUSED, message="paused")

    def resume(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Resume run loop from PAUSED -> recorded previous state, or BLOCKED_INFRA."""
        act = require_user(actor or user)
        self._append_command_event(project_id, "resume", act, {})

        current_state, version = self._services.fsm.get_state(project_id)

        target_state: RunState
        if current_state == RunState.PAUSED:
            with self._session() as session:
                proj = session.get(models_core.Project, project_id)
                if proj is None:
                    raise NotFoundError(f"project {project_id} not found")
                target_state = proj.resume_state or RunState.PREPARING
                settings = dict(proj.settings_json or {})
                settings.pop("pause", None)
                proj.settings_json = settings
                session.commit()
        elif current_state == RunState.BLOCKED_INFRA:
            with self._session() as session:
                proj = session.get(models_core.Project, project_id)
                if proj is None:
                    raise NotFoundError(f"project {project_id} not found")
                has_attempt = False
                if proj.current_module_id:
                    attempt = (
                        session.query(models_core.Attempt)
                        .filter(
                            models_core.Attempt.module_id == proj.current_module_id
                        )
                        .first()
                    )
                    has_attempt = attempt is not None
                target_state = (
                    RunState.DISPATCHED if has_attempt else RunState.PREPARING
                )
        else:
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot resume from {current_state.value}",
            )

        try:
            self._services.fsm.transition(
                project_id,
                target_state,
                expected_version=version,
                reason="resumed",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(ok=True, state=target_state, message="resumed")

    def approve(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Approve verification gate from AWAITING_APPROVAL -> PREPARING (idempotent)."""
        act = require_user(actor or user)
        self._append_command_event(project_id, "approve", act, {})

        current_state, version = self._services.fsm.get_state(project_id)
        if current_state != RunState.AWAITING_APPROVAL:
            # Check if advanced past AWAITING_APPROVAL
            advanced_states = {
                RunState.PREPARING,
                RunState.DISPATCHED,
                RunState.WORKING,
                RunState.VERIFYING,
                RunState.COMPLETED,
            }
            if current_state in advanced_states:
                return CommandResult(
                    ok=True, state=current_state, message="already approved"
                )
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot approve from {current_state.value}",
            )

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason="user approved",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(ok=True, state=RunState.PREPARING, message="approved")

    def abort(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Emergency stop: cancel worker and wait, transitioning any non-terminal -> ABORTED."""
        act = require_user(actor or user)
        self._append_command_event(project_id, "abort", act, {})

        current_state, version = self._services.fsm.get_state(project_id)
        if is_terminal(current_state):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot abort from terminal state {current_state.value}",
            )

        # 1. Cancel worker dispatch if registered
        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            dispatch_data = (
                proj.settings_json.get("dispatch")
                if proj and proj.settings_json
                else None
            )

        if dispatch_data:
            handle: DispatchHandle | None = None
            if isinstance(dispatch_data, DispatchHandle):
                handle = dispatch_data
            elif isinstance(dispatch_data, Mapping):
                st_at = dispatch_data.get("started_at")
                if isinstance(st_at, str):
                    try:
                        st_dt = datetime.fromisoformat(st_at)
                    except Exception:
                        st_dt = datetime.now(UTC)
                elif isinstance(st_at, datetime):
                    st_dt = st_at
                else:
                    st_dt = datetime.now(UTC)
                handle = DispatchHandle(
                    handle_id=str(dispatch_data.get("handle_id", "")),
                    adapter=str(dispatch_data.get("adapter", "")),
                    started_at=st_dt,
                    pid=dispatch_data.get("pid"),
                    extra=dict(dispatch_data.get("extra", {}) or {}),
                )

            if handle is not None:
                coro = self._services.worker.cancel(handle)
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None

                if loop is not None and loop.is_running():
                    loop.create_task(coro)
                else:
                    try:
                        asyncio.run(coro)
                    except Exception:
                        logger.exception("Synchronous worker cancellation failed")

        # 2. Cancel completion signal wait
        try:
            self._services.completion.cancel_wait(project_id)
        except Exception:
            logger.exception("Cancellation of completion wait failed")

        # 3. Transition to ABORTED
        try:
            self._services.fsm.transition(
                project_id,
                RunState.ABORTED,
                expected_version=version,
                reason="aborted",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(ok=True, state=RunState.ABORTED, message="aborted")

    def retry_from_level(
        self,
        project_id: str,
        level: int,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Reset retry counters and restart from a specific ladder level (2..5) from HALTED_*."""
        act = require_user(actor or user)
        self._append_command_event(
            project_id, "retry_from_level", act, {"level": level}
        )

        current_state, version = self._services.fsm.get_state(project_id)
        if not is_halted(current_state):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot retry from {current_state.value}; must be in a HALTED state",
            )

        if not (2 <= level <= 5):
            raise ValidationFailure(
                f"retry level must be between 2 and 5, got {level}"
            )

        settings_obj = self._services.settings_for(project_id)
        resume_budget = getattr(settings_obj, "human_resume_attempts", 3)
        code_attempts_baseline = resume_code_attempts(resume_budget)

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")

            mod = self._get_current_module(session, proj)
            if mod is not None:
                mod.code_attempts = code_attempts_baseline
                mod.human_resume_budget = resume_budget
                mod.status = ModuleStatus.IN_PROGRESS

            s_dict = dict(proj.settings_json or {})
            s_dict["forced_level"] = level
            s_dict["first_after_resume"] = True
            proj.settings_json = s_dict
            session.commit()

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason=f"retry from level {level}",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(
            ok=True,
            state=RunState.PREPARING,
            message=f"retrying from level {level}",
        )

    def whisper(
        self,
        project_id: str,
        text: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Inject human hint (sanitized <= 500 chars, no fences) and retry from level 3."""
        act = require_user(actor or user)
        sanitized = sanitize_whisper_text(text)
        self._append_command_event(
            project_id, "whisper", act, {"text": sanitized}
        )

        current_state, version = self._services.fsm.get_state(project_id)
        if (
            not is_halted(current_state)
            and current_state != RunState.AWAITING_DECISION
        ):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot whisper from {current_state.value}",
            )

        settings_obj = self._services.settings_for(project_id)
        resume_budget = getattr(settings_obj, "human_resume_attempts", 3)
        code_attempts_baseline = resume_code_attempts(resume_budget)

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")

            mod = self._get_current_module(session, proj)
            if mod is not None:
                mod.code_attempts = code_attempts_baseline
                mod.human_resume_budget = resume_budget
                mod.status = ModuleStatus.IN_PROGRESS

            s_dict = dict(proj.settings_json or {})
            s_dict["whisper"] = sanitized
            s_dict["forced_level"] = 3
            s_dict["first_after_resume"] = True
            proj.settings_json = s_dict
            session.commit()

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason="whisper hint retry",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(
            ok=True,
            state=RunState.PREPARING,
            message="whisper saved; retrying from level 3",
        )

    def time_machine(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        level: int | None = None,
        edited_spec: Mapping[str, object] | None = None,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Roll back git branch to pre-module checkpoint and restart from level 4 (or chosen level)."""
        act = require_user(actor or user)
        eff_level = level if level is not None else 4
        self._append_command_event(
            project_id,
            "time_machine",
            act,
            {"level": eff_level, "has_edited_spec": edited_spec is not None},
        )

        current_state, version = self._services.fsm.get_state(project_id)
        if not is_halted(current_state):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot run time_machine from {current_state.value}; must be in a HALTED state",
            )

        if not (2 <= eff_level <= 5):
            raise ValidationFailure(
                f"level must be between 2 and 5, got {eff_level}"
            )

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            mod = self._get_current_module(session, proj)
            if mod is None:
                return CommandResult(
                    ok=False,
                    state=current_state,
                    message="no module found for time machine rollback",
                )
            mod_id = mod.id

        # 1. Reset git branch to checkpoint
        self._services.git.reset_to_checkpoint(project_id, mod_id)

        # 2. Apply optional spec edit through plan patch validator
        if edited_spec is not None:
            edit_module(
                cast(sessionmaker[Session], self._services.session_factory),
                mod_id,
                edited_spec,
                actor=act,
            )

        # 3. Update resume counters and forced level
        settings_obj = self._services.settings_for(project_id)
        resume_budget = getattr(settings_obj, "human_resume_attempts", 3)
        code_attempts_baseline = resume_code_attempts(resume_budget)

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            mod = session.get(models_core.Module, mod_id)
            if proj is None or mod is None:
                raise NotFoundError("project or module missing during resume")
            mod.code_attempts = code_attempts_baseline
            mod.human_resume_budget = resume_budget
            mod.status = ModuleStatus.IN_PROGRESS

            s_dict = dict(proj.settings_json or {})
            s_dict["forced_level"] = eff_level
            s_dict["first_after_resume"] = True
            proj.settings_json = s_dict
            session.commit()

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason=f"time machine rollback to level {eff_level}",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(
            ok=True,
            state=RunState.PREPARING,
            message=f"time machine reset; retrying from level {eff_level}",
        )

    def manual_fix_continue(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Register human manual commit on module branch and resume for verification."""
        act = require_user(actor or user)
        self._append_command_event(project_id, "manual_fix_continue", act, {})

        current_state, version = self._services.fsm.get_state(project_id)
        if not is_halted(current_state):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot continue manual fix from {current_state.value}; must be in a HALTED state",
            )

        settings_obj = self._services.settings_for(project_id)
        resume_budget = getattr(settings_obj, "human_resume_attempts", 3)
        code_attempts_baseline = resume_code_attempts(resume_budget)

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")

            mod = self._get_current_module(session, proj)
            if mod is not None:
                mod.code_attempts = code_attempts_baseline
                mod.human_resume_budget = resume_budget
                mod.status = ModuleStatus.IN_PROGRESS

            s_dict = dict(proj.settings_json or {})
            s_dict["manual_commit"] = True
            s_dict["first_after_resume"] = True
            proj.settings_json = s_dict
            session.commit()

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason="manual fix continue",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(
            ok=True,
            state=RunState.PREPARING,
            message="manual fix registered; preparing verification",
        )

    def force_pass(
        self,
        project_id: str,
        reason: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Force pass module with written reason (>= 20 chars), merging branch and auditing."""
        act = require_user(actor or user)
        self._append_command_event(
            project_id, "force_pass", act, {"reason": reason}
        )

        current_state, version = self._services.fsm.get_state(project_id)
        if not is_halted(current_state):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot force_pass from {current_state.value}; must be in a HALTED state",
            )

        if len(reason.strip()) < 20:
            raise ValidationFailure(
                f"force_pass reason must be at least 20 characters, got {len(reason.strip())}"
            )

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            mod = self._get_current_module(session, proj)
            if mod is None:
                return CommandResult(
                    ok=False,
                    state=current_state,
                    message="no halted module found to force pass",
                )
            mod_id = mod.id
            mod_order = mod.order_index
            mod_title = mod.title
            branch_name = mod.branch_name or f"gladron/mod-{mod_order}"

        # 1. Verify module branch head exists
        try:
            head_sha = self._services.git.head_of(project_id, branch_name)
        except Exception:
            head_sha = ""

        if not head_sha:
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"branch head for '{branch_name}' does not exist; cannot force pass without a commit",
            )

        # 2. Merge module branch
        try:
            merge_sha = self._services.git.merge(
                project_id,
                mod_id,
                strategy="squash",
                message=f"Module {mod_order} manual force pass: {reason}",
            )
        except Exception as exc:
            return CommandResult(
                ok=False, state=current_state, message=f"merge failed: {exc}"
            )

        # 3. Mark module PASSED, manual_override=True, update auto-pilot, and log force_pass event
        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            mod = session.get(models_core.Module, mod_id)
            if proj is None or mod is None:
                raise NotFoundError(
                    "project or module missing during force pass persistence"
                )

            mod.status = ModuleStatus.PASSED
            mod.manual_override = True
            mod.passed_ref = merge_sha

            proj.auto_pilot = False
            s_dict = dict(proj.settings_json or {})
            s_dict["override_unacknowledged"] = True
            proj.settings_json = s_dict

            emit(
                self._services.event_log,
                session,
                project_id,
                ModuleStatusChanged(
                    module_id=mod_id,
                    order_index=mod_order,
                    status=ModuleStatus.PASSED.value,
                    code_attempts=mod.code_attempts,
                ),
            )
            rec = self._services.event_log.append(
                session,
                project_id=project_id,
                type="force_pass",
                payload={
                    "reason": reason,
                    "actor": act.name,
                    "module_id": mod_id,
                    "module_order": mod_order,
                    "merge_sha": merge_sha,
                },
            )

            # Check remaining modules
            remaining = (
                session.query(models_core.Module)
                .filter(
                    models_core.Module.project_id == project_id,
                    models_core.Module.id != mod_id,
                    models_core.Module.status.in_(
                        [
                            ModuleStatus.PENDING,
                            ModuleStatus.READY,
                            ModuleStatus.IN_PROGRESS,
                            ModuleStatus.HALTED,
                            ModuleStatus.DIRTY,
                        ]
                    ),
                )
                .count()
            )

        self._services.event_log.publish(rec)

        # 4. Write note to Journal.md
        today = self._services.clock().astimezone(UTC).date().isoformat()
        journal_line = f"- {today} module {mod_order} ({mod_title}) force-passed by {act.name}: {reason}\n"
        self._write_journal_note(project_id, journal_line)

        # 5. FSM transitions: HALTED_* -> PREPARING, and optionally PREPARING -> COMPLETED
        try:
            t1 = self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason="force pass",
            )
            final_state = RunState.PREPARING
            if remaining == 0:
                self._services.fsm.transition(
                    project_id,
                    RunState.COMPLETED,
                    expected_version=t1.version,
                    reason="all modules completed",
                )
                final_state = RunState.COMPLETED
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(
            ok=True, state=final_state, message="module force-passed"
        )

    def acknowledge_override(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Acknowledge manual force pass override, clearing the override blocker."""
        act = require_user(actor or user)
        self._append_command_event(project_id, "acknowledge_override", act, {})

        current_state, _version = self._services.fsm.get_state(project_id)
        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            s_dict = dict(proj.settings_json or {})
            s_dict.pop("override_unacknowledged", None)
            proj.settings_json = s_dict
            session.commit()

        self._wake(project_id)
        return CommandResult(
            ok=True, state=current_state, message="override acknowledged"
        )

    def skip_module(
        self,
        project_id: str,
        reason: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Skip the halted module, reporting any blocking dependents, and transition to PREPARING."""
        act = require_user(actor or user)
        self._append_command_event(
            project_id, "skip_module", act, {"reason": reason}
        )

        current_state, version = self._services.fsm.get_state(project_id)
        if not is_halted(current_state):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot skip_module from {current_state.value}; must be in a HALTED state",
            )

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")

            mod = self._get_current_module(session, proj)
            if mod is None:
                return CommandResult(
                    ok=False,
                    state=current_state,
                    message="no halted module found to skip",
                )

            mod.status = ModuleStatus.SKIPPED
            mod_order = mod.order_index

            dep_links = (
                session.query(models_core.ModuleDependency)
                .filter(
                    models_core.ModuleDependency.depends_on_module_id == mod.id
                )
                .all()
            )
            dep_ids = [d.module_id for d in dep_links]
            blocking_titles: list[str] = []
            if dep_ids:
                blocking_mods = (
                    session.query(models_core.Module)
                    .filter(models_core.Module.id.in_(dep_ids))
                    .all()
                )
                blocking_titles = [m.title for m in blocking_mods]

            session.commit()

        dep_info = (
            f"; {len(blocking_titles)} dependent module(s) blocked: {blocking_titles}"
            if blocking_titles
            else ""
        )
        msg = f"module {mod_order} skipped{dep_info}"

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason=f"skip module: {reason}",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(ok=True, state=RunState.PREPARING, message=msg)

    def edit_module_and_retry(
        self,
        project_id: str,
        patch: Mapping[str, object],
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Apply validated field patch to halted module, reset code_attempts=0 for fresh cycle."""
        act = require_user(actor or user)
        self._append_command_event(
            project_id,
            "edit_module_and_retry",
            act,
            {"patch": dict(patch), "code_attempts": 0, "forced_level": 2},
        )

        current_state, version = self._services.fsm.get_state(project_id)
        if not is_halted(current_state):
            return CommandResult(
                ok=False,
                state=current_state,
                message=f"cannot edit_module_and_retry from {current_state.value}; must be in a HALTED state",
            )

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            mod = self._get_current_module(session, proj)
            if mod is None:
                return CommandResult(
                    ok=False,
                    state=current_state,
                    message="no halted module found to edit",
                )
            mod_id = mod.id

        # Validated edit through PlanModule validator
        edit_module(
            cast(sessionmaker[Session], self._services.session_factory),
            mod_id,
            patch,
            actor=act,
        )

        # Fresh cycle: code_attempts = 0
        settings_obj = self._services.settings_for(project_id)
        resume_budget = getattr(settings_obj, "human_resume_attempts", 3)

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            mod = session.get(models_core.Module, mod_id)
            if proj is None or mod is None:
                raise NotFoundError("project or module missing during edit")

            mod.code_attempts = 0
            mod.human_resume_budget = resume_budget
            mod.status = ModuleStatus.IN_PROGRESS

            s_dict = dict(proj.settings_json or {})
            s_dict["forced_level"] = 2
            s_dict["first_after_resume"] = True
            proj.settings_json = s_dict
            session.commit()

        try:
            self._services.fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=version,
                reason="edit module fresh cycle retry",
            )
        except (IllegalTransition, StaleStateError) as exc:
            return CommandResult(ok=False, state=current_state, message=str(exc))

        self._wake(project_id)
        return CommandResult(
            ok=True,
            state=RunState.PREPARING,
            message="module edited; restarting fresh cycle at level 2",
        )

    def toggle_auto_pilot(
        self,
        project_id: str,
        enabled: bool,
        actor: UserActor | None = None,
        *,
        confirm: bool = False,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Toggle auto-pilot autonomy mode; enabling requires confirm=True."""
        act = require_user(actor or user)
        self._append_command_event(
            project_id,
            "toggle_auto_pilot",
            act,
            {"enabled": enabled, "confirm": confirm},
        )

        if enabled and not confirm:
            raise ValidationFailure(
                "enabling auto-pilot requires explicit confirmation (confirm=True)"
            )

        current_state, _version = self._services.fsm.get_state(project_id)

        with self._session() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")

            if enabled and proj.settings_json.get("override_unacknowledged"):
                msg = (
                    "cannot enable auto-pilot: unacknowledged manual override present; "
                    "acknowledge override first"
                )
                raise ValidationFailure(msg)

            proj.auto_pilot = enabled
            session.commit()

        self._wake(project_id)
        status_text = "enabled" if enabled else "disabled"
        return CommandResult(
            ok=True, state=current_state, message=f"auto-pilot {status_text}"
        )

    def add_rule(
        self,
        project_id: str,
        text: str,
        reason: str = "",
        scope: str = "all",
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Add a memory rule via the rules_adder callable."""
        act = require_user(actor or user)
        self._append_command_event(
            project_id,
            "add_rule",
            act,
            {"text": text, "reason": reason, "scope": scope},
        )

        if self._rules_adder is None:
            raise ValidationFailure("no rules adder configured")

        try:
            self._rules_adder(project_id, text, reason, scope, act)
        except TypeError:
            try:
                self._rules_adder(
                    project_id=project_id,
                    text=text,
                    reason=reason,
                    scope=scope,
                    actor=act,
                )
            except TypeError:
                self._rules_adder(
                    text,
                    reason=reason,
                    scope=scope,
                    source="user",
                    actor=act,
                )

        current_state, _version = self._services.fsm.get_state(project_id)
        self._wake(project_id)
        return CommandResult(ok=True, state=current_state, message="rule added")
