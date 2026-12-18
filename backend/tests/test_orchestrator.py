"""Comprehensive test suite for run loop orchestrator, project runner, and triage coordination."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapResult
from app.core.config import Settings
from app.core.enums import FailureClass, GateId, GateStatus, ModuleKind, ModuleStatus, RunState, Severity
from app.core.errors import ExecError
from app.core.event_log import EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.orchestrator import Orchestrator, ProjectRunner
from app.core.ports import BranchInfo, PushResult, RunServices
from app.core.redactor import get_redactor
from app.core.types import Finding
from app.db import models_core
from app.db.base import Base
from app.db.session import session_scope
from app.git.repo import GitError
from app.llm.preflight import PreflightReport
from app.llm.prompts import CompiledPrompt
from app.memory.actor import UserActor
from app.notify.base import Notification
from app.pipeline.report import VerificationOutcome
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll, WorkerState


class FakeWorkerPort:
    def __init__(self) -> None:
        self.dispatched_tasks: list[TaskPackage] = []
        self.cancelled_handles: list[DispatchHandle] = []
        self.poll_responses: list[WorkerPoll] = []
        self.fail_at_dispatch: Exception | None = None

    async def dispatch(self, task: TaskPackage) -> tuple[str, DispatchHandle]:
        if self.fail_at_dispatch is not None:
            raise self.fail_at_dispatch
        self.dispatched_tasks.append(task)
        handle = DispatchHandle(
            handle_id=f"h-{len(self.dispatched_tasks)}",
            adapter="generic_cli",
            started_at=datetime.now(UTC),
            pid=1234,
            extra={},
        )
        return "generic_cli", handle

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        if self.poll_responses:
            return self.poll_responses.pop(0)
        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="",
            exit_code=0,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        self.cancelled_handles.append(handle)


class FakeCompletionResult:
    def __init__(self, kind: str = "signal", commit_sha: str = "commit-sha-work") -> None:
        self.kind = kind
        self.commit_sha = commit_sha


class FakeCompletionPort:
    def __init__(self) -> None:
        self.cancelled_projects: list[str] = []
        self.watched: list[tuple[Any, ...]] = []
        self.unwatched: list[str] = []
        self.results_queue: list[Any] = []
        self.wait_event: asyncio.Event = asyncio.Event()
        self.count: int = 0

    def watch(self, *args: Any, **kwargs: Any) -> None:
        self.watched.append((*args, *kwargs.values()))

    def unwatch(self, project_id: str) -> None:
        self.unwatched.append(project_id)

    async def wait(self, project_id: str, *, timeout_s: float) -> Any:
        if self.results_queue:
            return self.results_queue.pop(0)
        self.count += 1
        return FakeCompletionResult(kind="signal", commit_sha=f"commit-sha-work-{self.count}")

    def cancel_wait(self, project_id: str) -> None:
        self.cancelled_projects.append(project_id)


class FakeGitPort:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.heads: dict[str, str] = {}
        self.resets: list[tuple[str, str]] = []
        self.merges: list[tuple[str, str, str]] = []
        self.fail_merge: Exception | None = None
        self.tags: list[tuple[str, str, str]] = []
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
        return self.heads.get(branch, "head-commit-sha")

    def reset_to_checkpoint(self, project_id: str, module_id: str) -> str:
        self.resets.append((project_id, module_id))
        return "checkpoint-sha"

    def merge(
        self,
        project_id: str,
        module_id: str,
        *,
        strategy: str,
        message: str,
    ) -> str:
        if self.fail_merge is not None:
            raise self.fail_merge
        self.merges.append((project_id, module_id, message))
        return "merged-sha"

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        self.tags.append((project_id, module_id, ref))

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        return ["file1.py"]

    def hooks_ok(self, project_id: str) -> bool:
        return True

    def install_hooks(self, project_id: str) -> None:
        self.installed_hooks.append(project_id)

    def commit_brain_files(
        self,
        project_id: str,
        files: Mapping[str, str],
        message: str,
    ) -> str | None:
        return "brain-commit-sha"


class FakePromptPort:
    def __init__(self) -> None:
        self.task_prompts: list[tuple[Any, ...]] = []
        self.fix_prompts: list[tuple[Any, ...]] = []

    def task_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        preflight_notes: Any = (),
    ) -> CompiledPrompt:
        self.task_prompts.append((project_id, module_id, attempt))
        return CompiledPrompt(f"task prompt for {module_id} att {attempt}", "sha-t", 10, "v1", (), ())

    def fix_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        ladder_level: int,
        report: Any,
    ) -> CompiledPrompt:
        self.fix_prompts.append((project_id, module_id, attempt, ladder_level))
        msg = f"fix prompt for {module_id} att {attempt} lvl {ladder_level}"
        return CompiledPrompt(msg, "sha-f", 15, "v1", (), ())


class FakePreflightPort:
    async def run(self, project_id: str, module_id: str, *, prompt_tokens: int) -> PreflightReport:
        return PreflightReport(passed=True, findings=(), advisory_notes=(), checks_run=("env",))


class FakeMapPort:
    def __init__(self) -> None:
        self.refreshed_heads: list[tuple[str, str]] = []

    async def ensure_fresh(self, project_id: str, *, base_head: str) -> MapResult:
        return MapResult(
            ok=True,
            provider="builtin",
            degraded=False,
            commit=base_head,
            out_dir=None,
            summary=None,
            message="fresh",
        )

    async def refresh_after_merge(self, project_id: str, *, new_head: str) -> None:
        self.refreshed_heads.append((project_id, new_head))


class FakeVerifierPort:
    def __init__(self, session_factory: sessionmaker[Session] | None = None) -> None:
        self.verify_results: list[VerificationOutcome] = []
        self.full_regression_results: list[VerificationOutcome] = []
        self.session_factory = session_factory

    async def verify(self, request: Any) -> VerificationOutcome:
        if self.verify_results:
            outcome = self.verify_results.pop(0)
        else:
            outcome = VerificationOutcome(
                passed=True,
                gate_results=(),
                findings=(),
                fingerprint="",
                duration_ms=50,
                degraded_gates=(),
                flaky_tests=(),
                impacted_modules=(),
            )
        if self.session_factory is not None:
            with session_scope(self.session_factory) as session:
                findings_dicts = [
                    {
                        "gate": f.gate.value if hasattr(f.gate, "value") else str(f.gate),
                        "rule_id": f.rule_id,
                        "severity": (
                            f.severity.value
                            if hasattr(f.severity, "value")
                            else str(f.severity)
                        ),
                        "message": f.message,
                        "file": f.file,
                        "line": f.line,
                        "fingerprint": f.fingerprint,
                    }
                    for f in outcome.findings
                ]
                gr = models_core.GateResult(
                    attempt_id=request.attempt_id,
                    gate=GateId.P0,
                    status=GateStatus.PASSED if outcome.passed else GateStatus.FAILED,
                    duration_ms=outcome.duration_ms,
                    findings_json=findings_dicts,
                )
                session.add(gr)
        return outcome

    async def full_regression(self, project_id: str) -> VerificationOutcome:
        if self.full_regression_results:
            return self.full_regression_results.pop(0)
        return VerificationOutcome(
            passed=True,
            gate_results=(),
            findings=(),
            fingerprint="",
            duration_ms=100,
            degraded_gates=(),
            flaky_tests=(),
            impacted_modules=(),
        )


class FakePushPort:
    def __init__(self) -> None:
        self.pushed_modules: list[tuple[str, str]] = []

    async def push_after_pass(self, project_id: str, module_id: str) -> PushResult:
        self.pushed_modules.append((project_id, module_id))
        return PushResult(pushed=True, ci_status="success", message="push ok")


class FakeNotifyPort:
    def __init__(self) -> None:
        self.notifications: list[Notification] = []

    def notify(self, notification: Notification) -> None:
        self.notifications.append(notification)


class FakeMemoryPort:
    def __init__(self) -> None:
        self.mirrors: list[tuple[str, str]] = []
        self.telemetry: list[Any] = []
        self.finalized: list[Any] = []
        self.forensics: list[Any] = []

    def refresh_mirror(self, project_id: str, module_id: str) -> None:
        self.mirrors.append((project_id, module_id))

    def on_module_end(self, project_id: str, module_id: str) -> list[str]:
        return []

    def record_attempt_telemetry(self, *args: Any, **kwargs: Any) -> None:
        self.telemetry.append((args, kwargs))

    def finalize_telemetry(self, *args: Any, **kwargs: Any) -> None:
        self.finalized.append((args, kwargs))

    def create_adr_draft(self, *args: Any, **kwargs: Any) -> str:
        return "ADR-001"

    def freeze_contract(self, *args: Any, **kwargs: Any) -> int:
        return 1

    def promote_red_team(self, *args: Any, **kwargs: Any) -> int:
        return 0

    def save_forensic(self, *args: Any, **kwargs: Any) -> None:
        self.forensics.append((args, kwargs))

    def load_lessons(self, project_id: str, module_order: int) -> list[Any]:
        return []


class FakeHaltReporter:
    def __init__(self) -> None:
        self.written: list[tuple[str, str, str]] = []

    async def write(self, project_id: str, module_id: str, reason: str) -> str:
        self.written.append((project_id, module_id, reason))
        return f"halt-reports/{project_id}-{reason}.md"


async def instant_sleep(d: float) -> None:
    await asyncio.sleep(0.0)


def make_test_environment(
    tmp_path: Path,
    settings: Settings | None = None,
    sleep: Any = None,
) -> tuple[RunServices, sessionmaker[Session], FakeHaltReporter]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'orchestrator_test.db'}",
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
    prompts = FakePromptPort()
    preflight = FakePreflightPort()
    verifier = FakeVerifierPort(session_factory)
    push = FakePushPort()
    notify = FakeNotifyPort()
    memory = FakeMemoryPort()
    halt_reporter = FakeHaltReporter()

    maps = FakeMapPort()

    forensic = AsyncMock()
    slicer = AsyncMock()
    slicer.propose = AsyncMock(return_value=None)

    cfg = settings or Settings()
    slp = sleep if sleep is not None else instant_sleep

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
        sleep=slp,
        new_task_id=lambda: "test-task-1",
    )

    return services, session_factory, halt_reporter


def create_project_and_modules(
    session_factory: sessionmaker[Session],
    project_id: str,
    module_count: int = 2,
    auto_pilot: bool = False,
) -> None:
    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=project_id,
            name="TestProject",
            target_repo_path=f"/repo/{project_id}",
            base_branch="master",
            run_state=RunState.IDLE,
            run_version=1,
            auto_pilot=auto_pilot,
            settings_json={},
        )
        session.add(proj)

        for i in range(1, module_count + 1):
            mod = models_core.Module(
                id=f"mod-{i}",
                project_id=project_id,
                order_index=i,
                title=f"Module {i}",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.PENDING if i > 1 else ModuleStatus.READY,
            )
            session.add(mod)
            if i > 1:
                dep = models_core.ModuleDependency(
                    module_id=f"mod-{i}",
                    depends_on_module_id=f"mod-{i-1}",
                )
                session.add(dep)


# =============================================================================
# 1. Pass cycle for 2-module plan with auto_pilot=False
# =============================================================================

@pytest.mark.asyncio
async def test_pass_cycle_2_modules_auto_pilot_false_await_approval_and_completion(tmp_path: Path) -> None:
    """Pass cycle: module 1 passes -> AWAITING_APPROVAL; user approves -> module 2 -> COMPLETED."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p1"
    create_project_and_modules(sf, pid, module_count=2, auto_pilot=False)

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()
    user = UserActor(name="operator", channel="cli")

    # Start loop
    runner.start_loop()
    await asyncio.sleep(0.01)

    # User starts the project from IDLE -> PREPARING
    res = commander.start(pid, user=user)
    assert res.ok
    assert res.state == RunState.PREPARING

    # Allow loop to prepare, dispatch, work, and verify module 1
    # Since auto_pilot=False, handle_pass stops at AWAITING_APPROVAL
    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.AWAITING_APPROVAL:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.AWAITING_APPROVAL

    # Check Module 1 is PASSED
    with session_scope(sf) as session:
        m1 = session.query(models_core.Module).filter(models_core.Module.id == "mod-1").first()
        assert m1 is not None and m1.status == ModuleStatus.PASSED

    # User approves Module 1
    app_res = commander.approve(pid, user=user)
    assert app_res.ok

    # Allow loop to advance: module 2 prepares, works, verifies, and stops at AWAITING_APPROVAL
    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.AWAITING_APPROVAL:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.AWAITING_APPROVAL

    # User approves Module 2 -> final regression runs -> COMPLETED
    app_res2 = commander.approve(pid, user=user)
    assert app_res2.ok

    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.COMPLETED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.COMPLETED

    # Check Module 2 is PASSED
    with session_scope(sf) as session:
        m2 = session.query(models_core.Module).filter(models_core.Module.id == "mod-2").first()
        assert m2 is not None and m2.status == ModuleStatus.PASSED

    await runner.stop_loop()


# =============================================================================
# 2. Auto-pilot with cap 1 stops after one automatic advance
# =============================================================================

@pytest.mark.asyncio
async def test_auto_pilot_cap_1_stops_after_one_advance(tmp_path: Path) -> None:
    """Auto-pilot with max 1 module auto-advances module 1, but stops at module 2."""
    # Set auto_pilot_max_modules = 1
    settings = Settings(auto_pilot_max_modules=1)
    services, sf, halt_reporter = make_test_environment(tmp_path, settings=settings)
    pid = "p_auto"
    create_project_and_modules(sf, pid, module_count=3, auto_pilot=True)

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()
    user = UserActor(name="operator", channel="cli")

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=user)

    # Module 1 auto-passes, auto-pilot advances to Module 2 (session_auto_pilot_runs becomes 1)
    # Then Module 2 passes, but session_auto_pilot_runs (1) is not < 1, so stops at AWAITING_APPROVAL!
    for _ in range(60):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.AWAITING_APPROVAL:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.AWAITING_APPROVAL
    assert runner.session_auto_pilot_runs >= 1

    await runner.stop_loop()


# =============================================================================
# 3. Failure then success on attempt 2 (ladder level 2 prompt used)
# =============================================================================

@pytest.mark.asyncio
async def test_failure_then_success_on_attempt_2(tmp_path: Path) -> None:
    """Attempt 1 fails verification -> DIAGNOSING -> retry at ladder level 2 -> passes."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_retry"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    # Script verifier: attempt 1 fails, attempt 2 passes
    fake_finding = Finding(
        gate=GateId.P0,
        rule_id="RULE_SYNTAX",
        severity=Severity.HIGH,
        message="syntax error",
        file="file1.py",
        line=10,
        fingerprint="fp12345678",
    )
    outcome_fail = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(fake_finding,),
        fingerprint="fp12345678",
        duration_ms=20,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    outcome_pass = VerificationOutcome(
        passed=True,
        gate_results=(),
        findings=(),
        fingerprint="",
        duration_ms=20,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    verifier_mock = services.verifier
    assert isinstance(verifier_mock, FakeVerifierPort)
    verifier_mock.verify_results = [outcome_fail, outcome_pass]

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=UserActor(name="operator", channel="cli"))

    for _ in range(60):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.COMPLETED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.COMPLETED

    # Check prompt port was called with fix prompt at ladder level 2
    prompt_mock = services.prompts
    assert isinstance(prompt_mock, FakePromptPort)
    assert len(prompt_mock.fix_prompts) == 1
    _, _, att_num, lvl = prompt_mock.fix_prompts[0]
    assert att_num == 2
    assert lvl == 2

    await runner.stop_loop()


# =============================================================================
# 4. Five failures -> HALTED_MAX_ATTEMPTS with report call and urgent notification
# =============================================================================

@pytest.mark.asyncio
async def test_five_failures_halts_max_attempts(tmp_path: Path) -> None:
    """Five consecutive failures trigger circuit breaker HALTED_MAX_ATTEMPTS."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_max_fail"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    fake_finding = Finding(
        gate=GateId.P0,
        rule_id="BUG",
        severity=Severity.HIGH,
        message="broken",
        file="file1.py",
        line=1,
        fingerprint="fp_fail_123456",
    )
    fail_outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(fake_finding,),
        fingerprint="fp_fail_123456",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    verifier_mock = services.verifier
    assert isinstance(verifier_mock, FakeVerifierPort)
    # Provide 5 failed outcomes
    verifier_mock.verify_results = [fail_outcome] * 5

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=UserActor(name="operator", channel="cli"))

    for _ in range(80):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.HALTED_MAX_ATTEMPTS:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.HALTED_MAX_ATTEMPTS

    # Verify halt reporter was called with reason "max_attempts"
    assert len(halt_reporter.written) == 1
    assert halt_reporter.written[0][2] == "max_attempts"

    # Verify urgent notification was sent
    notify_mock = services.notify
    assert isinstance(notify_mock, FakeNotifyPort)
    assert any(n.kind == "halted" and n.urgent for n in notify_mock.notifications)

    await runner.stop_loop()


# =============================================================================
# 5. Infra failure -> BLOCKED_INFRA and resume continues same attempt
# =============================================================================

@pytest.mark.asyncio
async def test_infra_failure_blocked_infra_and_resume_same_attempt(tmp_path: Path) -> None:
    """Worker infrastructure failure leads to BLOCKED_INFRA; resume preserves attempt number."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_infra"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    worker_mock = services.worker
    assert isinstance(worker_mock, FakeWorkerPort)
    # Simulate infrastructure crash
    worker_mock.fail_at_dispatch = ExecError("connection refused", details={"failure_class": "INFRA"})

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()
    user = UserActor(name="operator", channel="cli")

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=user)

    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.BLOCKED_INFRA:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.BLOCKED_INFRA

    # Verify halt reporter called with "infra"
    assert any(w[2] == "infra" for w in halt_reporter.written)

    # Check attempts left: code_attempts was NOT incremented on module
    with session_scope(sf) as session:
        m = session.query(models_core.Module).filter(models_core.Module.id == "mod-1").first()
        assert m is not None
        assert m.code_attempts == 0

    # Fix worker infrastructure
    worker_mock.fail_at_dispatch = None

    # Resume
    res = commander.resume(pid, user=user)
    assert res.ok

    # Allow to complete
    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.COMPLETED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.COMPLETED

    await runner.stop_loop()


# =============================================================================
# 6. Quota pause with resume_at and auto-resume
# =============================================================================

@pytest.mark.asyncio
async def test_quota_pause_and_auto_resume(tmp_path: Path) -> None:
    """Quota pause waits for resume_at and auto-resumes after sleep."""
    slept_durations: list[float] = []

    async def fake_sleep(d: float) -> None:
        slept_durations.append(d)
        await asyncio.sleep(0.001)

    services, sf, halt_reporter = make_test_environment(tmp_path, sleep=fake_sleep)
    pid = "p_quota"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    worker_mock = services.worker
    assert isinstance(worker_mock, FakeWorkerPort)
    worker_mock.fail_at_dispatch = ExecError(
        "rate limit exceeded",
        details={"failure_class": FailureClass.QUOTA.value, "retry_after_s": 0.05},
    )

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=UserActor(name="operator", channel="cli"))

    # Will hit quota and transition to PAUSED
    for _ in range(40):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.PAUSED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.PAUSED

    # Fix worker so next attempt succeeds
    worker_mock.fail_at_dispatch = None

    # Wait for auto-resume
    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.COMPLETED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.COMPLETED
    assert len(slept_durations) >= 1

    await runner.stop_loop()


# =============================================================================
# 7. Stall -> HALTED_STALLED
# =============================================================================

@pytest.mark.asyncio
async def test_stall_leads_to_halted_stalled(tmp_path: Path) -> None:
    """Stalled worker signals lead to HALTED_STALLED state and report."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_stall"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    completion_mock = services.completion
    assert isinstance(completion_mock, FakeCompletionPort)
    # 2 consecutive stalls in run_work triggers outcome "stalled"
    completion_mock.results_queue = [
        FakeCompletionResult(kind="stalled"),
        FakeCompletionResult(kind="stalled"),
    ]

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=UserActor(name="operator", channel="cli"))

    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.HALTED_STALLED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.HALTED_STALLED
    assert any(w[2] == "stalled" for w in halt_reporter.written)

    await runner.stop_loop()


# =============================================================================
# 8. Policy tamper streak -> HALTED_POLICY
# =============================================================================

@pytest.mark.asyncio
async def test_policy_tamper_streak_halted_policy(tmp_path: Path) -> None:
    """Tampering rule violation triggers HALTED_POLICY."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_policy"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    tamper_finding = Finding(
        gate=GateId.P0,
        rule_id="G0_PROTECTED_PATH",
        severity=Severity.CRITICAL,
        message="tampered protected config",
        file="gladron.yaml",
        line=1,
        fingerprint="fp_tamper_12345",
    )
    tamper_outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(tamper_finding,),
        fingerprint="fp_tamper_12345",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    verifier_mock = services.verifier
    assert isinstance(verifier_mock, FakeVerifierPort)
    verifier_mock.verify_results = [tamper_outcome, tamper_outcome, tamper_outcome]

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=UserActor(name="operator", channel="cli"))

    for _ in range(70):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.HALTED_POLICY:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.HALTED_POLICY
    assert any(w[2] == "policy" for w in halt_reporter.written)

    await runner.stop_loop()


# =============================================================================
# 9. Merge conflict -> AWAITING_DECISION
# =============================================================================

@pytest.mark.asyncio
async def test_merge_conflict_awaiting_decision(tmp_path: Path) -> None:
    """Git merge error during handle_pass halts at AWAITING_DECISION."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_conflict"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    git_mock = services.git
    assert isinstance(git_mock, FakeGitPort)
    git_mock.fail_merge = GitError("merge conflict detected")

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=UserActor(name="operator", channel="cli"))

    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.AWAITING_DECISION:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.AWAITING_DECISION

    await runner.stop_loop()


# =============================================================================
# 10. Unexpected handler exception -> PAUSED with internal error
# =============================================================================

@pytest.mark.asyncio
async def test_unexpected_handler_exception_paused(tmp_path: Path) -> None:
    """Unexpected exception in handler moves project to PAUSED and records internal error."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_exc"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    # Intentionally corrupt select_next_module by pointing git.prepare_branch to raise RuntimeError
    git_mock = services.git
    assert isinstance(git_mock, FakeGitPort)
    git_mock.prepare_branch = lambda *args: (_ for _ in ()).throw(RuntimeError("disk unreadable"))  # type: ignore[method-assign]  # type check workaround

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=UserActor(name="operator", channel="cli"))

    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.PAUSED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.PAUSED

    with session_scope(sf) as session:
        proj = session.query(models_core.Project).filter(models_core.Project.id == pid).first()
        assert proj is not None
        assert proj.settings_json.get("pause", {}).get("reason") == "internal error"
        assert proj.settings_json.get("pause", {}).get("detail") == "RuntimeError"

    await runner.stop_loop()


# =============================================================================
# 11. Single runner per project and idempotent start_loop
# =============================================================================

@pytest.mark.asyncio
async def test_single_runner_per_project_and_idempotent_start(tmp_path: Path) -> None:
    """Orchestrator creates one runner per project and start_loop is idempotent."""
    services, _sf, halt_reporter = make_test_environment(tmp_path)
    orchestrator = Orchestrator(services, halt_reporter)

    r1 = orchestrator.runner("proj_1")
    r2 = orchestrator.runner("proj_1")
    assert r1 is r2

    r1.start_loop()
    t1 = r1._task
    assert t1 is not None

    r1.start_loop()
    assert r1._task is t1

    await r1.stop_loop()


# =============================================================================
# 12. Abort during WORKING cancels worker and ends in ABORTED
# =============================================================================

@pytest.mark.asyncio
async def test_abort_during_working(tmp_path: Path) -> None:
    """Abort cancels active worker and leaves project in ABORTED."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_abort"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    # Make completion wait block indefinitely until cancelled
    completion_mock = services.completion
    assert isinstance(completion_mock, FakeCompletionPort)

    async def hanging_wait(project_id: str, *, timeout_s: float) -> Any:
        try:
            await asyncio.sleep(100.0)
        except asyncio.CancelledError:
            return FakeCompletionResult(kind="cancelled")
        return FakeCompletionResult(kind="signal")

    completion_mock.wait = hanging_wait  # type: ignore[method-assign]  # type check workaround

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()
    user = UserActor(name="operator", channel="cli")

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=user)

    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.WORKING:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.WORKING

    # Abort
    res = commander.abort(pid, user=user)
    assert res.ok
    assert res.state == RunState.ABORTED

    # Allow worker to cancel
    await asyncio.sleep(0.05)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.ABORTED
    assert pid in completion_mock.cancelled_projects

    await runner.stop_loop()


# =============================================================================
# 13. Emergency pause while waiting for completion
# =============================================================================

@pytest.mark.asyncio
async def test_emergency_pause_during_working(tmp_path: Path) -> None:
    """Emergency pause while waiting for completion safely halts project in PAUSED."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_pause"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    completion_mock = services.completion
    assert isinstance(completion_mock, FakeCompletionPort)

    async def hanging_wait(project_id: str, *, timeout_s: float) -> Any:
        try:
            await asyncio.sleep(100.0)
        except asyncio.CancelledError:
            return FakeCompletionResult(kind="cancelled")
        return FakeCompletionResult(kind="signal")

    completion_mock.wait = hanging_wait  # type: ignore[method-assign]  # type check workaround

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)
    commander = orchestrator.commander()
    user = UserActor(name="operator", channel="cli")

    runner.start_loop()
    await asyncio.sleep(0.01)

    commander.start(pid, user=user)

    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.WORKING:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.WORKING

    # Pause
    res = commander.pause(pid, user=user)
    assert res.ok
    assert res.state == RunState.PAUSED

    await asyncio.sleep(0.05)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.PAUSED

    await runner.stop_loop()


# =============================================================================
# 14. Manual fix continue fast path
# =============================================================================

@pytest.mark.asyncio
async def test_manual_fix_continue_fast_path(tmp_path: Path) -> None:
    """Manual fix commit at PREPARING fast-paths through DISPATCHED->WORKING->VERIFYING."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_manual"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=True)

    # Set manual_commit flag in settings_json and move to PREPARING
    with session_scope(sf) as session:
        proj = session.query(models_core.Project).filter(models_core.Project.id == pid).first()
        assert proj is not None
        proj.settings_json = {"manual_commit": "manual_sha_123456789012345678901234567890"}
        proj.run_state = RunState.PREPARING

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)

    runner.start_loop()
    runner.wake()

    # The fast path executes and completes verification
    for _ in range(50):
        st, _ = services.fsm.get_state(pid)
        if st == RunState.COMPLETED:
            break
        await asyncio.sleep(0.02)

    st, _ = services.fsm.get_state(pid)
    assert st == RunState.COMPLETED

    # Verify manual_commit flag was cleared
    with session_scope(sf) as session:
        proj = session.query(models_core.Project).filter(models_core.Project.id == pid).first()
        assert proj is not None
        assert "manual_commit" not in proj.settings_json

    await runner.stop_loop()


# =============================================================================
# 15. The loop never spins (wake_event blocks without hot loop)
# =============================================================================

@pytest.mark.asyncio
async def test_loop_never_spins(tmp_path: Path) -> None:
    """Runner in a waiting state does not loop hot when wake_event is not set."""
    services, sf, halt_reporter = make_test_environment(tmp_path)
    pid = "p_spin"
    create_project_and_modules(sf, pid, module_count=1, auto_pilot=False)

    orchestrator = Orchestrator(services, halt_reporter)
    runner = orchestrator.runner(pid)

    call_count = 0
    orig_handle_wait = runner._handle_wait

    async def counting_wait() -> None:
        nonlocal call_count
        call_count += 1
        await orig_handle_wait()

    runner._handle_wait = counting_wait  # type: ignore[method-assign]  # type check workaround

    runner.start_loop()
    # Let it run for 50ms while in IDLE state without any wake
    await asyncio.sleep(0.05)

    assert call_count == 1  # exactly 1 invocation, then blocked on wake_event

    await runner.stop_loop()


# =============================================================================
# 16. State table covers every RunState
# =============================================================================

def test_state_table_covers_every_run_state(tmp_path: Path) -> None:
    """ProjectRunner.HANDLERS and instance HANDLERS cover all 16 RunState values."""
    services, _sf, halt_reporter = make_test_environment(tmp_path)
    runner = ProjectRunner(services, "p_table", halt_reporter=halt_reporter)

    expected_states = set(RunState)
    assert set(ProjectRunner.HANDLERS.keys()) == expected_states
    assert set(runner.HANDLERS.keys()) == expected_states
    assert len(expected_states) == 16
