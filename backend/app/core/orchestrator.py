"""Run loop orchestrator, project runner tasks, and triage coordination.

This module provides the ProjectRunner class executing the asynchronous state machine
loop for a project, dispatching to state-specific handlers, coordinating worker execution,
verification gates, triage decisions, retry ladders, quota pauses, and background task lifecycles,
as well as the Orchestrator managing multiple project runners.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Final, Literal, Protocol

from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleStatus, RunState
from app.core.errors import ExecError, NotFoundError, PolicyViolation
from app.core.event_schema import DecisionRequired, NotificationEvent, RunnerError, emit
from app.core.module_dossier import build_module_dossier
from app.core.ports import BranchInfo, RunServices
from app.core.steps_fail import plan_after_failure
from app.core.steps_prepare import prepare_module, select_next_module
from app.core.steps_verify import handle_pass, run_verification
from app.core.steps_work import WorkOutcome, run_work
from app.core.task_batcher import BatchableModule, CacheTTLScheduler, TaskBatch, TaskBatcher
from app.core.triage import Commander, CommandResult
from app.core.types import FrozenModel
from app.core.winapi import prevent_system_sleep
from app.db import models_core
from app.db.models_ext import Event
from app.git.repo import GitError
from app.git.worktree_hydrator import WorktreeEnv, WorktreeHydrator
from app.memory.actor import UserActor
from app.notify.base import Notification, build_notification
from app.pipeline.report import VerificationOutcome
from app.workers.base import DispatchHandle, TaskPackage, extract_cli_worker_from_settings

logger = logging.getLogger(__name__)

__all__ = [
    "HaltReporter",
    "Orchestrator",
    "ProjectRunner",
    "detect_contract_defect_rfc",
    "keep_system_awake",
    "park_module_and_continue",
    "select_cross_family_quota_fallback",
    "select_ready_wave",
]


@contextlib.contextmanager
def keep_system_awake() -> Iterator[bool]:
    """Context manager wrapping `winapi.prevent_system_sleep()` for long builds/scans."""
    with prevent_system_sleep() as active:
        yield active

WAITING_STATES: Final[frozenset[RunState]] = frozenset({
    RunState.IDLE,
    RunState.INCEPTION,
    RunState.AWAITING_DECISION,
    RunState.AWAITING_APPROVAL,
    RunState.HALTED_MAX_ATTEMPTS,
    RunState.HALTED_STALLED,
    RunState.HALTED_POLICY,
    RunState.BLOCKED_INFRA,
    RunState.COMPLETED,
    RunState.ABORTED,
})


class HaltReporter(Protocol):
    """Protocol for generating and persisting diagnostic halt reports."""

    async def write(
        self,
        project_id: str,
        module_id: str,
        reason: Literal["max_attempts", "stalled", "policy", "infra"],
    ) -> str:
        """Collect failure data and write a diagnostic halt report, returning its path."""
        ...


class ProjectRunner:
    """Manages the background execution loop and state handlers for a single project."""

    HANDLERS: ClassVar[dict[RunState, Callable[[ProjectRunner], Awaitable[None]]]] = {
        RunState.IDLE: lambda runner: runner._handle_wait(),
        RunState.INCEPTION: lambda runner: runner._handle_wait(),
        RunState.AWAITING_DECISION: lambda runner: runner._handle_wait(),
        RunState.PREPARING: lambda runner: runner._handle_preparing(),
        RunState.DISPATCHED: lambda runner: runner._handle_dispatched(),
        RunState.WORKING: lambda runner: runner._handle_working(),
        RunState.VERIFYING: lambda runner: runner._handle_verifying(),
        RunState.DIAGNOSING: lambda runner: runner._handle_diagnosing(),
        RunState.AWAITING_APPROVAL: lambda runner: runner._handle_wait(),
        RunState.PAUSED: lambda runner: runner._handle_paused(),
        RunState.BLOCKED_INFRA: lambda runner: runner._handle_wait(),
        RunState.HALTED_MAX_ATTEMPTS: lambda runner: runner._handle_wait(),
        RunState.HALTED_STALLED: lambda runner: runner._handle_wait(),
        RunState.HALTED_POLICY: lambda runner: runner._handle_wait(),
        RunState.COMPLETED: lambda runner: runner._handle_wait(),
        RunState.ABORTED: lambda runner: runner._handle_wait(),
    }

    def __init__(
        self,
        services: RunServices,
        project_id: str,
        *,
        halt_reporter: HaltReporter,
        push_hook: bool = True,
    ) -> None:
        self.services = services
        self.project_id = project_id
        self.halt_reporter = halt_reporter
        self.push_hook = push_hook

        self.wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.session_auto_pilot_runs: int = 0

        # Run loop cached context
        self._current_module_id: str | None = None
        self._current_branch: BranchInfo | None = None
        self._current_task: TaskPackage | None = None
        self._current_attempt_id: str | None = None
        self._current_attempt_number: int = 1
        self._last_commit_sha: str | None = None
        self._last_outcome: VerificationOutcome | None = None
        self._empty_commit: bool = False
        self._override_unacknowledged: bool = False
        self._active_handle: DispatchHandle | None = None
        self._active_adapter: str | None = None

    def start_loop(self) -> None:
        """Start the background run loop task. Multiple calls are no-ops."""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    async def stop_loop(self) -> None:
        """Cancel the background run loop and wait for its clean shutdown."""
        if self._task is not None:
            task = self._task
            task_loop = task.get_loop()
            current_loop = asyncio.get_running_loop()
            if task_loop is current_loop:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            elif not task.done():
                if task_loop.is_running():
                    task_loop.call_soon_threadsafe(task.cancel)
                else:
                    with contextlib.suppress(RuntimeError):
                        task.cancel()
            self._task = None

    def wake(self) -> None:
        """Wake the project loop from an awaiting state."""
        try:
            cur_state, _ = self.services.fsm.get_state(self.project_id)
            if cur_state == RunState.PREPARING:
                with self.services.session_factory() as session:
                    rec = (
                        session.query(Event)
                        .filter(Event.project_id == self.project_id)
                        .order_by(Event.seq.desc())
                        .first()
                    )
                    if rec and rec.type == "command":
                        payload = rec.payload_json
                        if isinstance(payload, dict) and payload.get("name") in ("start", "approve"):
                            self.session_auto_pilot_runs = 0
        except Exception as exc:
            logger.debug("Non-critical error reading event in wake for %s: %s", self.project_id, exc)
        self.wake_event.set()

    async def _loop(self) -> None:
        """Core state machine background execution loop."""
        while True:
            try:
                state, _ = self.services.fsm.get_state(self.project_id)

                handler = self.HANDLERS.get(state)
                if handler is None:
                    logger.error("No handler for state %s on project %s", state, self.project_id)
                    self.wake_event.clear()
                    await self.wake_event.wait()
                    continue

                await handler(self)

            except asyncio.CancelledError:
                await self._cancel_active_worker()
                raise

            except Exception as exc:
                logger.exception(
                    "Unexpected error in runner loop for project %s: %s",
                    self.project_id,
                    exc,
                )
                self._emit_event(
                    RunnerError(
                        detail=f"{exc.__class__.__name__}: {exc}",
                    )
                )
                self._record_internal_error_pause(exc.__class__.__name__)
                try:
                    cur_st, cur_ver = self.services.fsm.get_state(self.project_id)
                    if cur_st != RunState.PAUSED:
                        self.services.fsm.transition(
                            self.project_id,
                            RunState.PAUSED,
                            expected_version=cur_ver,
                            reason=f"internal error: {exc.__class__.__name__}",
                        )
                except Exception as fsm_exc:
                    logger.error(
                        "Failed to transition project %s to PAUSED: %s",
                        self.project_id,
                        fsm_exc,
                    )

    def _record_internal_error_pause(self, detail: str) -> None:
        """Record internal error pause reason in project settings_json."""
        try:
            with self.services.session_factory() as session:
                proj = (
                    session.query(models_core.Project)
                    .filter(models_core.Project.id == self.project_id)
                    .first()
                )
                if proj:
                    sj = dict(proj.settings_json or {})
                    sj["pause"] = {
                        "reason": "internal error",
                        "detail": detail,
                    }
                    proj.settings_json = sj
                    session.commit()
        except Exception as exc:
            logger.warning(
                "Failed to record pause settings for %s: %s", self.project_id, exc
            )

    def _emit_event(self, model: FrozenModel) -> None:
        """Append and publish a typed event."""
        try:
            with self.services.session_factory() as session:
                record = emit(
                    self.services.event_log,
                    session,
                    project_id=self.project_id,
                    model=model,
                )
                session.commit()
                if hasattr(self.services.event_log, "publish"):
                    self.services.event_log.publish(record)
        except Exception as exc:
            logger.warning(
                "Failed to emit event %s for %s: %s",
                type(model).__name__,
                self.project_id,
                exc,
            )

    async def _cancel_active_worker(self) -> None:
        """Cancel currently active worker execution and completion waiter."""
        if self._active_handle is not None:
            try:
                await self.services.worker.cancel(self._active_handle)
            except Exception as exc:
                logger.warning(
                    "Failed to cancel worker for project %s: %s", self.project_id, exc
                )
            self._active_handle = None
        with contextlib.suppress(Exception):
            self.services.completion.cancel_wait(self.project_id)

    async def _handle_wait(self) -> None:
        """Wait for wake signal."""
        self.wake_event.clear()
        await self.wake_event.wait()

    async def _handle_paused(self) -> None:
        """Handle PAUSED state, honoring optional quota resume_at timer."""
        resume_at: datetime | None = None
        prev_state_str: str | None = None

        with self.services.session_factory() as session:
            proj = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == self.project_id)
                .first()
            )
            if proj and proj.settings_json and "pause" in proj.settings_json:
                p_data = proj.settings_json["pause"]
                if isinstance(p_data, dict):
                    raw_resume = p_data.get("resume_at")
                    if raw_resume:
                        try:
                            resume_at = datetime.fromisoformat(str(raw_resume))
                        except (ValueError, TypeError):
                            resume_at = None
                    prev_state_str = p_data.get("previous_state")

        if resume_at is not None:
            delay = max(0.0, (resume_at - self.services.clock()).total_seconds())
            self.wake_event.clear()

            async def _do_sleep(d: float) -> None:
                await self.services.sleep(d)

            async def _do_wake_wait() -> None:
                await self.wake_event.wait()

            sleep_task: asyncio.Task[None] = asyncio.create_task(_do_sleep(delay))
            wake_task: asyncio.Task[None] = asyncio.create_task(_do_wake_wait())
            try:
                done, pending = await asyncio.wait(
                    [sleep_task, wake_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t
            except asyncio.CancelledError:
                sleep_task.cancel()
                wake_task.cancel()
                raise

            if sleep_task in done:
                # Clear persisted pause metadata before auto-resuming
                with self.services.session_factory() as session:
                    p_row = (
                        session.query(models_core.Project)
                        .filter(models_core.Project.id == self.project_id)
                        .first()
                    )
                    if p_row is not None and isinstance(p_row.settings_json, dict):
                        sj = dict(p_row.settings_json)
                        sj.pop("pause", None)
                        p_row.settings_json = sj
                        session.commit()
                # Quota pause expired -> auto resume
                target_state = RunState(prev_state_str) if prev_state_str else RunState.WORKING
                self._emit_event(
                    NotificationEvent(
                        kind="auto_resume",
                        title="Auto Resume",
                        body=f"Project auto-resumed to {target_state.value}",
                    )
                )
                cur_st, cur_ver = self.services.fsm.get_state(self.project_id)
                if cur_st == RunState.PAUSED:
                    self.services.fsm.transition(
                        self.project_id,
                        target_state,
                        expected_version=cur_ver,
                        reason="quota pause elapsed; auto-resumed",
                    )
            return

        self.wake_event.clear()
        await self.wake_event.wait()

    async def _handle_preparing(self) -> None:
        """Execute module selection, setup, and preparation or fast-path manual fix."""
        # 1. Check for manual_fix_continue flag in settings_json["manual_commit"]
        with self.services.session_factory() as session:
            proj = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == self.project_id)
                .first()
            )
            sj = dict(proj.settings_json or {}) if proj else {}
            manual_commit = sj.get("manual_commit")

        if manual_commit:
            # Clear manual_commit flag
            with self.services.session_factory() as session:
                proj = (
                    session.query(models_core.Project)
                    .filter(models_core.Project.id == self.project_id)
                    .first()
                )
                if proj and proj.settings_json:
                    new_sj = dict(proj.settings_json)
                    new_sj.pop("manual_commit", None)
                    proj.settings_json = new_sj
                    session.commit()

            mod_id = select_next_module(self.services.session_factory, self.project_id)
            if mod_id is None:
                with self.services.session_factory() as session:
                    m = (
                        session.query(models_core.Module)
                        .filter(models_core.Module.project_id == self.project_id)
                        .order_by(models_core.Module.order_index.asc())
                        .first()
                    )
                    mod_id = m.id if m else "mod_default"

            branch = self.services.git.prepare_branch(self.project_id, mod_id)
            if isinstance(manual_commit, str) and len(manual_commit) == 40:
                head_sha = manual_commit
            else:
                head_sha = self.services.git.head_of(self.project_id, branch.branch)

            with self.services.session_factory() as session:
                max_num = (
                    session.query(func.max(models_core.Attempt.number))
                    .filter(models_core.Attempt.module_id == mod_id)
                    .scalar()
                )
                att_num = 1 if max_num is None else max_num + 1
                new_att = models_core.Attempt(
                    module_id=mod_id,
                    number=att_num,
                    ladder_level=1,
                    prompt_text="manual fix commit",
                    context_sha256="",
                    commit_sha=head_sha,
                    worker_adapter="manual",
                    started_at=self.services.clock(),
                )
                session.add(new_att)
                session.commit()
                att_id = new_att.id

            self._current_module_id = mod_id
            self._current_branch = branch
            self._current_attempt_id = att_id
            self._current_attempt_number = att_num
            self._last_commit_sha = head_sha

            # Fast path sequential transitions with events
            _, v1 = self.services.fsm.get_state(self.project_id)
            r1 = self.services.fsm.transition(
                self.project_id,
                RunState.DISPATCHED,
                expected_version=v1,
                reason="manual_fix_continue: fast path",
            )
            r2 = self.services.fsm.transition(
                self.project_id,
                RunState.WORKING,
                expected_version=r1.version,
                reason="manual_fix_continue: fast path",
            )
            self.services.fsm.transition(
                self.project_id,
                RunState.VERIFYING,
                expected_version=r2.version,
                reason="manual_fix_continue: fast path",
            )
            return

        # 2. Standard prepare_module execution
        outcome = await prepare_module(self.services, self.project_id)

        st, ver = self.services.fsm.get_state(self.project_id)
        if st != RunState.PREPARING:
            return

        if outcome.kind == "ready":
            self._current_module_id = outcome.module_id
            self._current_branch = outcome.branch
            self._current_task = outcome.task
            self._current_attempt_id = outcome.attempt_id
            self._current_attempt_number = (
                outcome.task.attempt if outcome.task else 1
            )

            with self.services.session_factory() as session:
                proj = (
                    session.query(models_core.Project)
                    .filter(models_core.Project.id == self.project_id)
                    .first()
                )
                if proj:
                    sj = dict(proj.settings_json or {})
                    sj["dispatch"] = {
                        "task_id": (
                            outcome.task.task_id if outcome.task else ""
                        ),
                        "module_id": outcome.module_id,
                        "attempt_id": outcome.attempt_id,
                    }
                    proj.settings_json = sj
                    session.commit()

            self.services.fsm.transition(
                self.project_id,
                RunState.DISPATCHED,
                expected_version=ver,
                reason=outcome.reason or "module prepared",
            )
            return

        if outcome.kind == "no_more_modules":
            with self.services.session_factory() as session:
                mods = (
                    session.query(models_core.Module)
                    .filter(models_core.Module.project_id == self.project_id)
                    .order_by(models_core.Module.order_index.asc())
                    .all()
                )

            if not mods:
                self.services.fsm.transition(
                    self.project_id,
                    RunState.PAUSED,
                    expected_version=ver,
                    reason="no modules exist in project",
                )
                return

            if any(m.status == ModuleStatus.HALTED for m in mods):
                self.services.fsm.transition(
                    self.project_id,
                    RunState.HALTED_MAX_ATTEMPTS,
                    expected_version=ver,
                    reason="project has halted modules",
                )
                return

            if any(m.status == ModuleStatus.DIRTY for m in mods):
                self._emit_event(
                    DecisionRequired(
                        kind="dependency",
                        ref_id=None,
                        summary="project contains DIRTY dependencies",
                    )
                )
                self.services.fsm.transition(
                    self.project_id,
                    RunState.AWAITING_DECISION,
                    expected_version=ver,
                    reason="blocked by DIRTY dependencies",
                )
                return

            # All plan modules are PASSED/SKIPPED/SUPERSEDED
            reg_outcome = await self.services.verifier.full_regression(
                self.project_id
            )
            st_now, ver_now = self.services.fsm.get_state(self.project_id)
            if st_now != RunState.PREPARING:
                return

            if reg_outcome.passed:
                self.services.fsm.transition(
                    self.project_id,
                    RunState.COMPLETED,
                    expected_version=ver_now,
                    reason="all modules passed and full regression passed",
                )
                self.services.notify.notify(
                    Notification(
                        kind="module_passed",
                        title="Gladron: Project Completed",
                        body="All modules and full regression passed successfully",
                        project_id=self.project_id,
                        module_order=None,
                        urgent=False,
                        action_label=None,
                        action_id=None,
                    )
                )
                return

            with self.services.session_factory() as session:
                for m in (
                    session.query(models_core.Module)
                    .filter(models_core.Module.project_id == self.project_id)
                    .all()
                ):
                    if m.status == ModuleStatus.PASSED:
                        m.status = ModuleStatus.DIRTY
                session.commit()

            self.services.fsm.transition(
                self.project_id,
                RunState.AWAITING_DECISION,
                expected_version=ver_now,
                reason="full regression failed",
            )
            return

        if outcome.kind == "needs_decision":
            summary_parts: list[str] = [outcome.reason or "preflight check requires decision"]
            if outcome.preflight is not None and outcome.preflight.findings:
                first_msg = outcome.preflight.findings[0].message
                if first_msg:
                    summary_parts.append(first_msg)
            self._emit_event(
                DecisionRequired(
                    kind="preflight",
                    ref_id=outcome.module_id,
                    summary=": ".join(part for part in summary_parts if part)[:300],
                )
            )
            self.services.fsm.transition(
                self.project_id,
                RunState.AWAITING_DECISION,
                expected_version=ver,
                reason=outcome.reason or "decision needed",
            )
        elif outcome.kind == "policy_halt":
            self.services.fsm.transition(
                self.project_id,
                RunState.HALTED_POLICY,
                expected_version=ver,
                reason=outcome.reason or "policy halt",
            )
        elif outcome.kind == "blocked":
            self.services.fsm.transition(
                self.project_id,
                RunState.BLOCKED_INFRA,
                expected_version=ver,
                reason=outcome.reason or "blocked by infrastructure",
            )

    async def _handle_dispatched(self) -> None:
        """Dispatch task to worker and track completion or transition to WORKING."""
        module_id, branch, task, attempt_id, attempt_num = self._ensure_context()
        wait_only = None

        async def _on_dispatched(adapter: str, handle: DispatchHandle) -> None:
            self._active_handle = handle
            self._active_adapter = adapter

            with self.services.session_factory() as session:
                proj = (
                    session.query(models_core.Project)
                    .filter(models_core.Project.id == self.project_id)
                    .first()
                )
                if proj:
                    sj = dict(proj.settings_json or {})
                    sj["dispatch"] = {
                        "adapter": adapter,
                        "handle": {
                            "handle_id": getattr(handle, "handle_id", str(handle)),
                            "adapter": getattr(handle, "adapter", adapter),
                            "started_at": (
                                handle.started_at.isoformat()
                                if getattr(handle, "started_at", None)
                                else None
                            ),
                            "pid": getattr(handle, "pid", None),
                            "extra": dict(getattr(handle, "extra", {}) or {}),
                        },
                        "module_id": module_id,
                        "attempt_id": attempt_id,
                    }
                    proj.settings_json = sj
                    session.commit()

            cur_st, cur_ver = self.services.fsm.get_state(self.project_id)
            if cur_st == RunState.DISPATCHED:
                self.services.fsm.transition(
                    self.project_id,
                    RunState.WORKING,
                    expected_version=cur_ver,
                    reason="worker accepted task",
                )

        work_outcome = await run_work(
            self.services,
            self.project_id,
            module_id,
            task,
            branch,
            attempt_number=attempt_num,
            on_dispatched=_on_dispatched,
            wait_only=wait_only,
        )

        await self._handle_work_outcome(work_outcome, module_id)

    async def _handle_working(self) -> None:
        """Poll and monitor active worker execution until completion or interruption."""
        module_id, branch, task, _, attempt_num = self._ensure_context()
        wait_only = self._get_crash_recovery_handle()

        work_outcome = await run_work(
            self.services,
            self.project_id,
            module_id,
            task,
            branch,
            attempt_number=attempt_num,
            wait_only=wait_only,
        )

        await self._handle_work_outcome(work_outcome, module_id)

    async def _handle_work_outcome(
        self, outcome: WorkOutcome, module_id: str
    ) -> None:
        """Process WorkOutcome and transition state machine."""
        self._active_handle = None

        st, ver = self.services.fsm.get_state(self.project_id)
        if st not in (RunState.WORKING, RunState.DISPATCHED):
            return

        if outcome.kind == "completed":
            self._last_commit_sha = outcome.commit_sha
            self.services.fsm.transition(
                self.project_id,
                RunState.VERIFYING,
                expected_version=ver,
                reason="worker completed execution",
            )
            return

        if outcome.kind == "quota_paused":
            resume_at_iso = (
                outcome.resume_at.isoformat() if outcome.resume_at else None
            )
            with self.services.session_factory() as session:
                proj = (
                    session.query(models_core.Project)
                    .filter(models_core.Project.id == self.project_id)
                    .first()
                )
                if proj:
                    sj = dict(proj.settings_json or {})
                    sj["pause"] = {
                        "reason": "quota",
                        "resume_at": resume_at_iso,
                        "previous_state": st.value,
                    }
                    if isinstance(sj.get("dispatch"), dict):
                        disp = dict(sj["dispatch"])
                        disp.pop("handle", None)
                        sj["dispatch"] = disp
                    proj.settings_json = sj
                    proj.resume_state = RunState.DISPATCHED
                    session.commit()

            self.services.fsm.transition(
                self.project_id,
                RunState.PAUSED,
                expected_version=ver,
                reason="quota paused",
            )
            return

        if outcome.kind in ("infra_blocked", "worker_failed"):
            await self.halt_reporter.write(self.project_id, module_id, "infra")
            with self.services.session_factory() as session:
                mod_row = session.query(models_core.Module).filter(models_core.Module.id == module_id).first()
                order = mod_row.order_index if mod_row else 1
            self.services.notify.notify(
                build_notification(
                    "infra_blocked",
                    self.project_id,
                    n=order,
                    adapter=outcome.adapter or "worker",
                )
            )
            self.services.fsm.transition(
                self.project_id,
                RunState.BLOCKED_INFRA,
                expected_version=ver,
                reason=f"infra blocked: {outcome.detail}",
            )
            return

        if outcome.kind == "stalled":
            await self.halt_reporter.write(self.project_id, module_id, "stalled")
            self.services.fsm.transition(
                self.project_id,
                RunState.HALTED_STALLED,
                expected_version=ver,
                reason="worker execution stalled",
            )
            return

    async def _handle_verifying(self) -> None:
        """Run verification pipeline and evaluate pass/fail/tamper outcomes."""
        module_id, branch, _, attempt_id, _ = self._ensure_context()

        commit_sha = self._last_commit_sha
        if commit_sha is None:
            commit_sha = self.services.git.head_of(self.project_id, branch.branch)

        try:
            decision = await run_verification(
                self.services,
                self.project_id,
                module_id,
                attempt_id,
                commit_sha=commit_sha,
                branch=branch,
            )
        except ExecError as exc:
            fc = str(exc.details.get("failure_class", "")).upper()
            _, ver = self.services.fsm.get_state(self.project_id)
            if fc == "DECISION":
                self.services.fsm.transition(
                    self.project_id,
                    RunState.AWAITING_DECISION,
                    expected_version=ver,
                    reason=f"merge decision needed: {exc.message}",
                )
                return
            if fc == "INFRA":
                self.services.fsm.transition(
                    self.project_id,
                    RunState.BLOCKED_INFRA,
                    expected_version=ver,
                    reason=f"verification infra failure: {exc.message}",
                )
                return
            raise

        st, ver = self.services.fsm.get_state(self.project_id)
        if st != RunState.VERIFYING:
            return

        if decision.kind == "passed":
            outcome = decision.outcome or VerificationOutcome(
                passed=True,
                gate_results=(),
                findings=(),
                fingerprint="",
                duration_ms=0,
                degraded_gates=(),
                flaky_tests=(),
                impacted_modules=(),
            )

            try:
                pass_res = await handle_pass(
                    self.services,
                    self.project_id,
                    module_id,
                    attempt_id,
                    outcome,
                    branch,
                    session_auto_pilot_runs=self.session_auto_pilot_runs,
                    override_unacknowledged=self._override_unacknowledged,
                )
            except ExecError as exc:
                if str(exc.details.get("failure_class", "")).upper() == "DECISION":
                    self.services.fsm.transition(
                        self.project_id,
                        RunState.AWAITING_DECISION,
                        expected_version=ver,
                        reason="merge conflict: decision required",
                    )
                    return
                raise
            except (GitError, PolicyViolation):
                self.services.fsm.transition(
                    self.project_id,
                    RunState.AWAITING_DECISION,
                    expected_version=ver,
                    reason="merge conflict: decision required",
                )
                return

            if self.push_hook and hasattr(self.services, "push") and self.services.push is not None:
                try:
                    await self.services.push.push_after_pass(self.project_id, module_id)
                except Exception as exc:
                    logger.warning("push_after_pass failed for %s: %s", self.project_id, exc)

            if pass_res.next_step == "next_module":
                self.session_auto_pilot_runs += 1
                self.services.fsm.transition(
                    self.project_id,
                    RunState.PREPARING,
                    expected_version=ver,
                    reason="module passed; advancing to next module",
                )
                return
            if pass_res.next_step == "await_approval":
                self.services.fsm.transition(
                    self.project_id,
                    RunState.AWAITING_APPROVAL,
                    expected_version=ver,
                    reason="module passed; awaiting human approval",
                )
                return
            if pass_res.next_step == "final_regression":
                reg_outcome = await self.services.verifier.full_regression(
                    self.project_id
                )
                st_now, ver_now = self.services.fsm.get_state(self.project_id)
                if st_now != RunState.VERIFYING:
                    return

                if reg_outcome.passed:
                    self.services.fsm.transition(
                        self.project_id,
                        RunState.COMPLETED,
                        expected_version=ver_now,
                        reason="all modules passed and final regression passed",
                    )
                    self.services.notify.notify(
                        Notification(
                            kind="module_passed",
                            title="Gladron: Project Completed",
                            body="All modules and full regression passed successfully",
                            project_id=self.project_id,
                            module_order=None,
                            urgent=False,
                            action_label=None,
                            action_id=None,
                        )
                    )
                    return

                with self.services.session_factory() as session:
                    for m in (
                        session.query(models_core.Module)
                        .filter(models_core.Module.project_id == self.project_id)
                        .all()
                    ):
                        if m.status == ModuleStatus.PASSED:
                            m.status = ModuleStatus.DIRTY
                    session.commit()
                self.services.fsm.transition(
                    self.project_id,
                    RunState.AWAITING_DECISION,
                    expected_version=ver_now,
                    reason="final regression failed",
                )
                return

        elif decision.kind in ("failed", "empty_commit"):
            self._last_outcome = decision.outcome
            self._empty_commit = (decision.kind == "empty_commit")
            logger.warning(
                "Verification failed for project=%s module=%s (%s); "
                "entering DIAGNOSING->DISPATCHED repair loop",
                self.project_id,
                module_id,
                decision.message or decision.kind,
            )
            self.services.fsm.transition(
                self.project_id,
                RunState.DIAGNOSING,
                expected_version=ver,
                reason=decision.message or "verification failed",
            )
            return

        elif decision.kind == "policy_halt":
            await self.halt_reporter.write(self.project_id, module_id, "policy")
            self.services.fsm.transition(
                self.project_id,
                RunState.HALTED_POLICY,
                expected_version=ver,
                reason="tamper policy streak exceeded",
            )
            return

        elif decision.kind == "decision_needed":
            self.services.fsm.transition(
                self.project_id,
                RunState.AWAITING_DECISION,
                expected_version=ver,
                reason=decision.message,
            )
            return

    async def _handle_diagnosing(self) -> None:
        """Run post-failure recovery planning, retry compilation, or circuit-breaker halting."""
        module_id, branch, _, attempt_id, _ = self._ensure_context()

        fail_plan = await plan_after_failure(
            self.services,
            self.project_id,
            module_id,
            attempt_id,
            self._last_outcome,
            branch=branch,
            empty_commit=self._empty_commit,
        )

        st, ver = self.services.fsm.get_state(self.project_id)
        if st != RunState.DIAGNOSING:
            return

        if fail_plan.kind == "retry":
            if fail_plan.prompt is not None:
                prompt_path = branch.worktree / ".gladron" / "current_task.md"
                try:
                    prompt_path.parent.mkdir(parents=True, exist_ok=True)
                    prompt_path.write_text(fail_plan.prompt.text, encoding="utf-8")
                except OSError as exc:
                    logger.warning("Could not write task prompt to %s: %s", prompt_path, exc)

                settings = self.services.settings_for(self.project_id)
                timeout_minutes = getattr(settings, "module_timeout_minutes", 60)
                timeout_s = float(timeout_minutes * 60)

                with self.services.session_factory() as session:
                    proj_cfg = (
                        session.query(models_core.Project)
                        .filter(models_core.Project.id == self.project_id)
                        .first()
                    )
                    retry_tool_id, retry_model_id = (
                        extract_cli_worker_from_settings(proj_cfg.settings_json)
                        if proj_cfg is not None
                        else (None, None)
                    )
                    mod = (
                        session.query(models_core.Module)
                        .filter(models_core.Module.id == module_id)
                        .first()
                    )
                    module_order = mod.order_index if mod else 1
                    att_row = (
                        session.query(models_core.Attempt)
                        .filter(models_core.Attempt.module_id == module_id)
                        .order_by(models_core.Attempt.number.desc())
                        .first()
                    )
                    actual_attempt_num = (
                        att_row.number if att_row else fail_plan.code_attempts
                    )
                    actual_attempt_id = att_row.id if att_row else ""

                handoff_path = (
                    branch.worktree / ".gladron" / "handoff" / f"mod-{module_order}.json"
                )
                new_task = TaskPackage(
                    task_id=self.services.new_task_id(),
                    project_id=self.project_id,
                    module_id=module_id,
                    module_order=module_order,
                    attempt=actual_attempt_num,
                    prompt_text=fail_plan.prompt.text,
                    prompt_path=prompt_path,
                    cwd=branch.worktree,
                    timeout_s=timeout_s,
                    handoff_path=handoff_path,
                    context_sha256=fail_plan.prompt.sha256,
                    branch=branch.branch,
                    tool_id=retry_tool_id,
                    model=retry_model_id,
                )
                self._current_task = new_task
                self._current_attempt_id = actual_attempt_id
                self._current_attempt_number = actual_attempt_num

                with self.services.session_factory() as session:
                    proj = (
                        session.query(models_core.Project)
                        .filter(models_core.Project.id == self.project_id)
                        .first()
                    )
                    if proj:
                        sj = dict(proj.settings_json or {})
                        sj["dispatch"] = {
                            "task_id": new_task.task_id,
                            "module_id": module_id,
                            "attempt_id": actual_attempt_id,
                        }
                        proj.settings_json = sj
                        session.commit()

                self.services.fsm.transition(
                    self.project_id,
                    RunState.DISPATCHED,
                    expected_version=ver,
                    reason="retry with fix prompt",
                )
                return

            self.services.fsm.transition(
                self.project_id,
                RunState.PREPARING,
                expected_version=ver,
                reason="retry from slice",
            )
            return

        if fail_plan.kind == "halt_max_attempts":
            await self.halt_reporter.write(self.project_id, module_id, "max_attempts")
            with self.services.session_factory() as session:
                mod_row = session.query(models_core.Module).filter(models_core.Module.id == module_id).first()
                order = mod_row.order_index if mod_row else 1
            self.services.notify.notify(
                build_notification(
                    "halted",
                    self.project_id,
                    n=order,
                    attempts=fail_plan.code_attempts,
                )
            )
            self.services.fsm.transition(
                self.project_id,
                RunState.HALTED_MAX_ATTEMPTS,
                expected_version=ver,
                reason="maximum attempts exceeded",
            )
            return

    def _ensure_context(self) -> tuple[str, BranchInfo, TaskPackage, str, int]:
        """Ensure execution context (module_id, branch, task, attempt) is rehydrated."""
        with self.services.session_factory() as session:
            proj = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == self.project_id)
                .first()
            )
            disp = (
                dict(proj.settings_json.get("dispatch", {}))
                if proj and proj.settings_json
                else {}
            )
            mod_id = self._current_module_id or disp.get("module_id")
            att_id = self._current_attempt_id or disp.get("attempt_id")

            if not mod_id:
                mod = (
                    session.query(models_core.Module)
                    .filter(
                        models_core.Module.project_id == self.project_id,
                        models_core.Module.status.in_([
                            ModuleStatus.IN_PROGRESS,
                            ModuleStatus.READY,
                        ]),
                    )
                    .order_by(models_core.Module.order_index.asc())
                    .first()
                )
                if mod:
                    mod_id = mod.id

            if not mod_id:
                mod = (
                    session.query(models_core.Module)
                    .filter(models_core.Module.project_id == self.project_id)
                    .order_by(models_core.Module.order_index.asc())
                    .first()
                )
                if mod:
                    mod_id = mod.id
                else:
                    raise NotFoundError(f"No module found for project {self.project_id}")

            mod_row = (
                session.query(models_core.Module)
                .filter(models_core.Module.id == mod_id)
                .first()
            )
            module_order = mod_row.order_index if mod_row else 1

            if not att_id:
                att = (
                    session.query(models_core.Attempt)
                    .filter(models_core.Attempt.module_id == mod_id)
                    .order_by(models_core.Attempt.number.desc())
                    .first()
                )
                if att:
                    att_id = att.id
                    att_num = att.number
                    prompt_text = att.prompt_text or ""
                    context_sha = att.context_sha256 or ""
                else:
                    att_id = "attempt_1"
                    att_num = 1
                    prompt_text = ""
                    context_sha = ""
            else:
                att = (
                    session.query(models_core.Attempt)
                    .filter(models_core.Attempt.id == att_id)
                    .first()
                )
                att_num = att.number if att else 1
                prompt_text = (att.prompt_text or "") if att else ""
                context_sha = (att.context_sha256 or "") if att else ""

        branch = self._current_branch or self.services.git.prepare_branch(
            self.project_id, mod_id
        )
        prompt_path = branch.worktree / ".gladron" / "current_task.md"
        handoff_path = (
            branch.worktree / ".gladron" / "handoff" / f"mod-{module_order}.json"
        )

        settings = self.services.settings_for(self.project_id)
        timeout_minutes = getattr(settings, "module_timeout_minutes", 60)
        timeout_s = float(timeout_minutes * 60)

        task = self._current_task or TaskPackage(
            task_id=disp.get("task_id") or self.services.new_task_id(),
            project_id=self.project_id,
            module_id=mod_id,
            module_order=module_order,
            attempt=att_num,
            prompt_text=prompt_text,
            prompt_path=prompt_path,
            cwd=branch.worktree,
            timeout_s=timeout_s,
            handoff_path=handoff_path,
            context_sha256=context_sha,
            branch=branch.branch,
        )

        self._current_module_id = mod_id
        self._current_branch = branch
        self._current_task = task
        self._current_attempt_id = att_id
        self._current_attempt_number = att_num

        return mod_id, branch, task, att_id, att_num

    def _get_crash_recovery_handle(self) -> tuple[str, DispatchHandle] | None:
        """Extract dispatch handle from settings_json if recovering from a crash."""
        try:
            with self.services.session_factory() as session:
                proj = (
                    session.query(models_core.Project)
                    .filter(models_core.Project.id == self.project_id)
                    .first()
                )
                if not proj or not proj.settings_json:
                    return None
                disp = proj.settings_json.get("dispatch")
                if not isinstance(disp, dict) or "handle" not in disp:
                    return None
                h_data = disp["handle"]
                if not isinstance(h_data, dict):
                    return None

                raw_start = h_data.get("started_at")
                started_at = (
                    datetime.fromisoformat(raw_start)
                    if raw_start
                    else datetime.now(UTC)
                )
                adapter = str(disp.get("adapter", h_data.get("adapter", "")))
                handle = DispatchHandle(
                    handle_id=str(h_data.get("handle_id", "")),
                    adapter=adapter,
                    started_at=started_at,
                    pid=h_data.get("pid"),
                    extra=dict(h_data.get("extra") or {}),
                )
                return adapter, handle
        except Exception as exc:
            logger.warning(
                "Error restoring crash recovery handle for %s: %s",
                self.project_id,
                exc,
            )
            return None


class OrchestratorCommander(Commander):
    """Commander extension wiring run loop wake notifications and resetting auto-pilot."""

    def __init__(
        self,
        services: RunServices,
        wake: Callable[[str], None],
        orchestrator: Orchestrator,
    ) -> None:
        super().__init__(services, wake)
        self._orchestrator = orchestrator

    def start(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Start project run loop and reset auto-pilot runs counter."""
        res = super().start(project_id, actor, user=user)
        if res.ok:
            self._orchestrator.runner(project_id).session_auto_pilot_runs = 0
        return res

    def approve(
        self,
        project_id: str,
        actor: UserActor | None = None,
        *,
        user: UserActor | None = None,
    ) -> CommandResult:
        """Approve module verification gate and reset auto-pilot runs counter."""
        res = super().approve(project_id, actor, user=user)
        if res.ok:
            self._orchestrator.runner(project_id).session_auto_pilot_runs = 0
        return res


class Orchestrator:
    """Manages active project runners and provides triage command orchestration."""

    def __init__(
        self,
        services: RunServices,
        halt_reporter: HaltReporter,
    ) -> None:
        self._services = services
        self._halt_reporter = halt_reporter
        self._runners: dict[str, ProjectRunner] = {}
        self._lock = threading.Lock()
        self._batcher = TaskBatcher()
        self._cache_scheduler = CacheTTLScheduler()

    def runner(self, project_id: str) -> ProjectRunner:
        """Return the ProjectRunner for project_id, creating it lazily under lock."""
        with self._lock:
            if project_id not in self._runners:
                self._runners[project_id] = ProjectRunner(
                    self._services,
                    project_id,
                    halt_reporter=self._halt_reporter,
                )
            return self._runners[project_id]

    async def start_all(self, project_ids: Sequence[str]) -> None:
        """Start background loops for all specified project IDs."""
        for pid in project_ids:
            r = self.runner(pid)
            r.start_loop()

    async def stop_all(self) -> None:
        """Cancel and await shutdown for all running project runners."""
        with self._lock:
            runners = list(self._runners.values())
        for r in runners:
            await r.stop_loop()

    def commander(self) -> Commander:
        """Create a Commander wired to wake active project runners."""
        return OrchestratorCommander(
            self._services,
            wake=lambda pid: self.runner(pid).wake(),
            orchestrator=self,
        )

    def schedule_next_wave_batch(
        self,
        project_id: str,
        *,
        max_parallel: int = 3,
        model_id: str = "default",
        zone_a_sha256: str = "",
    ) -> TaskBatch | None:
        """Select ready wave, batch via TaskBatcher, and pick via CacheTTLScheduler."""
        ready_ids = select_ready_wave(
            self._services.session_factory,
            project_id,
            max_parallel=max_parallel,
        )
        if not ready_ids:
            return None

        batchables: list[BatchableModule] = []
        with self._services.session_factory() as db:
            rows = (
                db.query(models_core.Module)
                .filter(
                    models_core.Module.project_id == project_id,
                    models_core.Module.id.in_(ready_ids),
                )
                .order_by(models_core.Module.order_index.asc())
                .all()
            )
            batchables.extend(
                BatchableModule(
                    id=mod.id,
                    allowed_paths=[str(p) for p in (mod.allowed_paths or [])],
                    model_id=model_id,
                    zone_a_sha256=zone_a_sha256,
                )
                for mod in rows
            )

        batches = self._batcher.build_batches(batchables)
        picked = self._cache_scheduler.pick_next_batch(project_id, batches)
        if picked is not None:
            self._cache_scheduler.record_dispatch(project_id, picked.model_id, picked.zone_a_sha256)
        return picked

    def hydrate_module_worktree(
        self,
        repo_root: Path,
        worktree_path: Path,
        *,
        slot_index: int,
    ) -> WorktreeEnv:
        """Hydrate an isolated module worktree via `WorktreeHydrator`."""
        hydrator = WorktreeHydrator(repo_root)
        return hydrator.hydrate(worktree_path, slot_index=slot_index)

    def build_handoff_dossier(
        self,
        repo_root: Path,
        *,
        module_title: str,
        module_order: int,
        changed_files: Sequence[str],
        brain_root: Path | None = None,
    ) -> str:
        """Compile a ~160-token AST module dossier for downstream handoffs."""
        return build_module_dossier(
            repo_root,
            module_title,
            module_order,
            changed_files,
            brain_root=brain_root,
        )

    def handle_verification_failure(
        self,
        project_id: str,
        module_id: str,
        *,
        worker_output: str,
        failed_gates: Sequence[str],
        allow_park_and_continue: bool = False,
    ) -> tuple[str | None, list[str]]:
        """Detect upstream contract defects (RFC) and optionally park stubborn modules."""
        rfc = detect_contract_defect_rfc(worker_output, failed_gates)
        remaining: list[str] = []
        if allow_park_and_continue:
            reason = f"Contract defect RFC: {rfc}" if rfc else f"Failed gates: {', '.join(failed_gates)}"
            remaining = park_module_and_continue(
                self._services.session_factory,
                project_id,
                module_id,
                reason=reason,
            )
        return rfc, remaining

    def select_quota_fallback(
        self,
        current_provider: str,
        current_model: str,
        candidates: Sequence[tuple[str, str]],
    ) -> tuple[str, str] | None:
        """Transparently select an explicit cross-family fallback model on quota wall."""
        picked = select_cross_family_quota_fallback(current_provider, current_model, candidates)
        if picked is not None:
            logger.info(
                "Cross-family quota fallback selected: %s/%s -> %s/%s",
                current_provider,
                current_model,
                picked[0],
                picked[1],
            )
        return picked

    @contextlib.contextmanager
    def system_awake_session(self) -> Iterator[bool]:
        """Keep Windows awake during long orchestrator runs, always releasing on exit."""
        with keep_system_awake() as active:
            yield active


def _paths_overlap(paths_a: Sequence[str], paths_b: Sequence[str]) -> bool:
    """Return True if two allowed_paths lists could touch overlapping files or directories."""
    if not paths_a or not paths_b:
        return True
    for a in paths_a:
        na = a.strip().replace("\\", "/").rstrip("/*").lower()
        for b in paths_b:
            nb = b.strip().replace("\\", "/").rstrip("/*").lower()
            if not na or not nb or na == nb or na.startswith(nb + "/") or nb.startswith(na + "/"):
                return True
    return False


def select_ready_wave(
    session_factory: sessionmaker[Session] | Callable[[], Session],
    project_id: str,
    *,
    max_parallel: int = 2,
) -> list[str]:
    """Select up to max_parallel mutually independent READY modules (non-overlapping paths, deps PASSED)."""
    limit = max(1, min(4, max_parallel))
    with session_factory() as db:
        modules = (
            db.query(models_core.Module)
            .filter(models_core.Module.project_id == project_id)
            .order_by(models_core.Module.order_index.asc())
            .all()
        )
        passed_ids = {m.id for m in modules if m.status == ModuleStatus.PASSED}
        dep_rows = db.query(models_core.ModuleDependency).all()
        deps_by_mod: dict[str, list[str]] = {}
        for d in dep_rows:
            deps_by_mod.setdefault(d.module_id, []).append(d.depends_on_module_id)

        selected_ids: list[str] = []
        selected_paths: list[list[str]] = []

        for mod in modules:
            if mod.status != ModuleStatus.READY:
                continue
            deps = deps_by_mod.get(mod.id, [])
            if any(dep not in passed_ids for dep in deps):
                continue
            mod_paths = [str(p) for p in (mod.allowed_paths or [])]
            if any(_paths_overlap(mod_paths, existing) for existing in selected_paths):
                continue
            selected_ids.append(mod.id)
            selected_paths.append(mod_paths)
            if len(selected_ids) >= limit:
                break

        return selected_ids


def park_module_and_continue(
    session_factory: sessionmaker[Session] | Callable[[], Session],
    project_id: str,
    module_id: str,
    *,
    reason: str,
) -> list[str]:
    """Park a stubborn non-blocking module as HALTED and return remaining independent READY module IDs."""
    with session_factory() as db:
        mod = (
            db.query(models_core.Module)
            .filter(models_core.Module.project_id == project_id, models_core.Module.id == module_id)
            .first()
        )
        if mod is not None:
            mod.status = ModuleStatus.HALTED
            mod.updated_at = datetime.now(UTC)
            logger.warning(
                "Parked module %s in project %s (Park-Don't-Halt): %s",
                module_id,
                project_id,
                reason[:200],
            )
            db.commit()

    return select_ready_wave(session_factory, project_id, max_parallel=3)


def detect_contract_defect_rfc(worker_output: str, failed_gates: Sequence[str]) -> str | None:
    """Detect CONTRACT_DEFECT: <evidence> emitted on a contract gate failure for ArrService escalation."""
    has_contract_gate = any("G4" in g.upper() or "CONTRACT" in g.upper() for g in failed_gates)
    if not has_contract_gate:
        return None
    for line in worker_output.splitlines():
        stripped = line.strip()
        if stripped.upper().startswith("CONTRACT_DEFECT:"):
            evidence = stripped.split(":", 1)[1].strip()
            if evidence:
                return evidence[:1_000]
    return None


def select_cross_family_quota_fallback(
    current_provider: str,
    current_model: str,
    candidates: Sequence[tuple[str, str]],
) -> tuple[str, str] | None:
    """Select an alternate model family during quota pause before falling back to multi-hour sleep."""
    from app.llm.types import infer_model_family

    cur_family = infer_model_family(current_provider, current_model)
    for prov, model in candidates:
        if infer_model_family(prov, model) != cur_family:
            return prov, model
    return None
