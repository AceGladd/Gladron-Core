"""Comprehensive test suite for crash recovery and project reconciliation."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.enums import GateId, GateStatus, ModuleKind, ModuleStatus, RunState
from app.core.event_log import EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.ports import BranchInfo, PushResult, RunServices
from app.core.recovery import RecoveryAction, RecoveryPorts, reconcile_all, reconcile_project
from app.core.redactor import get_redactor
from app.db import models_core
from app.db.base import Base
from app.db.models_ext import Event
from app.db.session import session_scope
from app.git.webhook import GitEvent
from app.llm.preflight import PreflightReport
from app.llm.prompts import CompiledPrompt
from app.pipeline.report import VerificationOutcome
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll, WorkerState


class FakeRecoveryPorts(RecoveryPorts):
    """Controllable test implementation of RecoveryPorts."""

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
        self.fail_remove: bool = False

    def orphan_worktrees(self, project_id: str) -> list[Path]:
        _ = project_id
        return list(self.orphan_wts)

    def remove_worktree(self, project_id: str, path: Path) -> bool:
        _ = project_id
        if self.fail_remove:
            return False
        self.removed_wts.append(path)
        return True

    def orphan_quarantine_dirs(self) -> list[Path]:
        return list(self.orphan_qdirs)

    def remove_dir(self, path: Path) -> bool:
        if self.fail_remove:
            return False
        self.removed_qdirs.append(path)
        return True

    def branch_head(self, project_id: str, branch: str) -> str | None:
        return self.branch_heads.get((project_id, branch))

    def drain_spool(self, project_id: str) -> list[GitEvent]:
        return self.spool.pop(project_id, [])

    def worker_processes(self, project_id: str) -> list[int]:
        return list(self.proc_map.get(project_id, []))

    def kill_pid(self, pid: int) -> None:
        self.killed_pids.append(pid)

    def hooks_ok(self, project_id: str) -> bool:
        return self.hooks_ok_map.get(project_id, True)


class FakeGitPort:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.installed_hooks: list[str] = []

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        wt = self.tmp_path / "worktree" / module_id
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


class FakeWorkerPort:
    async def dispatch(self, task: TaskPackage) -> tuple[str, DispatchHandle]:
        handle = DispatchHandle(
            handle_id="h-1",
            adapter="generic_cli",
            started_at=datetime.now(UTC),
            pid=1234,
            extra={},
        )
        return "generic_cli", handle

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        _ = handle
        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="",
            exit_code=0,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        _ = handle


class FakeCompletionPort:
    def watch(self, *args: Any, **kwargs: Any) -> None:
        _ = (args, kwargs)

    def unwatch(self, project_id: str) -> None:
        _ = project_id

    async def wait(self, project_id: str, *, timeout_s: float) -> Any:
        _ = (project_id, timeout_s)
        return None

    def cancel_wait(self, project_id: str) -> None:
        _ = project_id


def make_test_environment(
    tmp_path: Path,
) -> tuple[RunServices, sessionmaker[Session], FakeRecoveryPorts]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'recovery_test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    bus = EventBus()
    event_log = EventLog(tmp_path / "events", get_redactor(), bus)
    fsm = FsmStore(session_factory, event_log)

    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    git = FakeGitPort(tmp_path)
    recovery_ports = FakeRecoveryPorts()

    prompts = AsyncMock()
    prompts.task_prompt = lambda *args, **kwargs: CompiledPrompt("t", "sha", 1, "v1", (), ())
    prompts.fix_prompt = lambda *args, **kwargs: CompiledPrompt("f", "sha", 1, "v1", (), ())

    preflight = AsyncMock()
    preflight.run = AsyncMock(return_value=PreflightReport(True, (), (), ()))

    verifier = AsyncMock()
    verifier.verify = AsyncMock(return_value=VerificationOutcome(True, (), (), "", 10, (), (), ()))
    verifier.full_regression = AsyncMock(return_value=VerificationOutcome(True, (), (), "", 10, (), (), ()))

    push = AsyncMock()
    push.push_after_pass = AsyncMock(return_value=PushResult(True, "success", "ok"))

    notify = AsyncMock()
    notify.notify = lambda *args: None

    memory = AsyncMock()
    maps = AsyncMock()
    forensic = AsyncMock()
    slicer = AsyncMock()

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
        new_task_id=lambda: "task-recov-1",
    )

    return services, session_factory, recovery_ports


def create_project(
    session_factory: sessionmaker[Session],
    project_id: str,
    state: RunState,
    *,
    has_module: bool = True,
    has_attempt: bool = True,
    attempt_passed: bool | None = None,
    commit_sha: str | None = None,
    code_attempts: int = 0,
) -> None:
    mod_id = f"mod-{project_id}"
    att_id = f"att-{project_id}"
    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=project_id,
            name="RecovProj",
            target_repo_path=f"/repo/{project_id}",
            base_branch="master",
            run_state=state,
            run_version=1,
            auto_pilot=True,
            current_module_id=mod_id if has_module else None,
            settings_json={},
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
                    passed=attempt_passed,
                    commit_sha=commit_sha,
                )
                session.add(att)


# =============================================================================
# 1. Parametrized State Table Coverage for all 16 RunState values
# =============================================================================

@pytest.mark.parametrize(
    ("state", "expected_new_state"),
    [
        (RunState.IDLE, None),
        (RunState.INCEPTION, RunState.PAUSED),
        (RunState.PREPARING, None),
        (RunState.DISPATCHED, RunState.BLOCKED_INFRA),
        (RunState.WORKING, RunState.BLOCKED_INFRA),
        (RunState.VERIFYING, None),
        (RunState.DIAGNOSING, None),
        (RunState.AWAITING_APPROVAL, None),
        (RunState.AWAITING_DECISION, None),
        (RunState.PAUSED, None),
        (RunState.BLOCKED_INFRA, None),
        (RunState.HALTED_MAX_ATTEMPTS, None),
        (RunState.HALTED_STALLED, None),
        (RunState.HALTED_POLICY, None),
        (RunState.COMPLETED, None),
        (RunState.ABORTED, None),
    ],
)
@pytest.mark.asyncio
async def test_reconcile_state_table_parametrized(
    tmp_path: Path,
    state: RunState,
    expected_new_state: RunState | None,
) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = f"proj_{state.value.lower()}"
    create_project(sf, pid, state)

    action = await reconcile_project(services, ports, pid)
    assert action.project_id == pid
    assert action.previous_state == state
    assert action.new_state == expected_new_state

    # Check FSM state after reconciliation
    final_state, _ = services.fsm.get_state(pid)
    expected_final = expected_new_state if expected_new_state is not None else state
    assert final_state == expected_final


# =============================================================================
# 2. WORKING with a new commit -> VERIFYING
# =============================================================================

@pytest.mark.asyncio
async def test_working_with_new_commit_transitions_to_verifying(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_work_commit"
    create_project(sf, pid, RunState.WORKING)

    # Set new commit in branch_head
    ports.branch_heads[(pid, f"gladron/mod-{pid}")] = "sha-new-commit"

    action = await reconcile_project(services, ports, pid)
    assert action.previous_state == RunState.WORKING
    assert action.new_state == RunState.VERIFYING
    assert "transitioned_to_verifying" in action.actions

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.VERIFYING


# =============================================================================
# 3. DISPATCHED with a new commit -> WORKING -> VERIFYING
# =============================================================================

@pytest.mark.asyncio
async def test_dispatched_with_new_commit_transitions_via_working(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_disp_commit"
    create_project(sf, pid, RunState.DISPATCHED)

    ports.branch_heads[(pid, f"gladron/mod-{pid}")] = "sha-dispatched-commit"

    action = await reconcile_project(services, ports, pid)
    assert action.previous_state == RunState.DISPATCHED
    assert action.new_state == RunState.VERIFYING
    assert "transitioned_to_working" in action.actions
    assert "transitioned_to_verifying" in action.actions

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.VERIFYING


# =============================================================================
# 4. WORKING without commit -> BLOCKED_INFRA with note
# =============================================================================

@pytest.mark.asyncio
async def test_working_without_commit_transitions_to_blocked_infra(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_work_no_commit"
    create_project(sf, pid, RunState.WORKING)

    # Branch head matches baseline (or is None)
    ports.branch_heads[(pid, f"gladron/mod-{pid}")] = "base-sha-1"

    action = await reconcile_project(services, ports, pid)
    assert action.previous_state == RunState.WORKING
    assert action.new_state == RunState.BLOCKED_INFRA
    assert action.note == "worker was interrupted by a restart; resume to re-dispatch the same attempt"
    assert "transitioned_to_blocked_infra" in action.actions

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.BLOCKED_INFRA


# =============================================================================
# 5. Leftover worker PID killed
# =============================================================================

@pytest.mark.asyncio
async def test_leftover_worker_pid_killed(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_kill_pids"
    create_project(sf, pid, RunState.IDLE)

    ports.proc_map[pid] = [4001, 4002]

    action = await reconcile_project(services, ports, pid)
    assert ports.killed_pids == [4001, 4002]
    assert "killed_worker_pid:4001" in action.actions
    assert "killed_worker_pid:4002" in action.actions


# =============================================================================
# 6. Orphan worktrees and quarantine dirs removed (failures reported, not raised)
# =============================================================================

@pytest.mark.asyncio
async def test_orphan_worktrees_and_quarantine_dirs_removed(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_cleanup"
    create_project(sf, pid, RunState.IDLE)

    wt1 = Path("/mock/worktree/wt1")
    qd1 = Path("/mock/quarantine/qd1")
    ports.orphan_wts = [wt1]
    ports.orphan_qdirs = [qd1]

    # Test success removal
    action = await reconcile_project(services, ports, pid)
    assert wt1 in ports.removed_wts
    assert qd1 in ports.removed_qdirs
    assert "removed_orphan_worktree:wt1" in action.actions
    assert "removed_quarantine_dir:qd1" in action.actions

    # Test failure removal without raising
    ports.fail_remove = True
    action2 = await reconcile_project(services, ports, pid)
    assert "failed_remove_worktree:wt1" in action2.actions
    assert "failed_remove_quarantine:qd1" in action2.actions


# =============================================================================
# 7. VERIFYING clears previous gate rows of the attempt
# =============================================================================

@pytest.mark.asyncio
async def test_verifying_clears_previous_gate_rows(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_verifying_gates"
    create_project(sf, pid, RunState.VERIFYING)

    att_id = f"att-{pid}"
    # Insert prior GateResult rows for att_id
    with session_scope(sf) as session:
        gr1 = models_core.GateResult(
            attempt_id=att_id,
            gate=GateId.P0,
            status=GateStatus.PASSED,
            findings_json=[],
        )
        gr2 = models_core.GateResult(
            attempt_id=att_id,
            gate=GateId.G1,
            status=GateStatus.PASSED,
            findings_json=[],
        )
        session.add_all([gr1, gr2])

    with session_scope(sf) as session:
        count_before = (
            session.query(models_core.GateResult)
            .filter(models_core.GateResult.attempt_id == att_id)
            .count()
        )
        assert count_before == 2

    action = await reconcile_project(services, ports, pid)
    assert action.previous_state == RunState.VERIFYING
    assert action.new_state is None
    assert "cleared_gate_results:2" in action.actions

    with session_scope(sf) as session:
        count_after = (
            session.query(models_core.GateResult)
            .filter(models_core.GateResult.attempt_id == att_id)
            .count()
        )
        assert count_after == 0

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.VERIFYING


# =============================================================================
# 8. PAUSED unchanged
# =============================================================================

@pytest.mark.asyncio
async def test_paused_unchanged(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_paused_unchanged"
    create_project(sf, pid, RunState.PAUSED)

    action = await reconcile_project(services, ports, pid)
    assert action.previous_state == RunState.PAUSED
    assert action.new_state is None
    assert action.note == "restarted while paused; state preserved"

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.PAUSED


# =============================================================================
# 9. INCEPTION -> PAUSED
# =============================================================================

@pytest.mark.asyncio
async def test_inception_to_paused(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_inception_paused"
    create_project(sf, pid, RunState.INCEPTION, has_module=False)

    action = await reconcile_project(services, ports, pid)
    assert action.previous_state == RunState.INCEPTION
    assert action.new_state == RunState.PAUSED
    assert action.note == "restarted during inception; resume to continue (progress is saved)"
    assert "transitioned_to_paused" in action.actions

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.PAUSED


# =============================================================================
# 10. Idempotency: running reconcile_project twice
# =============================================================================

@pytest.mark.asyncio
async def test_idempotency_running_reconcile_twice(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_idempotent"
    create_project(sf, pid, RunState.WORKING)

    ports.branch_heads[(pid, f"gladron/mod-{pid}")] = "sha-new-123"

    # First run transitions WORKING -> VERIFYING
    action1 = await reconcile_project(services, ports, pid)
    assert action1.previous_state == RunState.WORKING
    assert action1.new_state == RunState.VERIFYING

    # Second run finds project in VERIFYING, state unchanged
    action2 = await reconcile_project(services, ports, pid)
    assert action2.previous_state == RunState.VERIFYING
    assert action2.new_state is None

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.VERIFYING

    # Inspect events emitted: only 1 run_state_changed event from WORKING -> VERIFYING
    with session_scope(sf) as session:
        state_events = (
            session.query(Event)
            .filter(Event.project_id == pid, Event.type == "run_state_changed")
            .all()
        )
        assert len(state_events) == 1

        recov_events = (
            session.query(Event)
            .filter(Event.project_id == pid, Event.type == "notification")
            .all()
        )
        assert len(recov_events) == 2


# =============================================================================
# 11. One project failing does not stop reconcile_all
# =============================================================================

@pytest.mark.asyncio
async def test_reconcile_all_continues_past_failure(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    create_project(sf, "p1", RunState.IDLE)
    create_project(sf, "p3", RunState.PREPARING)
    # p2 is intentionally not created

    results = await reconcile_all(services, ports, ["p1", "p2_missing", "p3"])
    assert len(results) == 3

    assert isinstance(results[0], RecoveryAction)
    assert results[0].project_id == "p1"

    assert isinstance(results[1], Exception)

    assert isinstance(results[2], RecoveryAction)
    assert results[2].project_id == "p3"


# =============================================================================
# 12. Spool deduplication of already verified commits
# =============================================================================

@pytest.mark.asyncio
async def test_spool_dedupe_verified_commits(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_spool_dedupe"
    create_project(sf, pid, RunState.WORKING, commit_sha="sha-verified-1", attempt_passed=True)

    # Provide spool with duplicate verified commit and new commit
    ev_dup = GitEvent(project_id=pid, sha="sha-verified-1", branch=f"gladron/mod-{pid}", ts=100)
    ev_new = GitEvent(project_id=pid, sha="sha-new-work", branch=f"gladron/mod-{pid}", ts=200)
    ports.spool[pid] = [ev_dup, ev_new]

    action = await reconcile_project(services, ports, pid)
    assert "discarded_spool_event:sha-verified-1" in action.actions
    assert action.new_state == RunState.VERIFYING
    assert "transitioned_to_verifying" in action.actions


# =============================================================================
# 13. Project mid-DIAGNOSING is untouched
# =============================================================================

@pytest.mark.asyncio
async def test_mid_diagnosing_untouched(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_diag_untouched"
    create_project(sf, pid, RunState.DIAGNOSING)

    action = await reconcile_project(services, ports, pid)
    assert action.previous_state == RunState.DIAGNOSING
    assert action.new_state is None
    assert action.note == "restarted during diagnosing; state preserved"

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.DIAGNOSING


# =============================================================================
# 14. Recovery never increments code_attempts and never creates Attempt rows
# =============================================================================

@pytest.mark.asyncio
async def test_recovery_never_increments_attempts_or_creates_attempts(tmp_path: Path) -> None:
    services, sf, ports = make_test_environment(tmp_path)
    pid = "p_no_mutate_attempts"
    create_project(sf, pid, RunState.WORKING, code_attempts=2)

    with session_scope(sf) as session:
        att_count_before = session.query(models_core.Attempt).count()
        mod_before = session.query(models_core.Module).filter(models_core.Module.id == f"mod-{pid}").first()
        assert mod_before is not None
        assert mod_before.code_attempts == 2

    # Reconcile (working without commit -> BLOCKED_INFRA)
    await reconcile_project(services, ports, pid)

    with session_scope(sf) as session:
        att_count_after = session.query(models_core.Attempt).count()
        mod_after = session.query(models_core.Module).filter(models_core.Module.id == f"mod-{pid}").first()
        assert mod_after is not None
        assert mod_after.code_attempts == 2
        assert att_count_after == att_count_before
