"""Tests for verification phase orchestration, outcome decisions, and pass handling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.enums import GateId, GateStatus, ModuleKind, ModuleStatus, Severity
from app.core.errors import ExecError
from app.core.event_log import EventBus, EventLog
from app.core.ports import (
    BranchInfo,
    RunServices,
)
from app.core.redactor import Redactor
from app.core.steps_verify import handle_pass, run_verification
from app.core.types import Finding
from app.db import models_core
from app.db.base import Base
from app.git.repo import GitError
from app.notify.base import Notification
from app.pipeline.gates.g6r_redteam import RedTeamTest
from app.pipeline.report import GateOutcome, VerificationOutcome
from app.pipeline.verifier import VerifyRequest


class FakeVerifier:
    def __init__(self, outcome: VerificationOutcome | None = None) -> None:
        self.outcome = outcome
        self.error: Exception | None = None
        self.verify_calls: list[VerifyRequest] = []

    async def verify(self, request: VerifyRequest) -> VerificationOutcome:
        self.verify_calls.append(request)
        if self.error is not None:
            raise self.error
        assert self.outcome is not None
        return self.outcome

    async def full_regression(self, project_id: str) -> VerificationOutcome:
        assert self.outcome is not None
        return self.outcome


class FakeGitPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.merge_error: Exception | None = None
        self.changed_files_list: list[str] = ["app/main.py", "app/utils.py"]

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
        return "checkpoint-sha"

    def merge(self, project_id: str, module_id: str, *, strategy: str, message: str) -> str:
        self.call_log.append("git.merge")
        if self.merge_error is not None:
            raise self.merge_error
        return "merged-sha-9999"

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        self.call_log.append("git.tag_passed")

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        self.call_log.append("git.changed_files")
        return list(self.changed_files_list)

    def hooks_ok(self, project_id: str) -> bool:
        return True

    def install_hooks(self, project_id: str) -> None:
        return None

    def commit_brain_files(self, project_id: str, files: Mapping[str, str], message: str) -> str | None:
        return None


class FakeMapPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.fail = False

    async def ensure_fresh(self, project_id: str, *, base_head: str) -> Any:
        return None

    async def refresh_after_merge(self, project_id: str, *, new_head: str) -> None:
        self.call_log.append("maps.refresh_after_merge")
        if self.fail:
            raise RuntimeError("Map refresh daemon unavailable")


class FakeMemoryPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.fail_adr = False
        self.fail_red_team = False
        self.adr_key = "ADR-004-test.md"

    def refresh_mirror(self, project_id: str, module_id: str) -> None:
        return None

    def on_module_end(self, project_id: str, module_id: str) -> list[str]:
        self.call_log.append("memory.on_module_end")
        return ["ADR-004-test.md"]

    def record_attempt_telemetry(self, *args: Any, **kwargs: Any) -> None:
        return None

    def finalize_telemetry(
        self,
        project_id: str,
        module_id: str,
        *,
        passed: bool,
        attempts_to_pass: int | None,
    ) -> None:
        self.call_log.append("memory.finalize_telemetry")

    def create_adr_draft(
        self,
        project_id: str,
        module_id: str,
        *,
        diff_stat: str,
        findings_summary: Sequence[str],
        new_dependencies: Sequence[str],
    ) -> str:
        self.call_log.append("memory.create_adr_draft")
        if self.fail_adr:
            raise RuntimeError("ADR store locked")
        return self.adr_key

    def freeze_contract(self, project_id: str, module_id: str, repo: Path) -> int:
        self.call_log.append("memory.freeze_contract")
        return 2

    def promote_red_team(self, project_id: str, module_id: str, tests: Sequence[RedTeamTest]) -> int:
        self.call_log.append("memory.promote_red_team")
        if self.fail_red_team:
            raise RuntimeError("Red team promotion failure")
        return len(tests)

    def save_forensic(self, *args: Any, **kwargs: Any) -> None:
        return None

    def load_lessons(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []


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
) -> tuple[
    RunServices,
    sessionmaker[Session],
    FakeVerifier,
    FakeGitPort,
    FakeMapPort,
    FakeMemoryPort,
    FakeNotifyPort,
]:
    """Create in-memory database and test RunServices container."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    verifier = FakeVerifier()
    git = FakeGitPort(call_log)
    maps = FakeMapPort(call_log)
    memory = FakeMemoryPort(call_log)
    notify = FakeNotifyPort(call_log)

    event_dir = tmp_path / "events"
    event_log = EventLog(event_dir, Redactor(), EventBus())

    settings = Settings(
        auto_pilot=True,
        auto_pilot_max_modules=3,
        merge_strategy="ff-only",
    )

    async def fake_sleep(duration: float) -> None:
        return None

    services = RunServices(
        session_factory=session_factory,
        fsm=None,  # type: ignore[arg-type]  # type check workaround
        event_log=event_log,
        settings_for=lambda pid: settings,
        prompts=None,  # type: ignore[arg-type]  # type check workaround
        preflight=None,  # type: ignore[arg-type]  # type check workaround
        git=git,
        worker=None,  # type: ignore[arg-type]  # type check workaround
        completion=None,  # type: ignore[arg-type]  # type check workaround
        verifier=verifier,
        maps=maps,
        memory=memory,
        forensic=None,  # type: ignore[arg-type]  # type check workaround
        slicer=None,  # type: ignore[arg-type]  # type check workaround
        notify=notify,
        push=None,  # type: ignore[arg-type]  # type check workaround
        clock=lambda: datetime(2026, 11, 6, 15, 0, tzinfo=UTC),
        sleep=fake_sleep,
        new_task_id=lambda: "task-123",
    )

    return services, session_factory, verifier, git, maps, memory, notify


def make_test_branch(tmp_path: Path, module_id: str = "mod-1") -> BranchInfo:
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)
    return BranchInfo(
        branch=f"gladron/{module_id}",
        worktree=worktree,
        checkpoint_tag=f"gladron/checkpoint-{module_id}",
        base_sha="base-sha-1234",
    )


@pytest.mark.anyio
async def test_run_verification_empty_commit(tmp_path: Path) -> None:
    """Verify empty_commit returned when commit_sha is None or equal to baseline."""
    call_log: list[str] = []
    services, session_factory, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "mod-1")

    # None commit_sha
    decision_none = await run_verification(
        services, "p1", "mod-1", "att-1", commit_sha=None, branch=branch
    )
    assert decision_none.kind == "empty_commit"

    # Baseline commit_sha (no new commit)
    decision_base = await run_verification(
        services, "p1", "mod-1", "att-1", commit_sha="base-sha-1234", branch=branch
    )
    assert decision_base.kind == "empty_commit"


@pytest.mark.anyio
async def test_run_verification_passed_and_failed(tmp_path: Path) -> None:
    """Verify run_verification returns passed or failed according to outcome.passed."""
    call_log: list[str] = []
    services, session_factory, verifier, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "mod-1")

    # Passed outcome
    verifier.outcome = VerificationOutcome(
        passed=True,
        gate_results=(),
        findings=(),
        fingerprint="",
        duration_ms=100,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    decision_pass = await run_verification(
        services, "p1", "mod-1", "att-1", commit_sha="new-sha-1", branch=branch
    )
    assert decision_pass.kind == "passed"
    assert decision_pass.outcome is not None

    # Failed outcome
    verifier.outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(),
        fingerprint="fp1",
        duration_ms=100,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    decision_fail = await run_verification(
        services, "p1", "mod-1", "att-1", commit_sha="new-sha-2", branch=branch
    )
    assert decision_fail.kind == "failed"


@pytest.mark.anyio
async def test_run_verification_tamper_streak(tmp_path: Path) -> None:
    """Verify tamper streak across attempts triggers policy_halt at streak 3, fails at streak 2."""
    call_log: list[str] = []
    services, session_factory, verifier, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        # Attempt 1 has tamper rule violation
        att1 = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1, commit_sha="sha1")
        gr1 = models_core.GateResult(
            attempt_id="att-1",
            gate=GateId.G0,
            status=GateStatus.FAILED,
            findings_json=[{"rule_id": "G0_PROTECTED_PATH"}],
        )
        # Attempt 2 has tamper rule violation
        att2 = models_core.Attempt(id="att-2", module_id="mod-1", number=2, ladder_level=2, commit_sha="sha2")
        gr2 = models_core.GateResult(
            attempt_id="att-2",
            gate=GateId.G0,
            status=GateStatus.FAILED,
            findings_json=[{"rule_id": "G0_CONFIG_TAMPER"}],
        )
        # Attempt 3 is current attempt
        att3 = models_core.Attempt(id="att-3", module_id="mod-1", number=3, ladder_level=3)
        s.add_all([proj, mod, att1, gr1, att2, gr2, att3])
        s.commit()

    branch = make_test_branch(tmp_path, "mod-1")

    # Current attempt has non-tamper failure -> streak is 0 (broken)
    finding_normal = Finding(
        gate=GateId.G2,
        severity=Severity.HIGH,
        rule_id="G2_TESTS",
        message="tests failed",
        fingerprint="fp12345678",
    )
    verifier.outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(finding_normal,),
        fingerprint="fp1",
        duration_ms=100,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    decision_clean = await run_verification(
        services, "p1", "mod-1", "att-3", commit_sha="new-sha-clean", branch=branch
    )
    assert decision_clean.kind == "failed"
    assert decision_clean.tamper_streak == 0

    # Current attempt has a tamper violation -> streak is 3 (att1, att2, att3) -> policy_halt!
    finding_tamper = Finding(
        gate=GateId.G0,
        severity=Severity.CRITICAL,
        rule_id="G0_HOOK_TAMPER",
        message="tampered with git hooks",
        fingerprint="fp99999999",
    )
    verifier.outcome = VerificationOutcome(
        passed=False,
        gate_results=(),
        findings=(finding_tamper,),
        fingerprint="fp2",
        duration_ms=100,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    decision_halt = await run_verification(
        services, "p1", "mod-1", "att-3", commit_sha="new-sha-tamper", branch=branch
    )
    assert decision_halt.kind == "policy_halt"
    assert decision_halt.tamper_streak == 3


@pytest.mark.anyio
async def test_run_verification_infra_error(tmp_path: Path) -> None:
    """Verify infrastructure ExecError from verifier returns decision_needed."""
    call_log: list[str] = []
    services, session_factory, verifier, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "mod-1")

    verifier.error = ExecError("Docker daemon socket down", details={"failure_class": "INFRA"})

    decision = await run_verification(
        services, "p1", "mod-1", "att-1", commit_sha="new-sha-infra", branch=branch
    )
    assert decision.kind == "decision_needed"
    assert "Docker daemon socket down" in decision.message


@pytest.mark.anyio
async def test_handle_pass_call_order_and_step_execution(tmp_path: Path) -> None:
    """Verify handle_pass executes every step in exact documented order for a contract module."""
    call_log: list[str] = []
    services, session_factory, _, _git, _, _, notify = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path), auto_pilot=True)
        # mod-1 is a contract module
        m1 = models_core.Module(
            id="mod-1",
            project_id="p1",
            order_index=1,
            title="Contract Spec",
            kind=ModuleKind.CONTRACT,
            status=ModuleStatus.IN_PROGRESS,
        )
        # mod-2 is pending
        m2 = models_core.Module(
            id="mod-2",
            project_id="p1",
            order_index=2,
            title="Core Domain",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.PENDING,
        )
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, m1, m2, att])
        s.commit()

    branch = make_test_branch(tmp_path, "mod-1")

    # Gate outcomes for G0, G2R, and G6R
    g0 = GateOutcome(
        gate=GateId.G0,
        status=GateStatus.PASSED,
        findings=(),
        duration_ms=10,
        output_excerpt="",
        degraded_reason=None,
        data={"dependency_diff": {"added": [{"name": "fastapi"}]}},
    )
    g2r = GateOutcome(
        gate=GateId.G2R,
        status=GateStatus.PASSED,
        findings=(),
        duration_ms=20,
        output_excerpt="",
        degraded_reason=None,
        data={"restored_modules": [], "dirty_modules": []},
    )
    g6r = GateOutcome(
        gate=GateId.G6R,
        status=GateStatus.PASSED,
        findings=(),
        duration_ms=30,
        output_excerpt="",
        degraded_reason=None,
        data={
            "promotable": [
                RedTeamTest(
                    severity="high",
                    justification="contract compliance requirement",
                    path="tests/test_adv.py",
                    content="def test_adv(): pass",
                )
            ]
        },
    )
    outcome = VerificationOutcome(
        passed=True,
        gate_results=(g0, g2r, g6r),
        findings=(),
        fingerprint="",
        duration_ms=60,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    res = await handle_pass(
        services,
        "p1",
        "mod-1",
        "att-1",
        outcome,
        branch,
        session_auto_pilot_runs=0,
        override_unacknowledged=False,
    )

    expected_call_order = [
        "git.merge",
        "git.tag_passed",
        "git.changed_files",
        "memory.freeze_contract",
        "maps.refresh_after_merge",
        "memory.create_adr_draft",
        "memory.promote_red_team",
        "memory.on_module_end",
        "memory.finalize_telemetry",
        "notify.notify",
    ]
    assert call_log == expected_call_order
    assert res.next_step == "next_module"
    assert res.notification_sent is True
    assert res.contract_version == 2
    assert res.adr_key == "ADR-004-test.md"

    # Verify notification carries Continue action
    assert len(notify.notifications) == 1
    assert notify.notifications[0].action_label == "Continue"
    assert notify.notifications[0].action_id == "approve_next"

    # Verify Module status set to PASSED and passed_ref set
    with session_factory() as s:
        mod = s.query(models_core.Module).filter(models_core.Module.id == "mod-1").one()
        assert mod.status == ModuleStatus.PASSED
        assert mod.passed_ref == "merged-sha-9999"


@pytest.mark.anyio
async def test_handle_pass_ownership_files_replaced(tmp_path: Path) -> None:
    """Verify ModuleFile ownership rows are replaced with newly changed files."""
    call_log: list[str] = []
    services, session_factory, _, git, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.IN_PROGRESS
        )
        # Old ownership row
        old_file = models_core.ModuleFile(module_id="m1", path="old/legacy.py", last_commit="oldsha")
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, old_file, att])
        s.commit()

    git.changed_files_list = ["backend/new_feature.py", "backend/config.py"]
    branch = make_test_branch(tmp_path, "m1")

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

    await handle_pass(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch,
        session_auto_pilot_runs=0,
        override_unacknowledged=False,
    )

    with session_factory() as s:
        files = s.query(models_core.ModuleFile).filter(models_core.ModuleFile.module_id == "m1").all()
        file_paths = {f.path for f in files}
        assert file_paths == {"backend/new_feature.py", "backend/config.py"}
        for f in files:
            assert f.last_commit == "merged-sha-9999"


@pytest.mark.anyio
async def test_handle_pass_g2r_restored_modules(tmp_path: Path) -> None:
    """Verify G2R restored_modules are promoted back to PASSED and recorded in dirty_cleared."""
    call_log: list[str] = []
    services, session_factory, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        m1 = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.DIRTY
        )
        m2 = models_core.Module(
            id="m2", project_id="p1", order_index=2, title="M2", status=ModuleStatus.IN_PROGRESS
        )
        att = models_core.Attempt(id="att-2", module_id="m2", number=1, ladder_level=1)
        s.add_all([proj, m1, m2, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m2")

    g2r = GateOutcome(
        gate=GateId.G2R,
        status=GateStatus.PASSED,
        findings=(),
        duration_ms=10,
        output_excerpt="",
        degraded_reason=None,
        data={"restored_modules": ["m1"], "dirty_modules": []},
    )
    outcome = VerificationOutcome(
        passed=True,
        gate_results=(g2r,),
        findings=(),
        fingerprint="",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    res = await handle_pass(
        services,
        "p1",
        "m2",
        "att-2",
        outcome,
        branch,
        session_auto_pilot_runs=0,
        override_unacknowledged=False,
    )

    assert "m1" in res.dirty_cleared
    with session_factory() as s:
        mod1 = s.query(models_core.Module).filter(models_core.Module.id == "m1").one()
        assert mod1.status == ModuleStatus.PASSED


@pytest.mark.anyio
async def test_handle_pass_merge_failure_diverged_base(tmp_path: Path) -> None:
    """Verify merge error raises ExecError with DECISION and leaves module IN_PROGRESS."""
    call_log: list[str] = []
    services, session_factory, _, git, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.IN_PROGRESS
        )
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    git.merge_error = GitError("not possible to fast-forward, base diverged")

    outcome = VerificationOutcome(
        passed=True,
        gate_results=(),
        findings=(),
        fingerprint="",
        duration_ms=10,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    with pytest.raises(ExecError) as exc_info:
        await handle_pass(
            services,
            "p1",
            "m1",
            "att-1",
            outcome,
            branch,
            session_auto_pilot_runs=0,
            override_unacknowledged=False,
        )

    assert exc_info.value.details.get("failure_class") == "DECISION"

    # Module remains IN_PROGRESS and later steps like changed_files were never called
    assert "git.changed_files" not in call_log
    with session_factory() as s:
        m = s.query(models_core.Module).filter(models_core.Module.id == "m1").one()
        assert m.status == ModuleStatus.IN_PROGRESS


@pytest.mark.anyio
async def test_handle_pass_next_step_matrix(tmp_path: Path) -> None:
    """Verify next_step decision matrix for all combinations of autopilot, caps, halts, and completions."""
    call_log: list[str] = []
    services, session_factory, _, _, _, _, _ = build_test_environment(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path), auto_pilot=True)
        m1 = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.IN_PROGRESS
        )
        m2 = models_core.Module(
            id="m2", project_id="p1", order_index=2, title="M2", status=ModuleStatus.PENDING
        )
        att = models_core.Attempt(id="att-1", module_id="m1", number=1, ladder_level=1)
        s.add_all([proj, m1, m2, att])
        s.commit()

    branch = make_test_branch(tmp_path, "m1")
    outcome = VerificationOutcome(
        passed=True,
        gate_results=(),
        findings=(),
        fingerprint="",
        duration_ms=1,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )

    # 1. Normal auto-pilot: runs=0 < cap=3 -> next_module
    res1 = await handle_pass(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch,
        session_auto_pilot_runs=0,
        override_unacknowledged=False,
    )
    assert res1.next_step == "next_module"

    # 2. Session cap reached: runs=3 >= cap=3 -> await_approval
    res2 = await handle_pass(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch,
        session_auto_pilot_runs=3,
        override_unacknowledged=False,
    )
    assert res2.next_step == "await_approval"

    # 3. Override unacknowledged -> await_approval
    res3 = await handle_pass(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch,
        session_auto_pilot_runs=0,
        override_unacknowledged=True,
    )
    assert res3.next_step == "await_approval"

    # 4. A module in the project is HALTED -> await_approval even if auto_pilot is true
    with session_factory() as s:
        m2_db = s.query(models_core.Module).filter(models_core.Module.id == "m2").one()
        m2_db.status = ModuleStatus.HALTED
        s.commit()

    res4 = await handle_pass(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch,
        session_auto_pilot_runs=0,
        override_unacknowledged=False,
    )
    assert res4.next_step == "await_approval"

    # 5. Last module completed (no remaining modules) -> final_regression
    with session_factory() as s:
        m2_db = s.query(models_core.Module).filter(models_core.Module.id == "m2").one()
        m2_db.status = ModuleStatus.PASSED
        s.commit()

    res5 = await handle_pass(
        services,
        "p1",
        "m1",
        "att-1",
        outcome,
        branch,
        session_auto_pilot_runs=0,
        override_unacknowledged=False,
    )
    assert res5.next_step == "final_regression"
