"""Tests for module preparation phase, next module selection, and run loop ports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapResult
from app.core.config import Settings
from app.core.enums import GateId, ModuleKind, ModuleStatus, Severity
from app.core.event_log import EventBus, EventLog
from app.core.ports import (
    BranchInfo,
    PushResult,
    RunServices,
)
from app.core.redactor import Redactor
from app.core.steps_prepare import prepare_module, select_next_module
from app.core.types import Finding
from app.db import models_core, models_ext
from app.db.base import Base
from app.llm.preflight import PreflightReport
from app.llm.prompts import CompiledPrompt, FixReport, Lesson
from app.memory.context_builder import SectionReport
from app.notify.base import Notification
from app.workers.base import TaskPackage


class RecordingGitPort:
    def __init__(self, worktree: Path, call_log: list[str]) -> None:
        self.worktree = worktree
        self.call_log = call_log
        self.hooks_state = True
        self.install_count = 0

    def hooks_ok(self, project_id: str) -> bool:
        self.call_log.append("git.hooks_ok")
        return self.hooks_state

    def install_hooks(self, project_id: str) -> None:
        self.call_log.append("git.install_hooks")
        self.install_count += 1
        # When install_count is 1 and hooks_state was false, let tests configure transition

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        self.call_log.append("git.prepare_branch")
        return BranchInfo(
            branch=f"gladron/mod-{module_id}",
            worktree=self.worktree,
            checkpoint_tag=f"gladron/checkpoint-{module_id}",
            base_sha="0123456789abcdef",
        )

    def head_of(self, project_id: str, branch: str) -> str:
        return "0123456789abcdef"

    def reset_to_checkpoint(self, project_id: str, module_id: str) -> str:
        return "0123456789abcdef"

    def merge(self, project_id: str, module_id: str, *, strategy: str, message: str) -> str:
        return "fedcba9876543210"

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        self.call_log.append(f"git.tag_passed:{module_id}")

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        return ["app/core.py"]

    def commit_brain_files(self, project_id: str, files: Mapping[str, str], message: str) -> str | None:
        return "commit1234"


class RecordingMapPort:
    def __init__(self, call_log: list[str], *, ok: bool = True) -> None:
        self.call_log = call_log
        self.ok = ok

    async def ensure_fresh(self, project_id: str, *, base_head: str) -> MapResult:
        self.call_log.append("maps.ensure_fresh")
        return MapResult(
            ok=self.ok,
            provider="fake_graphify",
            degraded=not self.ok,
            commit=base_head,
            out_dir=None,
            summary=None,
            message="Map refreshed" if self.ok else "Map failed",
        )

    async def refresh_after_merge(self, project_id: str, *, new_head: str) -> None:
        self.call_log.append("maps.refresh_after_merge")


class RecordingMemoryPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.telemetry_recorded: list[dict[str, Any]] = []

    def refresh_mirror(self, project_id: str, module_id: str) -> None:
        self.call_log.append("memory.refresh_mirror")

    def on_module_end(self, project_id: str, module_id: str) -> list[str]:
        return ["ADR-001.md"]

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
        self.telemetry_recorded.append(
            {
                "project_id": project_id,
                "module_id": module_id,
                "attempt_number": attempt_number,
                "template_version": template_version,
                "ladder_level": ladder_level,
                "sections": dict(sections),
                "adapter": adapter,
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

    def create_adr_draft(
        self,
        project_id: str,
        module_id: str,
        *,
        diff_stat: str,
        findings_summary: Sequence[str],
        new_dependencies: Sequence[str],
    ) -> str:
        return "ADR draft text"

    def freeze_contract(self, project_id: str, module_id: str, repo: Path) -> int:
        return 1

    def promote_red_team(self, project_id: str, module_id: str, tests: Sequence[Any]) -> int:
        return 0

    def save_forensic(self, project_id: str, module_order: int, attempt: int, forensic: Any) -> None:
        self.call_log.append("memory.save_forensic")

    def load_lessons(self, project_id: str, module_order: int) -> list[Lesson]:
        return [Lesson(attempt=1, text="Avoid circular imports in service layer")]


class RecordingPromptPort:
    def __init__(self, call_log: list[str]) -> None:
        self.call_log = call_log
        self.task_calls: list[dict[str, Any]] = []
        self.fix_calls: list[dict[str, Any]] = []

    def task_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        preflight_notes: Sequence[str],
    ) -> CompiledPrompt:
        self.call_log.append("prompts.task_prompt")
        self.task_calls.append(
            {
                "project_id": project_id,
                "module_id": module_id,
                "attempt": attempt,
                "preflight_notes": tuple(preflight_notes),
            }
        )
        return CompiledPrompt(
            text=f"# Task Prompt for {module_id} attempt {attempt}",
            sha256="deadbeef1234",
            tokens=450,
            template_version="v2.1",
            sections=(
                SectionReport(name="instructions", priority=1, tokens=200, truncated=False, dropped=False),
                SectionReport(name="spec", priority=2, tokens=250, truncated=False, dropped=False),
            ),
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
        self.call_log.append("prompts.fix_prompt")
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
            text=f"# Fix Prompt for {module_id} attempt {attempt} level {ladder_level}",
            sha256="cafebabe5678",
            tokens=600,
            template_version="v2.1",
            sections=(
                SectionReport(name="diagnostics", priority=1, tokens=300, truncated=False, dropped=False),
                SectionReport(name="instructions", priority=2, tokens=300, truncated=False, dropped=False),
            ),
            truncated_sections=(),
        )


class RecordingPreflightPort:
    def __init__(
        self,
        call_log: list[str],
        *,
        passed: bool = True,
        findings: Sequence[Finding] = (),
        advisory_notes: Sequence[str] = (),
    ) -> None:
        self.call_log = call_log
        self.passed = passed
        self.findings = tuple(findings)
        self.advisory_notes = tuple(advisory_notes)

    async def run(
        self,
        project_id: str,
        module_id: str,
        *,
        prompt_tokens: int,
    ) -> PreflightReport:
        self.call_log.append("preflight.run")
        return PreflightReport(
            passed=self.passed,
            findings=self.findings,
            advisory_notes=self.advisory_notes,
            checks_run=("budget_tokens", "path_overlap", "forbidden_deps"),
        )


class RecordingNotifyPort:
    def __init__(self) -> None:
        self.notifications: list[Notification] = []

    def notify(self, notification: Notification) -> None:
        self.notifications.append(notification)


class FakeFsmStore:
    def __init__(self) -> None:
        self.transitions: list[str] = []


class FakeWorkerPort:
    async def dispatch(self, task: TaskPackage) -> tuple[str, Any]:
        return ("disp-1", "handle-1")

    async def poll(self, handle: Any) -> Any:
        return None

    async def cancel(self, handle: Any) -> None:
        return None


class FakeCompletionPort:
    def watch(self, **kwargs: Any) -> None:
        return None

    def unwatch(self, project_id: str) -> None:
        return None

    async def wait(self, project_id: str, *, timeout_s: float) -> Any:
        return None

    def cancel_wait(self, project_id: str) -> None:
        return None


class FakeVerifierPort:
    async def verify(self, request: Any) -> Any:
        return None

    async def full_regression(self, project_id: str) -> Any:
        return None


class FakeForensicPort:
    async def analyze(self, *args: Any, **kwargs: Any) -> Any:
        return None


class FakeSlicePort:
    async def propose(self, project_id: str, module_id: str, reason: str) -> Any:
        return None

    def apply(self, project_id: str, proposal: Any, *, auto: bool) -> list[str]:
        return []


class FakePushPort:
    async def push_after_pass(self, project_id: str, module_id: str) -> PushResult:
        return PushResult(pushed=True, ci_status="success", message="OK")


async def _fake_sleep(duration: float) -> None:
    return None


def create_test_services(
    tmp_path: Path,
    call_log: list[str],
    *,
    map_ok: bool = True,
    preflight_passed: bool = True,
    preflight_findings: Sequence[Finding] = (),
    preflight_advisories: Sequence[str] = (),
) -> tuple[RunServices, sessionmaker[Session], RecordingGitPort, RecordingNotifyPort, RecordingPromptPort]:
    """Create in-memory SQLite database and fully wired RunServices container for testing."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)

    git = RecordingGitPort(worktree, call_log)
    maps = RecordingMapPort(call_log, ok=map_ok)
    memory = RecordingMemoryPort(call_log)
    prompts = RecordingPromptPort(call_log)
    preflight = RecordingPreflightPort(
        call_log,
        passed=preflight_passed,
        findings=preflight_findings,
        advisory_notes=preflight_advisories,
    )
    notify = RecordingNotifyPort()

    event_dir = tmp_path / "events"
    event_log = EventLog(event_dir, Redactor(), EventBus())

    settings = Settings()

    services = RunServices(
        session_factory=session_factory,
        fsm=FakeFsmStore(),  # type: ignore[arg-type] # protocol mock
        event_log=event_log,
        settings_for=lambda pid: settings,
        prompts=prompts,
        preflight=preflight,
        git=git,
        worker=FakeWorkerPort(),
        completion=FakeCompletionPort(),
        verifier=FakeVerifierPort(),
        maps=maps,
        memory=memory,
        forensic=FakeForensicPort(),
        slicer=FakeSlicePort(),
        notify=notify,
        push=FakePushPort(),
        clock=lambda: datetime(2026, 11, 2, 22, 0, tzinfo=UTC),
        sleep=_fake_sleep,
        new_task_id=lambda: "task-test-id",
    )

    return services, session_factory, git, notify, prompts


def test_select_next_module_dependencies(tmp_path: Path) -> None:
    """Verify module selection logic with dependencies, status promotions, and ignored modules."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Test Project", target_repo_path=str(tmp_path))
        s.add(proj)

        # Module 0: superseded (should be ignored)
        m0 = models_core.Module(
            id="m0", project_id="p1", order_index=0, title="Superseded", status=ModuleStatus.SUPERSEDED
        )
        # Module 1: pending with no dependencies (should be promoted to ready and selected)
        m1 = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="Foundation", status=ModuleStatus.PENDING
        )
        # Module 2: pending, depends on m1
        m2 = models_core.Module(
            id="m2", project_id="p1", order_index=2, title="Features", status=ModuleStatus.PENDING
        )
        # Module 3: pending, depends on m2
        m3 = models_core.Module(
            id="m3", project_id="p1", order_index=3, title="Advanced", status=ModuleStatus.PENDING
        )
        s.add_all([m0, m1, m2, m3])
        s.flush()

        dep2_1 = models_core.ModuleDependency(module_id="m2", depends_on_module_id="m1")
        dep3_2 = models_core.ModuleDependency(module_id="m3", depends_on_module_id="m2")
        s.add_all([dep2_1, dep3_2])
        s.commit()

    # Initial selection: m1 promoted from PENDING to READY and chosen
    selected_1 = select_next_module(session_factory, "p1")
    assert selected_1 == "m1"

    with session_factory() as s:
        mod1 = s.query(models_core.Module).filter(models_core.Module.id == "m1").one()
        assert mod1.status == ModuleStatus.READY
        # Set m1 to DIRTY -> m2 depends on m1, so dirty blocks m2
        mod1.status = ModuleStatus.DIRTY
        s.commit()

    selected_dirty = select_next_module(session_factory, "p1")
    assert selected_dirty is None

    with session_factory() as s:
        mod1 = s.query(models_core.Module).filter(models_core.Module.id == "m1").one()
        # Mark m1 as PASSED -> m2 dependencies are now all PASSED, so m2 should be promoted and chosen
        mod1.status = ModuleStatus.PASSED
        s.commit()

    selected_2 = select_next_module(session_factory, "p1")
    assert selected_2 == "m2"

    with session_factory() as s:
        mod2 = s.query(models_core.Module).filter(models_core.Module.id == "m2").one()
        assert mod2.status == ModuleStatus.READY


@pytest.mark.anyio
async def test_prepare_module_happy_path_call_order(tmp_path: Path) -> None:
    """Verify happy path executes steps in exact documented order."""
    call_log: list[str] = []
    services, session_factory, _, _, _ = create_test_services(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Gladron Test", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="mod-1",
            project_id="p1",
            order_index=1,
            title="Core Models",
            status=ModuleStatus.READY,
        )
        s.add_all([proj, mod])
        s.commit()

    outcome = await prepare_module(services, "p1")

    assert outcome.kind == "ready"
    assert outcome.module_id == "mod-1"
    assert outcome.task is not None
    assert outcome.branch is not None

    expected_call_order = [
        "git.hooks_ok",
        "git.prepare_branch",
        "maps.ensure_fresh",
        "memory.refresh_mirror",
        "prompts.task_prompt",
        "preflight.run",
        "memory.record_attempt_telemetry",
    ]
    assert call_log == expected_call_order

    with session_factory() as s:
        p = s.query(models_core.Project).filter(models_core.Project.id == "p1").one()
        m = s.query(models_core.Module).filter(models_core.Module.id == "mod-1").one()
        assert p.current_module_id == "mod-1"
        assert m.status == ModuleStatus.IN_PROGRESS
        assert m.branch_name == "gladron/mod-mod-1"
        assert m.checkpoint_ref == "gladron/checkpoint-mod-1"


@pytest.mark.anyio
async def test_prepare_module_hooks_missing_install_ok(tmp_path: Path) -> None:
    """Verify git hooks check installs hooks when missing and continues if successful."""
    call_log: list[str] = []
    services, session_factory, git, _, _ = create_test_services(tmp_path, call_log)

    # Initially hooks are not ok; after install they become ok
    git.hooks_state = False

    def fake_install(pid: str) -> None:
        call_log.append("git.install_hooks")
        git.hooks_state = True

    git.install_hooks = fake_install  # type: ignore[assignment]  # type check workaround

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.READY
        )
        s.add_all([proj, mod])
        s.commit()

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "ready"
    assert "git.install_hooks" in call_log


@pytest.mark.anyio
async def test_prepare_module_hooks_cannot_be_installed_blocked(tmp_path: Path) -> None:
    """Verify outcome is blocked if hooks cannot be installed."""
    call_log: list[str] = []
    services, session_factory, git, _, _ = create_test_services(tmp_path, call_log)

    # Hooks remain false even after install_hooks
    git.hooks_state = False

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.READY
        )
        s.add_all([proj, mod])
        s.commit()

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "blocked"
    assert outcome.reason == "git hooks are not installed"


@pytest.mark.anyio
async def test_prepare_module_preflight_failed(tmp_path: Path) -> None:
    """Verify failed preflight returns needs_decision, resets module to READY, notifies, and emits event."""
    call_log: list[str] = []
    failing_finding = Finding(
        gate=GateId.P0,
        severity=Severity.HIGH,
        rule_id="P0_BUDGET",
        message="Prompt exceeds token ceiling",
        fingerprint="12345678abcdef00",
    )
    services, session_factory, _, notify, _ = create_test_services(
        tmp_path,
        call_log,
        preflight_passed=False,
        preflight_findings=[failing_finding],
    )

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.READY
        )
        s.add_all([proj, mod])
        s.commit()

    outcome = await prepare_module(services, "p1")

    assert outcome.kind == "needs_decision"
    assert outcome.module_id == "m1"
    assert outcome.reason == "preflight checks failed"

    # Module returns to READY
    with session_factory() as s:
        m = s.query(models_core.Module).filter(models_core.Module.id == "m1").one()
        assert m.status == ModuleStatus.READY

    # Notification sent
    assert len(notify.notifications) == 1
    assert notify.notifications[0].kind == "decision_needed"
    assert notify.notifications[0].module_order == 1

    # Event emitted
    with session_factory() as s:
        evs = s.query(models_ext.Event).filter(models_ext.Event.project_id == "p1").all()
        event_types = [e.type for e in evs]
        assert "preflight_result" in event_types


@pytest.mark.anyio
async def test_prepare_module_advisory_notes_second_compile(tmp_path: Path) -> None:
    """Verify preflight advisory notes trigger a second task_prompt compilation."""
    call_log: list[str] = []
    advisories = ["Consider splitting interface into smaller modules"]
    services, session_factory, _, _, prompts = create_test_services(
        tmp_path,
        call_log,
        preflight_passed=True,
        preflight_advisories=advisories,
    )

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.READY
        )
        s.add_all([proj, mod])
        s.commit()

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "ready"

    # Two prompt compilations: initial and recompile with advisory notes
    assert len(prompts.task_calls) == 2
    assert prompts.task_calls[0]["preflight_notes"] == ()
    assert prompts.task_calls[1]["preflight_notes"] == tuple(advisories)


@pytest.mark.anyio
async def test_prepare_module_idempotent_open_attempt_and_branch_reuse(tmp_path: Path) -> None:
    """Verify idempotent re-run reuses existing uncommitted open attempt row and branch."""
    call_log: list[str] = []
    services, session_factory, _, _, _ = create_test_services(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.READY,
            branch_name="gladron/mod-m1",
            checkpoint_ref="gladron/checkpoint-m1",
        )
        s.add_all([proj, mod])
        s.commit()

        # Existing open attempt (finished_at is None and commit_sha is None)
        existing_attempt = models_core.Attempt(
            module_id="m1",
            number=1,
            ladder_level=1,
            prompt_text="old prompt",
            context_sha256="oldsha",
        )
        s.add(existing_attempt)
        s.commit()
        existing_id = existing_attempt.id

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "ready"
    assert outcome.attempt_id == existing_id

    # Verify no second attempt was created
    with session_factory() as s:
        attempts = s.query(models_core.Attempt).filter(models_core.Attempt.module_id == "m1").all()
        assert len(attempts) == 1
        assert attempts[0].id == existing_id


@pytest.mark.anyio
async def test_prepare_module_map_failure_does_not_block(tmp_path: Path) -> None:
    """Verify code map refresh failure records map_status event but does not block preparation."""
    call_log: list[str] = []
    services, session_factory, _, _, _ = create_test_services(tmp_path, call_log, map_ok=False)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.READY
        )
        s.add_all([proj, mod])
        s.commit()

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "ready"

    # Map status event was recorded with degraded=True
    with session_factory() as s:
        evs = s.query(models_ext.Event).filter(models_ext.Event.project_id == "p1").all()
        map_events = [e for e in evs if e.type == "map_status"]
        assert len(map_events) == 1
        assert map_events[0].payload_json["degraded"] is True


@pytest.mark.anyio
async def test_prepare_module_forced_module_id(tmp_path: Path) -> None:
    """Verify forced_module_id bypasses order selection and prepares specified module."""
    call_log: list[str] = []
    services, session_factory, _, _, _ = create_test_services(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        m1 = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.READY
        )
        m2 = models_core.Module(
            id="m2", project_id="p1", order_index=2, title="M2", status=ModuleStatus.READY
        )
        s.add_all([proj, m1, m2])
        s.commit()

    outcome = await prepare_module(services, "p1", forced_module_id="m2")
    assert outcome.kind == "ready"
    assert outcome.module_id == "m2"


@pytest.mark.anyio
async def test_prepare_module_no_modules(tmp_path: Path) -> None:
    """Verify prepare_module returns no_more_modules when no modules exist or are eligible."""
    call_log: list[str] = []
    services, session_factory, _, _, _ = create_test_services(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        s.add(proj)
        s.commit()

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "no_more_modules"


@pytest.mark.anyio
async def test_prepare_module_task_package_paths_inside_worktree(tmp_path: Path) -> None:
    """Verify TaskPackage prompt and handoff paths reside within the worktree."""
    call_log: list[str] = []
    services, session_factory, git, _, _ = create_test_services(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1", project_id="p1", order_index=1, title="M1", status=ModuleStatus.READY
        )
        s.add_all([proj, mod])
        s.commit()

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "ready"
    assert outcome.task is not None

    worktree = git.worktree
    assert outcome.task.prompt_path.is_relative_to(worktree)
    assert outcome.task.handoff_path.is_relative_to(worktree)
    assert outcome.task.cwd == worktree


@pytest.mark.anyio
async def test_prepare_module_attempt_numbering_continues(tmp_path: Path) -> None:
    """Verify attempt numbering continues from existing completed attempts (3 -> 4)."""
    call_log: list[str] = []
    services, session_factory, _, _, prompts = create_test_services(tmp_path, call_log)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="M1",
            status=ModuleStatus.READY,
            code_attempts=3,
        )
        s.add_all([proj, mod])
        s.commit()

        # 3 finished attempts
        for i in range(1, 4):
            att = models_core.Attempt(
                module_id="m1",
                number=i,
                ladder_level=i,
                prompt_text=f"prompt {i}",
                context_sha256=f"sha{i}",
                finished_at=datetime(2026, 11, 2, 21, i, tzinfo=UTC),
                commit_sha=f"commit{i}",
                passed=False,
            )
            s.add(att)
        s.commit()

    outcome = await prepare_module(services, "p1")
    assert outcome.kind == "ready"
    assert outcome.task is not None
    assert outcome.task.attempt == 4

    # Fix prompt was called with attempt 4
    assert len(prompts.fix_calls) == 1
    assert prompts.fix_calls[0]["attempt"] == 4


@pytest.mark.anyio
async def test_prepare_module_frozen_contract_inconsistency(tmp_path: Path) -> None:
    """Verify inconsistent frozen contract dependency triggers needs_decision."""
    call_log: list[str] = []
    services, session_factory, _, _, _ = create_test_services(tmp_path, call_log)

    with session_factory() as s:
        # project contract_version is 0
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path), contract_version=0)
        # Contract module exists and is NOT passed
        m_contract = models_core.Module(
            id="m0",
            project_id="p1",
            order_index=0,
            title="Contract",
            kind=ModuleKind.CONTRACT,
            status=ModuleStatus.IN_PROGRESS,
        )
        # Feature module trying to run
        m_feature = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="Feature",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.READY,
        )
        s.add_all([proj, m_contract, m_feature])
        s.commit()

    outcome = await prepare_module(services, "p1", forced_module_id="m1")
    assert outcome.kind == "needs_decision"
    assert "frozen contract" in outcome.reason
