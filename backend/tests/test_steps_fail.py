"""Tests for failure phase orchestration, retry ladder progression, and diagnostics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.enums import FailureClass, GateId, ModuleKind, ModuleStatus, Severity
from app.core.event_log import EventBus, EventLog
from app.core.ports import (
    BranchInfo,
    RunServices,
)
from app.core.redactor import Redactor
from app.core.steps_fail import plan_after_failure
from app.core.types import Finding
from app.db import models_core
from app.db.base import Base
from app.git.repo import GitError
from app.llm.forensic import Evidence, ForensicAnalysis, ForensicLite, VerifiedForensic
from app.llm.plan import PlanModule
from app.llm.prompts import CompiledPrompt, FixReport, Lesson
from app.llm.slicer import SliceProposal
from app.notify.base import Notification
from app.pipeline.report import VerificationOutcome


class FakePromptPort:
    def __init__(self) -> None:
        self.fix_calls: list[dict[str, Any]] = []

    def task_prompt(self, *args: Any, **kwargs: Any) -> CompiledPrompt:
        return CompiledPrompt(
            text="task prompt",
            sha256="task-sha",
            tokens=100,
            template_version="v1",
            sections=(),
            truncated_sections=(),
        )

    def fix_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        ladder_level: int,
        report: FixReport,
    ) -> CompiledPrompt:
        self.fix_calls.append(
            {
                "project_id": project_id,
                "module_id": module_id,
                "attempt": attempt,
                "ladder_level": ladder_level,
                "report": report,
            }
        )
        return CompiledPrompt(
            text=f"fix prompt attempt {attempt} level {ladder_level}",
            sha256=f"sha-{attempt}-{ladder_level}",
            tokens=200,
            template_version="v1",
            sections=(),
            truncated_sections=(),
        )


class FakeGitPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.reset_error: Exception | None = None
        self.resets: list[tuple[str, str]] = []

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        return BranchInfo(
            branch=f"gladron/mod-{module_id}",
            worktree=Path(f"worktree/{module_id}"),
            checkpoint_tag=f"gladron/checkpoint-{module_id}",
            base_sha="base-sha-1234",
        )

    def head_of(self, project_id: str, branch: str) -> str:
        return "head-sha-5678"

    def reset_to_checkpoint(self, project_id: str, module_id: str) -> str:
        self.call_log.append("git.reset_to_checkpoint")
        self.resets.append((project_id, module_id))
        if self.reset_error is not None:
            raise self.reset_error
        return "checkpoint-sha-4321"

    def merge(self, project_id: str, module_id: str, *, strategy: str, message: str) -> str:
        return "merged-sha"

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        return None

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        return []

    def hooks_ok(self, project_id: str) -> bool:
        return True

    def install_hooks(self, project_id: str) -> None:
        return None

    def commit_brain_files(
        self, project_id: str, files: Mapping[str, str], message: str
    ) -> str | None:
        return None


class FakeMemoryPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.saved_forensics: list[tuple[str, int, int, Any]] = []
        self.finalized_telemetry: list[dict[str, Any]] = []
        self.recorded_telemetry: list[dict[str, Any]] = []
        self.mock_loaded_lessons: list[Lesson] = []

    def refresh_mirror(self, project_id: str, module_id: str) -> None:
        return None

    def on_module_end(self, project_id: str, module_id: str) -> list[str]:
        return []

    def record_attempt_telemetry(
        self,
        project_id: str,
        module_id: str,
        attempt_number: int,
        *,
        template_version: str,
        ladder_level: int,
        sections: Mapping[str, int],
        adapter: str | None,
    ) -> None:
        self.call_log.append("memory.record_attempt_telemetry")
        self.recorded_telemetry.append(
            {
                "project_id": project_id,
                "module_id": module_id,
                "attempt_number": attempt_number,
                "ladder_level": ladder_level,
            }
        )

    def finalize_telemetry(
        self,
        project_id: str,
        module_id: str,
        *,
        passed: bool,
        attempts_to_pass: int | None,
    ) -> None:
        self.call_log.append("memory.finalize_telemetry")
        self.finalized_telemetry.append(
            {
                "project_id": project_id,
                "module_id": module_id,
                "passed": passed,
                "attempts_to_pass": attempts_to_pass,
            }
        )

    def create_adr_draft(self, *args: Any, **kwargs: Any) -> str:
        return "ADR-001"

    def freeze_contract(self, project_id: str, module_id: str, repo: Path) -> int:
        return 1

    def promote_red_team(self, *args: Any, **kwargs: Any) -> int:
        return 0

    def save_forensic(
        self,
        project_id: str,
        module_order: int,
        attempt: int,
        forensic: VerifiedForensic | ForensicLite,
    ) -> None:
        self.call_log.append("memory.save_forensic")
        self.saved_forensics.append((project_id, module_order, attempt, forensic))

    def load_lessons(self, project_id: str, module_order: int) -> list[Lesson]:
        self.call_log.append("memory.load_lessons")
        return list(self.mock_loaded_lessons)


class FakeForensicPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.analyzed_result: VerifiedForensic | None = None
        self.analyze_calls: list[dict[str, Any]] = []

    async def analyze(
        self,
        project_id: str,
        module_id: str,
        *,
        repo: Path,
        findings_markdown: str,
        test_output_tail: str,
        previous_failed: Sequence[str],
    ) -> VerifiedForensic | None:
        self.call_log.append("forensic.analyze")
        self.analyze_calls.append(
            {
                "project_id": project_id,
                "module_id": module_id,
                "findings_markdown": findings_markdown,
                "test_output_tail": test_output_tail,
                "previous_failed": list(previous_failed),
            }
        )
        return self.analyzed_result


class FakeSlicePort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.proposal: SliceProposal | None = None
        self.applied: list[SliceProposal] = []

    async def propose(
        self,
        project_id: str,
        module_id: str,
        reason: str,
    ) -> SliceProposal | None:
        self.call_log.append("slicer.propose")
        return self.proposal

    def apply(
        self,
        project_id: str,
        proposal: SliceProposal,
        *,
        auto: bool,
    ) -> list[str]:
        self.call_log.append("slicer.apply")
        self.applied.append(proposal)
        return ["child-1", "child-2"]


class FakeNotifyPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.notifications: list[Notification] = []

    def notify(self, notification: Notification) -> None:
        self.call_log.append("notify.notify")
        self.notifications.append(notification)


def build_test_environment(
    tmp_path: Path,
    call_log: list[str],
    *,
    auto_slice: bool = False,
) -> tuple[
    RunServices,
    sessionmaker[Session],
    FakePromptPort,
    FakeGitPort,
    FakeMemoryPort,
    FakeForensicPort,
    FakeSlicePort,
    FakeNotifyPort,
]:
    """Create in-memory SQLite DB and test RunServices container."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    prompts = FakePromptPort()
    git = FakeGitPort(call_log)
    memory = FakeMemoryPort(call_log)
    forensic = FakeForensicPort(call_log)
    slicer = FakeSlicePort(call_log)
    notify = FakeNotifyPort(call_log)

    event_dir = tmp_path / "events"
    event_log = EventLog(event_dir, Redactor(), EventBus())

    settings = Settings(
        auto_slice=auto_slice,
    )

    services = RunServices(
        session_factory=session_factory,
        fsm=None,  # type: ignore[arg-type]  # type check workaround
        event_log=event_log,
        settings_for=lambda _: settings,
        prompts=prompts,
        preflight=None,  # type: ignore[arg-type]  # type check workaround
        git=git,
        worker=None,  # type: ignore[arg-type]  # type check workaround
        completion=None,  # type: ignore[arg-type]  # type check workaround
        verifier=None,  # type: ignore[arg-type]  # type check workaround
        maps=None,  # type: ignore[arg-type]  # type check workaround
        memory=memory,
        forensic=forensic,
        slicer=slicer,
        notify=notify,
        push=None,  # type: ignore[arg-type]  # type check workaround
        clock=lambda: datetime.now(UTC),
        sleep=None,  # type: ignore[arg-type]  # type check workaround
        new_task_id=lambda: "task-1",
    )

    return services, session_factory, prompts, git, memory, forensic, slicer, notify


def make_test_branch(tmp_path: Path, module_id: str) -> BranchInfo:
    worktree = tmp_path / f"worktree_{module_id}"
    worktree.mkdir(parents=True, exist_ok=True)
    return BranchInfo(
        branch=f"gladron/mod-{module_id}",
        worktree=worktree,
        checkpoint_tag=f"gladron/checkpoint-{module_id}",
        base_sha="base-1234",
    )


@pytest.mark.anyio
async def test_counter_increments_and_halt_at_five(tmp_path: Path) -> None:
    """Verify counter reaches 5, triggers halt, finalizes telemetry, and emits no prompt."""
    call_log: list[str] = []
    services, session_factory, _, _, memory, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=4,
        )
        att = models_core.Attempt(id="att-5", module_id="m1", number=5, ladder_level=4)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    f1 = Finding(
        gate=GateId.G2,
        severity=Severity.HIGH,
        rule_id="TEST_ASSERTION_ERROR",
        message="Assertion failed",
        fingerprint="fp-fail-5",
    )
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(f1,),
        fingerprint="fp-fail-5",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    plan = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-5",
        outcome,
        branch=branch,
    )

    assert plan.kind == "halt_max_attempts"
    assert plan.code_attempts == 5
    assert plan.prompt is None
    assert plan.slice_proposed is False

    # Check Module status in DB updated to HALTED
    with session_factory() as s:
        m_db = s.query(models_core.Module).filter(models_core.Module.id == "m1").one()
        assert m_db.status == ModuleStatus.HALTED
        assert m_db.code_attempts == 5

    # Check telemetry was finalized with passed=False
    assert len(memory.finalized_telemetry) == 1
    assert memory.finalized_telemetry[0]["passed"] is False
    assert memory.finalized_telemetry[0]["module_id"] == "m1"


@pytest.mark.anyio
async def test_level_matrix_attempts_two_to_five(tmp_path: Path) -> None:
    """Verify code_attempts progression through ladder levels 2, 3, 4, and 5."""
    for attempt_idx, expected_level in [(1, 2), (2, 3), (3, 4), (4, 5)]:
        call_log: list[str] = []
        services, session_factory, prompts, _, _, _, _, _ = build_test_environment(
            tmp_path, call_log
        )

        with session_factory() as s:
            proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
            mod = models_core.Module(
                id="m1",
                project_id="p1",
                order_index=1,
                title="M1",
                status=ModuleStatus.IN_PROGRESS,
                code_attempts=attempt_idx - 1,
            )
            att = models_core.Attempt(
                id=f"att-{attempt_idx}",
                module_id="m1",
                number=attempt_idx,
                ladder_level=1,
            )
            s.add_all([proj, mod, att])
            s.commit()

        branch = make_test_branch(tmp_path, "m1")
        outcome = VerificationOutcome(
            passed=False,
            gate_results=(),
            findings=(),
            fingerprint=f"fp-diff-{attempt_idx}",
            duration_ms=10,
            degraded_gates=(),
            flaky_tests=(),
            impacted_modules=(),
        )

        plan = await plan_after_failure(
            services,
            "p1",
            "m1",
            f"att-{attempt_idx}",
            outcome,
            branch=branch,
        )

        assert plan.kind == "retry"
        assert plan.ladder_level == expected_level
        assert plan.code_attempts == attempt_idx
        assert prompts.fix_calls[-1]["ladder_level"] == expected_level


@pytest.mark.anyio
async def test_repeated_fingerprint_bumps_level(tmp_path: Path) -> None:
    """Verify that 3 consecutive identical failure fingerprints bump the ladder level."""
    call_log: list[str] = []
    services, session_factory, prompts, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=2,
        )
        att1 = models_core.Attempt(
            id="att-1",
            module_id="m1",
            number=1,
            ladder_level=1,
            passed=False,
            finished_at=datetime.now(UTC),
            failure_fingerprint="fp-identical",
        )
        att2 = models_core.Attempt(
            id="att-2",
            module_id="m1",
            number=2,
            ladder_level=2,
            passed=False,
            finished_at=datetime.now(UTC),
            failure_fingerprint="fp-identical",
        )
        att3 = models_core.Attempt(
            id="att-3",
            module_id="m1",
            number=3,
            ladder_level=3,
        )
        s.add_all([proj, mod, att1, att2, att3])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(),
        fingerprint="fp-identical",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    plan = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-3",
        outcome,
        branch=branch,
    )

    # Normal code_attempts 3 -> base level 4; bumped by repeats >= 3 -> level 5
    assert plan.ladder_level == 5
    assert prompts.fix_calls[-1]["ladder_level"] == 5


@pytest.mark.anyio
async def test_forced_level_and_first_after_resume(tmp_path: Path) -> None:
    """Verify forced_level overrides calculation and first_after_resume defaults to level 3."""
    call_log: list[str] = []
    services, session_factory, _, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=0,
        )
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(),
        fingerprint="fp-1",
        duration_ms=1,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    # 1. Forced level 4
    plan_forced = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch=branch,
        forced_level=4,
    )
    assert plan_forced.ladder_level == 4

    # 2. First after resume -> level 3
    with session_factory() as s:
        mod2 = models_core.Module(
            id="m2",
            project_id="p1",
            order_index=2,
            title="M2",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=0,
        )
        att2 = models_core.Attempt(id="att-resume-1", module_id="m2", number=1, ladder_level=1)
        s.add_all([mod2, att2])
        s.commit()

    branch2 = make_test_branch(tmp_path, "m2")
    plan_resume = await plan_after_failure(
        services,
        "p1",
        "m2",
        "att-resume-1",
        outcome,
        branch=branch2,
        first_after_resume=True,
    )
    assert plan_resume.ladder_level == 3


@pytest.mark.anyio
async def test_level_three_forensic_port_and_fallback(tmp_path: Path) -> None:
    """Verify level 3 calls the forensic port, persists results, and falls back to lite if None."""
    call_log: list[str] = []
    services, session_factory, _, _, memory, forensic, _, _ = build_test_environment(
        tmp_path, call_log
    )

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=1,  # next will be attempt 2 -> level 3
        )
        att = models_core.Attempt(id="att-2", module_id="m1", number=2, ladder_level=2)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    f1 = Finding(
        gate=GateId.G2,
        severity=Severity.HIGH,
        rule_id="PYTEST_FAILURE",
        message="Login route failed with 401",
        fingerprint="fp-login-401",
    )
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(f1,),
        fingerprint="fp-login-401",
        duration_ms=20,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    # 1. Forensic port returns a verified forensic analysis
    analysis = ForensicAnalysis(
        symptom="Login route returned 401 Unauthorized",
        causal_chain=[
            "Request client sent no header",
            "Auth middleware checked for bearer token",
            "Bearer token missing in headers dict",
            "Middleware rejected unauthenticated call",
            "Endpoint returned 401 response",
        ],
        root_cause="Missing Authorization header in request client",
        evidence=[
            Evidence(file="tests/test_auth.py", line=12, snippet="assert res.status == 200")
        ],
        fix_directive="Inject bearer token in request headers",
        do_not=["Do not disable auth middleware"],
    )
    verified = VerifiedForensic(
        analysis=analysis,
        dropped_evidence=0,
    )
    forensic.analyzed_result = verified

    plan1 = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-2",
        outcome,
        branch=branch,
    )
    assert plan1.ladder_level == 3
    assert "forensic.analyze" in call_log
    assert memory.saved_forensics[-1][3] == verified

    # 2. Forensic port returns None -> falls back to ForensicLite
    forensic.analyzed_result = None
    with session_factory() as s:
        mod2 = models_core.Module(
            id="m2",
            project_id="p1",
            order_index=2,
            title="M2",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=1,
        )
        att_fb = models_core.Attempt(id="att-fb-1", module_id="m2", number=1, ladder_level=2)
        s.add_all([mod2, att_fb])
        s.commit()

    branch2 = make_test_branch(tmp_path, "m2")
    plan2 = await plan_after_failure(
        services,
        "p1",
        "m2",
        "att-fb-1",
        outcome,
        branch=branch2,
        forced_level=3,
    )
    assert plan2.ladder_level == 3
    saved = memory.saved_forensics[-1][3]
    assert isinstance(saved, ForensicLite)
    assert saved.kind == "TEST"


@pytest.mark.anyio
async def test_level_four_resets_branch_and_includes_lessons(tmp_path: Path) -> None:
    """Verify level 4 executes git checkpoint reset after prompt compilation and includes lessons."""
    call_log: list[str] = []
    services, session_factory, prompts, git, memory, _, _, _ = build_test_environment(
        tmp_path, call_log
    )

    memory.mock_loaded_lessons = [Lesson(attempt=1, text="Avoid circular import in config")]

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=2,  # next attempt gives level 4
        )
        att = models_core.Attempt(
            id="att-3",
            module_id="m1",
            number=3,
            ladder_level=3,
            handoff_json={"summary": "Syntax error in routes.py"},
        )
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(),
        fingerprint="fp-3",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    plan = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-3",
        outcome,
        branch=branch,
    )

    assert plan.ladder_level == 4
    assert plan.reset_branch is True
    assert "git.reset_to_checkpoint" in call_log
    assert ("p1", "m1") in git.resets

    # Verify lessons included in fix prompt report
    report: FixReport = prompts.fix_calls[-1]["report"]
    assert len(report.lessons) >= 2
    assert any("circular import" in les.text for les in report.lessons)
    assert "approaches listed in lessons" in report.do_not


@pytest.mark.anyio
async def test_level_four_reset_failure_does_not_halt(tmp_path: Path) -> None:
    """Verify that a GitError during checkpoint reset does not halt and reports reset failure."""
    call_log: list[str] = []
    services, session_factory, _, git, _, _, _, _ = build_test_environment(tmp_path, call_log)

    git.reset_error = GitError("git reset --hard failed: locked index")

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=2,
        )
        att = models_core.Attempt(id="att-3", module_id="m1", number=3, ladder_level=3)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(),
        fingerprint="fp-err",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    plan = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-3",
        outcome,
        branch=branch,
    )

    assert plan.kind == "retry"
    assert plan.reset_branch is False
    assert "checkpoint reset failed" in plan.message


@pytest.mark.anyio
async def test_regression_note_and_whisper_consumed_once(tmp_path: Path) -> None:
    """Verify G2R regression notes and that project whisper is consumed exactly once."""
    call_log: list[str] = []
    services, session_factory, prompts, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(
            id="p1",
            name="P1",
            target_repo_path=str(tmp_path),
            settings_json={"whisper": "Ensure backwards compatibility with legacy API"},
        )
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=0,
        )
        att1 = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, att1])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    reg_finding = Finding(
        gate=GateId.G2R,
        severity=Severity.HIGH,
        rule_id="G2R_REGRESSION",
        message="GET /api/v1/users broke returning 500",
        fingerprint="fp-reg-500",
    )
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(reg_finding,),
        fingerprint="fp-reg-500",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    # First call: receives whisper and preserve note
    await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch=branch,
    )
    report1: FixReport = prompts.fix_calls[-1]["report"]
    assert report1.whisper == "Ensure backwards compatibility with legacy API"
    assert report1.preserve_note is not None
    assert "Backward compatibility: GET /api/v1/users broke returning 500" in report1.preserve_note

    # Verify whisper was removed from DB
    with session_factory() as s:
        p_db = s.query(models_core.Project).filter(models_core.Project.id == "p1").one()
        assert "whisper" not in (p_db.settings_json or {})

    # Second call: whisper is now None
    with session_factory() as s:
        att2_db = (
            s.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == "m1", models_core.Attempt.number == 2)
            .one()
        )
        att2_id = att2_db.id

    outcome_clean = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(),
        fingerprint="fp-clean",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    await plan_after_failure(
        services,
        "p1",
        "m1",
        att2_id,
        outcome_clean,
        branch=branch,
    )
    report2: FixReport = prompts.fix_calls[-1]["report"]
    assert report2.whisper is None
    assert report2.preserve_note is None


@pytest.mark.anyio
async def test_slice_branches_auto_manual_and_attempt_five(tmp_path: Path) -> None:
    """Verify auto-slice applies without prompt, manual notifies, and attempt >= 5 never slices."""
    proposal = SliceProposal(
        parent_id="m1",
        children=[
            PlanModule(
                title="Child Feature 1",
                description="Comprehensive description for child module 1",
                kind=ModuleKind.FEATURE,
                acceptance_criteria=["Valid acceptance criterion that meets character length requirement."],
                allowed_paths=["backend/app/child1.py"],
            ),
            PlanModule(
                title="Child Feature 2",
                description="Comprehensive description for child module 2",
                kind=ModuleKind.FEATURE,
                acceptance_criteria=["Second valid acceptance criterion meeting character requirement."],
                allowed_paths=["backend/app/child2.py"],
            ),
        ],
        reasons=["high diff lines"],
    )

    # 1. Auto-slice enabled: applies slice and returns without prompt
    call_log: list[str] = []
    services, session_factory, _, _, _, _, slicer, _ = build_test_environment(
        tmp_path, call_log, auto_slice=True
    )
    slicer.proposal = proposal

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=0,
        )
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(),
        fingerprint="fp-slice",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    plan_auto = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch=branch,
        diff_lines=1200,  # exceeds diff threshold -> triggers should_slice
    )
    assert plan_auto.slice_proposed is True
    assert plan_auto.prompt is None
    assert "slicer.apply" in call_log

    # 2. Manual slice: sends decision_needed notification and continues normally
    call_log_manual: list[str] = []
    services_man, session_factory_man, _prompts_man, _, _, _, slicer_man, notify_man = (
        build_test_environment(tmp_path, call_log_manual, auto_slice=False)
    )
    slicer_man.proposal = proposal

    with session_factory_man() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=0,
        )
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    plan_man = await plan_after_failure(
        services_man,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch=branch,
        diff_lines=1200,
    )
    assert plan_man.slice_proposed is True
    assert plan_man.prompt is not None
    assert "slicer.apply" not in call_log_manual
    assert len(notify_man.notifications) == 1
    assert notify_man.notifications[0].kind == "decision_needed"

    # 3. Code attempts >= 5 never slices
    call_log_halt: list[str] = []
    services_halt, session_factory_halt, _, _, _, _, _, _ = build_test_environment(
        tmp_path, call_log_halt, auto_slice=True
    )
    with session_factory_halt() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=4,  # will become 5
        )
        att = models_core.Attempt(id="att-5", module_id="m1", number=5, ladder_level=4)
        s.add_all([proj, mod, att])
        s.commit()

    plan_halt = await plan_after_failure(
        services_halt,
        "p1",
        "m1",
        "att-5",
        outcome,
        branch=branch,
        diff_lines=1500,
    )
    assert plan_halt.kind == "halt_max_attempts"
    assert "slicer.propose" not in call_log_halt


@pytest.mark.anyio
async def test_empty_commit_synthetic_finding_and_idempotency(tmp_path: Path) -> None:
    """Verify empty_commit creates synthetic finding and calling twice increments once."""
    call_log: list[str] = []
    services, session_factory, _, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=0,
        )
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")

    # Call 1: empty_commit=True
    plan1 = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-1",
        outcome=None,
        branch=branch,
        empty_commit=True,
    )
    assert plan1.code_attempts == 1

    with session_factory() as s:
        att_db = s.query(models_core.Attempt).filter(models_core.Attempt.id == "att-1").one()
        assert att_db.passed is False
        assert att_db.failure_class == FailureClass.CODE
        assert att_db.finished_at is not None

    # Call 2: idempotent repetition with same attempt_id
    plan2 = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-1",
        outcome=None,
        branch=branch,
        empty_commit=True,
    )
    # code_attempts should not increment a second time!
    assert plan2.code_attempts == 1
    with session_factory() as s:
        mod_db = s.query(models_core.Module).filter(models_core.Module.id == "m1").one()
        assert mod_db.code_attempts == 1


@pytest.mark.anyio
async def test_policy_tamper_findings_and_next_attempt_row(tmp_path: Path) -> None:
    """Verify tamper findings set FailureClass.POLICY and next Attempt row is recorded."""
    call_log: list[str] = []
    services, session_factory, prompts, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="P1", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.IN_PROGRESS,
            code_attempts=0,
        )
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    tamper_finding = Finding(
        gate=GateId.G0,
        severity=Severity.CRITICAL,
        rule_id="G0_CONFIG_TAMPER",
        message="Modified pyproject.toml without authorization",
        fingerprint="fp-tamper-01",
    )
    outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(tamper_finding,),
        fingerprint="fp-tamper-01",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    plan = await plan_after_failure(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch=branch,
    )

    # Check attempt 1 failure class set to POLICY
    with session_factory() as s:
        att1_db = s.query(models_core.Attempt).filter(models_core.Attempt.id == "att-1").one()
        assert att1_db.failure_class == FailureClass.POLICY

        # Check next attempt row (number 2) created
        att2_db = (
            s.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == "m1", models_core.Attempt.number == 2)
            .one()
        )
        assert att2_db.number == 2
        assert att2_db.ladder_level == plan.ladder_level
        assert att2_db.prompt_text != ""
        assert att2_db.started_at is not None

    # Check prompt compilation received attempt = 2
    assert prompts.fix_calls[-1]["attempt"] == 2
