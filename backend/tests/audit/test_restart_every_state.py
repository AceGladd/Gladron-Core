"""Audit tests verifying restart behavior and crash recovery across all 16 RunState values."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.enums import GateId, GateStatus, ModuleKind, ModuleStatus, RunState
from app.core.event_log import EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.ports import BranchInfo, RunServices
from app.core.recovery import RecoveryPorts, reconcile_project
from app.core.redactor import Redactor
from app.db import models_core
from app.db.base import Base
from app.db.session import session_scope
from app.git.webhook import GitEvent


class FakeRecoveryPorts(RecoveryPorts):
    """Controllable test implementation of RecoveryPorts recording all cleanup calls."""

    def __init__(self) -> None:
        self.orphan_wts: list[Path] = []
        self.removed_wts: list[Path] = []
        self.orphan_qdirs: list[Path] = []
        self.removed_qdirs: list[Path] = []
        self.branch_heads: dict[tuple[str, str], str] = {}
        self.spool: dict[str, list[GitEvent]] = {}
        self.proc_map: dict[str, list[int]] = {}
        self.killed_pids: list[int] = []
        self.hooks_ok_map: dict[str, bool] = {}

    def orphan_worktrees(self, project_id: str) -> list[Path]:
        _ = project_id
        return list(self.orphan_wts)

    def remove_worktree(self, project_id: str, path: Path) -> bool:
        _ = project_id
        self.removed_wts.append(path)
        if path in self.orphan_wts:
            self.orphan_wts.remove(path)
        return True

    def orphan_quarantine_dirs(self) -> list[Path]:
        return list(self.orphan_qdirs)

    def remove_dir(self, path: Path) -> bool:
        self.removed_qdirs.append(path)
        if path in self.orphan_qdirs:
            self.orphan_qdirs.remove(path)
        return True

    def branch_head(self, project_id: str, branch: str) -> str | None:
        return self.branch_heads.get((project_id, branch))

    def drain_spool(self, project_id: str) -> list[GitEvent]:
        return self.spool.pop(project_id, [])

    def worker_processes(self, project_id: str) -> list[int]:
        return list(self.proc_map.get(project_id, []))

    def kill_pid(self, pid: int) -> None:
        self.killed_pids.append(pid)
        if pid in self.proc_map.get("default", []):
            self.proc_map["default"].remove(pid)

    def hooks_ok(self, project_id: str) -> bool:
        return self.hooks_ok_map.get(project_id, True)


class FakeGitPort:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.installed_hooks: list[str] = []

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        wt = self.tmp_path / "worktrees" / module_id
        wt.mkdir(parents=True, exist_ok=True)
        return BranchInfo(
            branch=f"gladron/mod-{module_id}",
            worktree=wt,
            checkpoint_tag=f"gladron/checkpoint-{module_id}",
            base_sha="base-sha-1",
        )

    def head_of(self, project_id: str, branch: str) -> str:
        _ = (project_id, branch)
        return "head-commit-sha"

    def reset_to_checkpoint(self, project_id: str, module_id: str) -> str:
        _ = (project_id, module_id)
        return "checkpoint-sha"

    def merge(
        self,
        project_id: str,
        module_id: str,
        *,
        strategy: Literal["ff-only", "squash"],
        message: str,
    ) -> str:
        _ = (project_id, module_id, strategy, message)
        return "merged-sha"

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        _ = (project_id, module_id, ref)

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        _ = (project_id, base, head)
        return ["file1.py"]

    def hooks_ok(self, project_id: str) -> bool:
        _ = project_id
        return True

    def install_hooks(self, project_id: str) -> None:
        self.installed_hooks.append(project_id)

    def commit_brain_files(
        self,
        project_id: str,
        files: Mapping[str, str],
        message: str,
    ) -> str | None:
        _ = (project_id, files, message)
        return "brain-sha"


def build_recovery_services(
    tmp_path: Path,
) -> tuple[RunServices, sessionmaker[Session], EventLog, FakeRecoveryPorts]:
    """Construct minimal RunServices and FakeRecoveryPorts for recovery audit tests."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'audit_recovery.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    bus = EventBus()
    event_log = EventLog(tmp_path / "events", Redactor(), bus)
    fsm = FsmStore(session_factory, event_log)

    recovery_ports = FakeRecoveryPorts()
    git = FakeGitPort(tmp_path)

    worker = AsyncMock()
    completion = AsyncMock()
    verifier = AsyncMock()
    push = AsyncMock()
    notify = AsyncMock()
    memory = AsyncMock()
    maps = AsyncMock()
    forensic = AsyncMock()
    slicer = AsyncMock()
    prompts = AsyncMock()
    preflight = AsyncMock()

    cfg = Settings()

    async def instant_sleep(d: float) -> None:
        _ = d

    services = RunServices(
        session_factory=session_factory,
        fsm=fsm,
        event_log=event_log,
        settings_for=lambda pid: cfg,
        prompts=prompts,
        preflight=preflight,
        git=git,
        worker=worker,
        completion=completion,
        verifier=verifier,
        maps=maps,
        memory=memory,
        forensic=forensic,
        slicer=slicer,
        notify=notify,
        push=push,
        clock=lambda: datetime.now(UTC),
        sleep=instant_sleep,
        new_task_id=lambda: "task-recov-audit",
    )

    return services, session_factory, event_log, recovery_ports


def seed_project_state(
    session_factory: sessionmaker[Session],
    project_id: str,
    state: RunState,
    *,
    has_module: bool = True,
    has_attempt: bool = True,
    code_attempts: int = 1,
    worker_pid: int = 4242,
) -> tuple[str, str]:
    """Seed project, module, and attempt in DB matching the given state."""
    mod_id = f"m-{project_id}"
    att_id = f"a-{project_id}"
    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=project_id,
            name=f"Project {project_id}",
            target_repo_path=f"/repo/{project_id}",
            base_branch="main",
            run_state=state,
            run_version=1,
            auto_pilot=True,
            current_module_id=mod_id if has_module else None,
            settings_json={
                "dispatch": {
                    "handle": {
                        "handle_id": "h-123",
                        "adapter": "generic_cli",
                        "pid": worker_pid,
                    }
                }
            },
        )
        session.add(proj)

        if has_module:
            is_active = state in (RunState.WORKING, RunState.DISPATCHED)
            mod = models_core.Module(
                id=mod_id,
                project_id=project_id,
                order_index=1,
                title="Module 1",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.IN_PROGRESS if is_active else ModuleStatus.READY,
                code_attempts=code_attempts,
                branch_name=f"gladron/{mod_id}",
            )
            session.add(mod)

            if has_attempt:
                att = models_core.Attempt(
                    id=att_id,
                    module_id=mod_id,
                    number=1,
                    ladder_level=1,
                    started_at=datetime.now(UTC),
                    passed=None,
                    commit_sha="base-sha-1",
                )
                session.add(att)

                # Add a dummy gate result to test cleanup in VERIFYING state
                gate_res = models_core.GateResult(
                    id=f"gr-{project_id}",
                    attempt_id=att_id,
                    gate=GateId.G0,
                    status=GateStatus.PASSED,
                    findings_json=[],
                    output_excerpt="ok",
                    duration_ms=10,
                )
                session.add(gate_res)

    return mod_id, att_id


# =============================================================================
# Parametrized Audit: Restart in Every One of the 16 RunState Values
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected_reconciled_state"),
    [
        (RunState.IDLE, RunState.IDLE),
        (RunState.INCEPTION, RunState.PAUSED),
        (RunState.PREPARING, RunState.PREPARING),
        (RunState.DISPATCHED, RunState.BLOCKED_INFRA),
        (RunState.WORKING, RunState.BLOCKED_INFRA),
        (RunState.VERIFYING, RunState.VERIFYING),
        (RunState.DIAGNOSING, RunState.DIAGNOSING),
        (RunState.AWAITING_APPROVAL, RunState.AWAITING_APPROVAL),
        (RunState.AWAITING_DECISION, RunState.AWAITING_DECISION),
        (RunState.PAUSED, RunState.PAUSED),
        (RunState.BLOCKED_INFRA, RunState.BLOCKED_INFRA),
        (RunState.HALTED_MAX_ATTEMPTS, RunState.HALTED_MAX_ATTEMPTS),
        (RunState.HALTED_STALLED, RunState.HALTED_STALLED),
        (RunState.HALTED_POLICY, RunState.HALTED_POLICY),
        (RunState.COMPLETED, RunState.COMPLETED),
        (RunState.ABORTED, RunState.ABORTED),
    ],
)
async def test_restart_in_every_runstate_without_commit(
    tmp_path: Path,
    state: RunState,
    expected_reconciled_state: RunState,
) -> None:
    """Verify crash recovery for all 16 states without new commit (dangling worker interrupted)."""
    services, session_factory, event_log, ports = build_recovery_services(tmp_path)
    project_id = f"p_{state.value.lower()}"

    # Setup environment artifacts: orphan worktree, quarantine dir, spool event, worker PID
    wt_path = tmp_path / "worktrees" / f"orphan_{project_id}"
    wt_path.mkdir(parents=True, exist_ok=True)
    ports.orphan_wts = [wt_path]

    qdir_path = tmp_path / "quarantine" / f"q_{project_id}"
    qdir_path.mkdir(parents=True, exist_ok=True)
    ports.orphan_qdirs = [qdir_path]

    worker_pid = 7788
    ports.proc_map[project_id] = [worker_pid]

    # Spool with already verified or matching commit
    ports.spool[project_id] = [
        GitEvent(
            project_id=project_id,
            sha="base-sha-1",
            branch=f"gladron/m-{project_id}",
            ts=1700000000,
        )
    ]

    mod_id, att_id = seed_project_state(
        session_factory,
        project_id,
        state,
        has_module=True,
        has_attempt=True,
        code_attempts=1,
        worker_pid=worker_pid,
    )

    # 1. Execute recovery reconciliation
    action = await reconcile_project(services, ports, project_id)
    assert action.project_id == project_id

    # Assert resulting state
    final_state, _ = services.fsm.get_state(project_id)
    assert final_state == expected_reconciled_state, (
        f"From {state.value}, expected {expected_reconciled_state.value}, got {final_state.value}"
    )

    # Assert orphan worktrees, quarantine dirs, and worker processes were cleaned
    assert wt_path in ports.removed_wts, "Orphan worktree was not removed"
    assert qdir_path in ports.removed_qdirs, "Orphan quarantine directory was not removed"
    assert worker_pid in ports.killed_pids, "Dangling worker PID was not killed"

    # Assert VERIFYING clears prior GateResult rows
    with session_scope(session_factory) as session:
        gate_results = (
            session.query(models_core.GateResult)
            .filter(models_core.GateResult.attempt_id == att_id)
            .all()
        )
        if state == RunState.VERIFYING:
            assert len(gate_results) == 0, "GateResult rows were not cleared in VERIFYING state"
        else:
            assert len(gate_results) == 1, "GateResult row unexpectedly modified"

        # Assert no attempt was created or duplicated, and code_attempts is unchanged
        attempts = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == mod_id)
            .all()
        )
        assert len(attempts) == 1, f"Attempt was created or duplicated: found {len(attempts)}"
        mod = session.get(models_core.Module, mod_id)
        assert mod is not None
        assert mod.code_attempts == 1, "code_attempts was unexpectedly modified"

        # Assert event hash chain is verified
        chain_verify = event_log.verify_chain(session, project_id)
        assert chain_verify.ok, f"Event log hash chain corrupt: {chain_verify.reason}"

    # 2. Idempotence: a second reconcile call leaves state and data stable
    second_action = await reconcile_project(services, ports, project_id)
    assert second_action.project_id == project_id
    second_state, _ = services.fsm.get_state(project_id)
    assert second_state == expected_reconciled_state, "Second reconciliation changed state"

    # Static retention for PAUSED, HALTED_*, AWAITING_*
    if state in (
        RunState.PAUSED,
        RunState.HALTED_MAX_ATTEMPTS,
        RunState.HALTED_STALLED,
        RunState.HALTED_POLICY,
        RunState.AWAITING_APPROVAL,
        RunState.AWAITING_DECISION,
    ):
        assert second_state == state, f"Static retention failed for {state.value}"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [RunState.DISPATCHED, RunState.WORKING])
async def test_restart_in_dispatched_or_working_with_new_commit(
    tmp_path: Path,
    state: RunState,
) -> None:
    """DISPATCHED or WORKING with a new commit reconciles to VERIFYING."""
    services, session_factory, event_log, ports = build_recovery_services(tmp_path)
    project_id = f"p_commit_{state.value.lower()}"

    new_commit_sha = "f" * 40
    branch_name = f"gladron/m-{project_id}"
    ports.branch_heads[(project_id, branch_name)] = new_commit_sha

    mod_id, _att_id = seed_project_state(
        session_factory,
        project_id,
        state,
        has_module=True,
        has_attempt=True,
        code_attempts=1,
    )

    action = await reconcile_project(services, ports, project_id)

    # State must be VERIFYING
    final_state, _ = services.fsm.get_state(project_id)
    assert final_state == RunState.VERIFYING
    assert action.new_state == RunState.VERIFYING
    if state == RunState.DISPATCHED:
        assert "transitioned_to_working" in action.actions
        assert "transitioned_to_verifying" in action.actions
    else:
        assert "transitioned_to_verifying" in action.actions

    with session_scope(session_factory) as session:
        # No extra attempt created
        attempts = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == mod_id)
            .all()
        )
        assert len(attempts) == 1
        mod = session.get(models_core.Module, mod_id)
        assert mod is not None
        assert mod.code_attempts == 1

        # Event chain verified
        chain_verify = event_log.verify_chain(session, project_id)
        assert chain_verify.ok, f"Event log hash chain corrupt: {chain_verify.reason}"
