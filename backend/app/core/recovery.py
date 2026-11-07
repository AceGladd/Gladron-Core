"""Crash recovery and reconciliation of project state, worktrees, and processes.

This module provides recovery procedures to reconcile running projects after an
unexpected daemon restart, crash, or reboot, cleaning orphan worktrees,
terminating dangling worker processes, draining Git events, and determining
safe resume/verify/re-dispatch state machine transitions.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.core.enums import ModuleStatus, RunState
from app.core.errors import NotFoundError
from app.core.event_schema import NotificationEvent, emit
from app.core.ports import RunServices
from app.db import models_core
from app.git.webhook import GitEvent

logger = logging.getLogger(__name__)

__all__ = [
    "RecoveryAction",
    "RecoveryPorts",
    "reconcile_all",
    "reconcile_project",
]


@dataclass(frozen=True, slots=True)
class RecoveryAction:
    """Action taken during project crash reconciliation."""

    project_id: str
    previous_state: RunState
    new_state: RunState | None
    actions: tuple[str, ...]
    note: str


class RecoveryPorts(Protocol):
    """External environment ports required for crash recovery."""

    def orphan_worktrees(self, project_id: str) -> list[Path]:
        """List orphan worktree directories associated with the project."""
        ...

    def remove_worktree(self, project_id: str, path: Path) -> bool:
        """Remove an orphan worktree directory; returns True if removed."""
        ...

    def orphan_quarantine_dirs(self) -> list[Path]:
        """List orphan quarantine directories across the daemon."""
        ...

    def remove_dir(self, path: Path) -> bool:
        """Remove a directory safely; returns True if removed."""
        ...

    def branch_head(self, project_id: str, branch: str) -> str | None:
        """Return the current commit SHA of a project branch if it exists."""
        ...

    def drain_spool(self, project_id: str) -> list[GitEvent]:
        """Drain and return queued spool events for the project."""
        ...

    def worker_processes(self, project_id: str) -> list[int]:
        """Return PIDs of dangling worker processes belonging to the project."""
        ...

    def kill_pid(self, pid: int) -> None:
        """Terminate a worker process PID."""
        ...

    def hooks_ok(self, project_id: str) -> bool:
        """Return True if required Git hooks are installed and intact."""
        ...


def _clean_orphans(ports: RecoveryPorts, project_id: str, actions: list[str]) -> None:
    """Clean orphan worktrees, quarantine directories, and worker processes without raising."""
    # 1. Orphan worktrees
    try:
        wts = ports.orphan_worktrees(project_id)
        for wt in wts:
            try:
                ok = ports.remove_worktree(project_id, wt)
                if ok:
                    actions.append(f"removed_orphan_worktree:{wt.name}")
                else:
                    actions.append(f"failed_remove_worktree:{wt.name}")
            except Exception as exc:
                logger.warning("Error removing worktree %s: %s", wt, exc)
                actions.append(f"failed_remove_worktree:{wt.name}:{exc}")
    except Exception as exc:
        logger.warning("Error listing orphan worktrees for %s: %s", project_id, exc)
        actions.append(f"failed_list_worktrees:{exc}")

    # 2. Orphan quarantine dirs
    try:
        qdirs = ports.orphan_quarantine_dirs()
        for qd in qdirs:
            try:
                ok = ports.remove_dir(qd)
                if ok:
                    actions.append(f"removed_quarantine_dir:{qd.name}")
                else:
                    actions.append(f"failed_remove_quarantine:{qd.name}")
            except Exception as exc:
                logger.warning("Error removing quarantine dir %s: %s", qd, exc)
                actions.append(f"failed_remove_quarantine:{qd.name}:{exc}")
    except Exception as exc:
        logger.warning("Error listing orphan quarantine dirs: %s", exc)
        actions.append(f"failed_list_quarantine:{exc}")

    # 3. Worker processes
    try:
        pids = ports.worker_processes(project_id)
        for pid in pids:
            try:
                ports.kill_pid(pid)
                actions.append(f"killed_worker_pid:{pid}")
            except Exception as exc:
                logger.warning("Error killing worker pid %s: %s", pid, exc)
                actions.append(f"failed_kill_worker_pid:{pid}:{exc}")
    except Exception as exc:
        logger.warning("Error listing worker processes for %s: %s", project_id, exc)
        actions.append(f"failed_list_worker_processes:{exc}")


def _check_hooks(services: RunServices, ports: RecoveryPorts, project_id: str, actions: list[str]) -> None:
    """Verify and conditionally reinstall Git hooks."""
    try:
        if not ports.hooks_ok(project_id):
            actions.append("hooks_check_failed")
            if hasattr(services, "git") and hasattr(services.git, "install_hooks"):
                services.git.install_hooks(project_id)
                actions.append("reinstalled_hooks")
    except Exception as exc:
        logger.warning("Error checking Git hooks for %s: %s", project_id, exc)
        actions.append(f"failed_hooks_check:{exc}")


async def reconcile_project(
    services: RunServices,
    ports: RecoveryPorts,
    project_id: str,
) -> RecoveryAction:
    """Idempotently reconcile project state after crash or restart."""
    previous_state, version = services.fsm.get_state(project_id)
    actions: list[str] = []
    new_state: RunState | None = None
    note: str = ""

    # Always perform orphan cleanup (worktrees, quarantine, dangling processes)
    _clean_orphans(ports, project_id, actions)
    _check_hooks(services, ports, project_id, actions)

    # 1. States where state is unchanged: only clean orphans
    passive_states = {
        RunState.IDLE,
        RunState.COMPLETED,
        RunState.ABORTED,
        RunState.AWAITING_APPROVAL,
        RunState.AWAITING_DECISION,
        RunState.HALTED_MAX_ATTEMPTS,
        RunState.HALTED_STALLED,
        RunState.HALTED_POLICY,
        RunState.BLOCKED_INFRA,
        RunState.PREPARING,
        RunState.DIAGNOSING,
        RunState.PAUSED,
    }

    if previous_state in passive_states:
        new_state = None
        if previous_state == RunState.PREPARING:
            note = "restarted during preparing; stays preparing"
        elif previous_state == RunState.DIAGNOSING:
            note = "restarted during diagnosing; state preserved"
        elif previous_state == RunState.PAUSED:
            note = "restarted while paused; state preserved"
        else:
            note = f"reconciled in {previous_state.value}; state unchanged"

    # 2. INCEPTION -> PAUSED
    elif previous_state == RunState.INCEPTION:
        note = "restarted during inception; resume to continue (progress is saved)"
        services.fsm.transition(
            project_id,
            RunState.PAUSED,
            expected_version=version,
            reason=note,
        )
        new_state = RunState.PAUSED
        actions.append("transitioned_to_paused")

    # 3. VERIFYING -> clean orphan verification worktrees, keep state, delete prior GateResult rows
    elif previous_state == RunState.VERIFYING:
        new_state = None
        note = "restarted during verifying; cleared prior gate results for attempt re-verification"
        with services.session_factory() as session:
            proj = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == project_id)
                .first()
            )
            mod_id = proj.current_module_id if proj else None
            if mod_id:
                att = (
                    session.query(models_core.Attempt)
                    .filter(models_core.Attempt.module_id == mod_id)
                    .order_by(models_core.Attempt.number.desc())
                    .first()
                )
                if att is not None:
                    deleted = (
                        session.query(models_core.GateResult)
                        .filter(models_core.GateResult.attempt_id == att.id)
                        .delete()
                    )
                    session.commit()
                    if deleted > 0:
                        actions.append(f"cleared_gate_results:{deleted}")

    # 4. DISPATCHED or WORKING
    elif previous_state in (RunState.DISPATCHED, RunState.WORKING):
        # Drain spool and dedupe
        spool_events = ports.drain_spool(project_id)
        actions.append(f"drained_spool:{len(spool_events)}")

        with services.session_factory() as session:
            proj = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == project_id)
                .first()
            )
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            mod_id = proj.current_module_id
            if mod_id is None:
                active_mod = (
                    session.query(models_core.Module)
                    .filter(
                        models_core.Module.project_id == project_id,
                        models_core.Module.status.in_([ModuleStatus.IN_PROGRESS, ModuleStatus.READY]),
                    )
                    .order_by(models_core.Module.order_index.asc())
                    .first()
                )
                if active_mod:
                    mod_id = active_mod.id

            verified_commit_shas = {
                row[0]
                for row in (
                    session.query(models_core.Attempt.commit_sha)
                    .join(
                        models_core.Module,
                        models_core.Attempt.module_id == models_core.Module.id,
                    )
                    .filter(
                        models_core.Module.project_id == project_id,
                        models_core.Attempt.commit_sha.isnot(None),
                        models_core.Attempt.passed.isnot(None),
                    )
                    .all()
                )
                if row[0]
            }

            active_spool_events: list[GitEvent] = []
            for ev in spool_events:
                if ev.sha in verified_commit_shas:
                    actions.append(f"discarded_spool_event:{ev.sha}")
                else:
                    active_spool_events.append(ev)

            # Determine module branch name and baseline_sha
            branch_name = f"gladron/mod-{mod_id}" if mod_id else "gladron/mod-default"
            current_attempt = None
            if mod_id:
                mod = session.query(models_core.Module).filter(models_core.Module.id == mod_id).first()
                if mod and mod.branch_name:
                    branch_name = mod.branch_name
                current_attempt = (
                    session.query(models_core.Attempt)
                    .filter(models_core.Attempt.module_id == mod_id)
                    .order_by(models_core.Attempt.number.desc())
                    .first()
                )

            baseline_sha: str | None = None
            if current_attempt is not None:
                is_restart = bool(current_attempt.ladder_level == 4)
                if current_attempt.number > 1 and not is_restart:
                    prev_attempt = (
                        session.query(models_core.Attempt)
                        .filter(
                            models_core.Attempt.module_id == mod_id,
                            models_core.Attempt.number < current_attempt.number,
                            models_core.Attempt.commit_sha.isnot(None),
                        )
                        .order_by(models_core.Attempt.number.desc())
                        .first()
                    )
                    if prev_attempt and prev_attempt.commit_sha:
                        baseline_sha = prev_attempt.commit_sha

            if baseline_sha is None and mod_id and hasattr(services, "git") and services.git is not None:
                try:
                    b_info = services.git.prepare_branch(project_id, mod_id)
                    baseline_sha = b_info.base_sha
                except Exception:
                    baseline_sha = None

            head = ports.branch_head(project_id, branch_name)
            if head is None and active_spool_events:
                head = active_spool_events[-1].sha

            has_new_commit = (
                head is not None
                and head != baseline_sha
                and head not in verified_commit_shas
            )

        if has_new_commit:
            if previous_state == RunState.WORKING:
                services.fsm.transition(
                    project_id,
                    RunState.VERIFYING,
                    expected_version=version,
                    reason="reconciliation found new commit",
                )
                new_state = RunState.VERIFYING
                note = "reconciled with new commit; transitioning to VERIFYING"
                actions.append("transitioned_to_verifying")
            else:
                # DISPATCHED -> WORKING -> VERIFYING
                t1 = services.fsm.transition(
                    project_id,
                    RunState.WORKING,
                    expected_version=version,
                    reason="reconciliation worker accepted task",
                )
                services.fsm.transition(
                    project_id,
                    RunState.VERIFYING,
                    expected_version=t1.version,
                    reason="reconciliation found new commit",
                )
                new_state = RunState.VERIFYING
                note = "reconciled with new commit via WORKING; transitioning to VERIFYING"
                actions.append("transitioned_to_working")
                actions.append("transitioned_to_verifying")
        else:
            note = "worker was interrupted by a restart; resume to re-dispatch the same attempt"
            with services.session_factory() as session:
                proj_row = (
                    session.query(models_core.Project)
                    .filter(models_core.Project.id == project_id)
                    .first()
                )
                if proj_row and proj_row.settings_json:
                    new_sj = dict(proj_row.settings_json)
                    if "dispatch" in new_sj and isinstance(new_sj["dispatch"], dict):
                        d_dict = dict(new_sj["dispatch"])
                        d_dict.pop("handle", None)
                        new_sj["dispatch"] = d_dict
                        proj_row.settings_json = new_sj
                    session.commit()
            services.fsm.transition(
                project_id,
                RunState.BLOCKED_INFRA,
                expected_version=version,
                reason=note,
            )
            new_state = RunState.BLOCKED_INFRA
            actions.append("transitioned_to_blocked_infra")

    # Record and emit recovery event
    try:
        with services.session_factory() as session:
            record = emit(
                services.event_log,
                session,
                project_id=project_id,
                model=NotificationEvent(
                    kind="recovery",
                    title="Recovery Action",
                    body=f"{note} ({', '.join(actions)})",
                ),
            )
            session.commit()
            if hasattr(services.event_log, "publish"):
                services.event_log.publish(record)
    except Exception as exc:
        logger.warning("Failed to append recovery event for %s: %s", project_id, exc)

    return RecoveryAction(
        project_id=project_id,
        previous_state=previous_state,
        new_state=new_state,
        actions=tuple(actions),
        note=note,
    )


async def reconcile_all(
    services: RunServices,
    ports: RecoveryPorts,
    project_ids: Sequence[str],
) -> list[RecoveryAction | Exception]:
    """Reconcile multiple projects sequentially, continuing past individual failures."""
    results: list[RecoveryAction | Exception] = []
    for pid in project_ids:
        try:
            res = await reconcile_project(services, ports, pid)
            results.append(res)
        except Exception as exc:
            logger.exception("Reconciliation failed for project %s: %s", pid, exc)
            results.append(exc)
    return results
