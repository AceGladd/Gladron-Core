"""Comprehensive unit tests for Commander triage console actions, FSM transitions, and audit logging."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.enums import ModuleKind, ModuleStatus, RunState
from app.core.errors import AuthError, StaleStateError, ValidationFailure
from app.core.event_log import EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.ladder import should_halt
from app.core.ports import BranchInfo, RunServices
from app.core.redactor import get_redactor
from app.core.triage import Commander, sanitize_whisper_text
from app.db import models_core
from app.db.base import Base
from app.db.models_ext import Event
from app.db.session import session_scope
from app.llm.prompts import CompiledPrompt
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll, WorkerState


class FakeWorkerPort:
    def __init__(self) -> None:
        self.cancelled_handles: list[DispatchHandle] = []

    async def dispatch(self, task: TaskPackage) -> tuple[str, DispatchHandle]:
        handle = DispatchHandle(
            handle_id="h-1",
            adapter="dummy",
            started_at=datetime.now(UTC),
            pid=1234,
            extra={},
        )
        return "dummy", handle

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        return WorkerPoll(
            state=WorkerState.RUNNING,
            failure_class=None,
            detail="",
            exit_code=None,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        self.cancelled_handles.append(handle)


class FakeCompletionPort:
    def __init__(self) -> None:
        self.cancelled_projects: list[str] = []
        self.watched: list[tuple[Any, ...]] = []
        self.unwatched: list[str] = []

    def watch(self, *args: Any, **kwargs: Any) -> None:
        self.watched.append((*args, *kwargs.values()))

    def unwatch(self, project_id: str) -> None:
        self.unwatched.append(project_id)

    async def wait(self, project_id: str, *, timeout_s: float) -> Any:
        return None

    def cancel_wait(self, project_id: str) -> None:
        self.cancelled_projects.append(project_id)


class FakeGitPort:
    def __init__(self) -> None:
        self.heads: dict[str, str] = {}
        self.resets: list[tuple[str, str]] = []
        self.merges: list[tuple[str, str, str]] = []
        self.tags: list[tuple[str, str, str]] = []
        self.installed_hooks: list[str] = []

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        return BranchInfo(
            branch=f"gladron/mod-{module_id}",
            worktree=Path(f"worktree/{module_id}"),
            checkpoint_tag=f"gladron/checkpoint-{module_id}",
            base_sha="base-sha",
        )

    def head_of(self, project_id: str, branch: str) -> str:
        sha = self.heads.get(branch, "")
        if not sha:
            raise RuntimeError(f"branch {branch} has no head")
        return sha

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
        self.merges.append((project_id, module_id, message))
        return "merge-commit-sha"

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        self.tags.append((project_id, module_id, ref))

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        return []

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
    def task_prompt(self, *args: Any, **kwargs: Any) -> CompiledPrompt:
        return CompiledPrompt("t", "sha", 10, "v1", (), ())

    def fix_prompt(self, *args: Any, **kwargs: Any) -> CompiledPrompt:
        return CompiledPrompt("f", "sha", 10, "v1", (), ())


def setup_commander_env(
    tmp_path: Path,
    *,
    human_resume_attempts: int = 3,
) -> tuple[
    Commander,
    RunServices,
    sessionmaker[Session],
    FakeWorkerPort,
    FakeCompletionPort,
    FakeGitPort,
    list[str],
    list[tuple[Any, ...]],
]:
    """Build a complete test environment with in-memory DB and real FsmStore."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    event_dir = tmp_path / "events"
    event_bus = EventBus()
    event_log = EventLog(event_dir, get_redactor(), event_bus)
    fsm = FsmStore(session_factory, event_log)

    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    git = FakeGitPort()
    prompts = FakePromptPort()

    settings = Settings(human_resume_attempts=human_resume_attempts)

    services = RunServices(
        session_factory=session_factory,
        fsm=fsm,
        event_log=event_log,
        settings_for=lambda _: settings,
        prompts=prompts,
        preflight=None,  # type: ignore[arg-type]  # type check workaround
        git=git,
        worker=worker,
        completion=completion,
        verifier=None,  # type: ignore[arg-type]  # type check workaround
        maps=None,  # type: ignore[arg-type]  # type check workaround
        memory=None,  # type: ignore[arg-type]  # type check workaround
        forensic=None,  # type: ignore[arg-type]  # type check workaround
        slicer=None,  # type: ignore[arg-type]  # type check workaround
        notify=None,  # type: ignore[arg-type]  # type check workaround
        push=None,  # type: ignore[arg-type]  # type check workaround
        clock=lambda: datetime.now(UTC),
        sleep=None,  # type: ignore[arg-type]  # type check workaround
        new_task_id=lambda: "t-1",
    )

    wake_calls: list[str] = []
    rules_calls: list[tuple[Any, ...]] = []

    def mock_wake(project_id: str) -> None:
        wake_calls.append(project_id)

    def mock_rules_adder(*args: Any, **kwargs: Any) -> None:
        rules_calls.append((*args, *kwargs.values()))

    commander = Commander(
        services=services,
        wake=mock_wake,
        rules_adder=mock_rules_adder,
    )

    return (
        commander,
        services,
        session_factory,
        worker,
        completion,
        git,
        wake_calls,
        rules_calls,
    )


def create_project_and_module(
    session_factory: sessionmaker[Session],
    *,
    project_id: str = "p1",
    run_state: RunState = RunState.IDLE,
    run_version: int = 0,
    module_status: ModuleStatus = ModuleStatus.PENDING,
    order_index: int = 1,
    target_repo_path: str = "",
) -> tuple[models_core.Project, models_core.Module]:
    """Helper to persist a Project and an associated Module in the DB."""
    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=project_id,
            name=f"Project {project_id}",
            target_repo_path=target_repo_path or f"/tmp/repos/{project_id}",
            base_branch="main",
            run_state=run_state,
            run_version=run_version,
            settings_json={},
        )
        session.add(proj)
        session.flush()

        mod = models_core.Module(
            id=f"mod-{order_index}",
            project_id=project_id,
            kind=ModuleKind.FEATURE,
            order_index=order_index,
            title=f"Module {order_index}",
            description="Test module",
            acceptance_criteria=["All unit and integration tests must pass cleanly"],
            allowed_paths=["app/"],
            allowed_dependencies=[],
            risk_tags=[],
            status=module_status,
            code_attempts=0,
            human_resume_budget=0,
            manual_override=False,
            branch_name=f"gladron/mod-{order_index}",
        )
        session.add(mod)
        proj.current_module_id = mod.id
        session.commit()
        return proj, mod


# -----------------------------------------------------------------------------
# Tests
# -----------------------------------------------------------------------------


def test_auth_error_without_user_actor(tmp_path: Path) -> None:
    """Every triage command must raise AuthError when actor is missing or not a UserActor."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1")

    # Missing actor
    with pytest.raises(AuthError):
        commander.start("p1")

    # Non-UserActor object
    with pytest.raises(AuthError):
        commander.start("p1", actor="system")  # type: ignore[arg-type]  # type check workaround

    with pytest.raises(AuthError):
        commander.pause("p1", actor=None)

    with pytest.raises(AuthError):
        commander.retry_from_level("p1", 3, actor="bot")  # type: ignore[arg-type]  # type check workaround


def test_start_command_legal_and_illegal(tmp_path: Path) -> None:
    """start() transitions IDLE -> PREPARING; fails from any other state."""
    commander, _, session_factory, _, _, _, wake_calls, _ = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1", run_state=RunState.IDLE)
    actor = UserActor("admin", "api")

    # Legal from IDLE
    res = commander.start("p1", actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert res.message == "started"
    assert "p1" in wake_calls

    # Illegal from PREPARING
    wake_calls.clear()
    res2 = commander.start("p1", actor=actor)
    assert res2.ok is False
    assert res2.state == RunState.PREPARING
    assert "cannot start from PREPARING" in res2.message
    assert len(wake_calls) == 0


def test_pause_and_resume_round_trip(tmp_path: Path) -> None:
    """pause() records settings_json["pause"] and resume() restores previous state."""
    commander, _, session_factory, _, _, _, wake_calls, _ = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1", run_state=RunState.WORKING)
    actor = UserActor("admin", "api")

    # 1. Pause from WORKING
    res_pause = commander.pause("p1", actor=actor)
    assert res_pause.ok is True
    assert res_pause.state == RunState.PAUSED
    assert "p1" in wake_calls

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.run_state == RunState.PAUSED
        assert proj.settings_json.get("pause") == {"reason": "user"}
        assert proj.resume_state == RunState.WORKING

    # 2. Resume restores WORKING
    wake_calls.clear()
    res_resume = commander.resume("p1", actor=actor)
    assert res_resume.ok is True
    assert res_resume.state == RunState.WORKING
    assert "p1" in wake_calls

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.run_state == RunState.WORKING
        assert "pause" not in proj.settings_json


def test_resume_from_blocked_infra(tmp_path: Path) -> None:
    """resume() from BLOCKED_INFRA moves to DISPATCHED if attempt exists else PREPARING."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1", run_state=RunState.BLOCKED_INFRA)
    actor = UserActor("admin", "api")

    # Without attempt -> PREPARING
    res1 = commander.resume("p1", actor=actor)
    assert res1.ok is True
    assert res1.state == RunState.PREPARING

    # Reset to BLOCKED_INFRA with an attempt
    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        proj.run_state = RunState.BLOCKED_INFRA
        proj.run_version = 0
        attempt = models_core.Attempt(
            id="att-1",
            module_id="mod-1",
            number=1,
            passed=False,
        )
        session.add(attempt)
        session.commit()

    res2 = commander.resume("p1", actor=actor)
    assert res2.ok is True
    assert res2.state == RunState.DISPATCHED


def test_approve_idempotency_and_illegal_state(tmp_path: Path) -> None:
    """approve() from AWAITING_APPROVAL -> PREPARING; second call returns already approved."""
    commander, _, session_factory, _, _, _, wake_calls, _ = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1", run_state=RunState.AWAITING_APPROVAL)
    actor = UserActor("admin", "api")

    # First approve call
    res1 = commander.approve("p1", actor=actor)
    assert res1.ok is True
    assert res1.state == RunState.PREPARING
    assert res1.message == "approved"
    assert "p1" in wake_calls

    # Second approve call while in PREPARING (idempotent)
    wake_calls.clear()
    res2 = commander.approve("p1", actor=actor)
    assert res2.ok is True
    assert res2.state == RunState.PREPARING
    assert res2.message == "already approved"

    # Illegal approve call from IDLE
    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        proj.run_state = RunState.IDLE
        session.commit()

    res3 = commander.approve("p1", actor=actor)
    assert res3.ok is False
    assert res3.state == RunState.IDLE
    assert "cannot approve from IDLE" in res3.message


def test_abort_cancels_worker_and_wait_from_all_non_terminal_states(tmp_path: Path) -> None:
    """abort() cancels worker handle and completion wait, transitioning any non-terminal -> ABORTED."""
    non_terminal_states = [
        RunState.IDLE,
        RunState.INCEPTION,
        RunState.PREPARING,
        RunState.DISPATCHED,
        RunState.WORKING,
        RunState.VERIFYING,
        RunState.DIAGNOSING,
        RunState.AWAITING_APPROVAL,
        RunState.PAUSED,
        RunState.BLOCKED_INFRA,
        RunState.HALTED_MAX_ATTEMPTS,
        RunState.HALTED_STALLED,
        RunState.HALTED_POLICY,
    ]

    actor = UserActor("admin", "api")

    for state in non_terminal_states:
        commander, _, session_factory, worker, completion, _, wake_calls, _ = (
            setup_commander_env(tmp_path / state.value)
        )
        create_project_and_module(session_factory, project_id="p1", run_state=state)

        # Store dispatch handle in settings_json
        with session_scope(session_factory) as session:
            proj = session.get(models_core.Project, "p1")
            assert proj is not None
            proj.settings_json = {
                "dispatch": {
                    "handle_id": "h-test",
                    "adapter": "test-adapter",
                    "started_at": datetime.now(UTC).isoformat(),
                    "pid": 555,
                    "extra": {},
                }
            }
            session.commit()

        res = commander.abort("p1", actor=actor)
        assert res.ok is True
        assert res.state == RunState.ABORTED
        assert res.message == "aborted"
        assert len(worker.cancelled_handles) == 1
        assert worker.cancelled_handles[0].handle_id == "h-test"
        assert "p1" in completion.cancelled_projects
        assert "p1" in wake_calls

    # Abort from terminal state returns ok=False
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path / "term")
    create_project_and_module(session_factory, project_id="p1", run_state=RunState.ABORTED)
    res_term = commander.abort("p1", actor=actor)
    assert res_term.ok is False
    assert res_term.state == RunState.ABORTED
    assert "cannot abort from terminal state ABORTED" in res_term.message


def test_retry_from_level_and_exact_resume_counters(tmp_path: Path) -> None:
    """retry_from_level() sets code_attempts=2, budget=3; halts again 3 attempts later at 5."""
    commander, _, session_factory, _, _, _, wake_calls, _ = setup_commander_env(
        tmp_path, human_resume_attempts=3
    )
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_MAX_ATTEMPTS,
        module_status=ModuleStatus.HALTED,
    )
    actor = UserActor("admin", "api")

    # Level validation: must be 2..5
    with pytest.raises(ValidationFailure, match="retry level must be between 2 and 5"):
        commander.retry_from_level("p1", 1, actor=actor)

    with pytest.raises(ValidationFailure, match="retry level must be between 2 and 5"):
        commander.retry_from_level("p1", 6, actor=actor)

    # Valid retry at level 3
    res = commander.retry_from_level("p1", 3, actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert "retrying from level 3" in res.message
    assert "p1" in wake_calls

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.settings_json["forced_level"] == 3
        assert proj.settings_json["first_after_resume"] is True

        mod = session.get(models_core.Module, "mod-1")
        assert mod is not None
        # resume_code_attempts(3) == 2, budget == 3
        assert mod.code_attempts == 2
        assert mod.human_resume_budget == 3
        assert mod.status == ModuleStatus.IN_PROGRESS

        # Simulate 3 attempts failing:
        # attempt 1: code_attempts becomes 3 -> should_halt(3) False
        # attempt 2: code_attempts becomes 4 -> should_halt(4) False
        # attempt 3: code_attempts becomes 5 -> should_halt(5) True (circuit breaker halt!)
        assert should_halt(2 + 1) is False
        assert should_halt(2 + 2) is False
        assert should_halt(2 + 3) is True


def test_whisper_sanitization_storage_and_level_3(tmp_path: Path) -> None:
    """whisper() removes code fences, redacts secrets, clamps to <= 500 chars, and retries at level 3."""
    # Test pure sanitizer
    dirty = "```python\ndef helper():\n```\nHere is a hint: ```please solve it```"
    cleaned = sanitize_whisper_text(dirty)
    assert "```" not in cleaned
    assert "Here is a hint: please solve it" in cleaned

    # Very long text
    long_text = "a" * 600
    clamped = sanitize_whisper_text(long_text)
    assert len(clamped) == 500

    # Test via Commander
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_STALLED,
        module_status=ModuleStatus.HALTED,
    )
    actor = UserActor("admin", "api")

    res = commander.whisper("p1", "```fix the syntax error```", actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert "whisper saved" in res.message

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.settings_json["whisper"] == "fix the syntax error"
        assert proj.settings_json["forced_level"] == 3
        assert proj.settings_json["first_after_resume"] is True


def test_time_machine_resets_branch_and_defaults_to_level_4(tmp_path: Path) -> None:
    """time_machine() calls git.reset_to_checkpoint and defaults to level 4."""
    commander, _, session_factory, _, _, git, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_POLICY,
        module_status=ModuleStatus.HALTED,
    )
    actor = UserActor("admin", "api")

    # Call without explicit level -> defaults to 4
    res = commander.time_machine("p1", actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert "level 4" in res.message

    assert len(git.resets) == 1
    assert git.resets[0] == ("p1", "mod-1")

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.settings_json["forced_level"] == 4
        assert proj.settings_json["first_after_resume"] is True


def test_manual_fix_continue_flags(tmp_path: Path) -> None:
    """manual_fix_continue() flags manual_commit=True and moves HALTED_* -> PREPARING."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_MAX_ATTEMPTS,
        module_status=ModuleStatus.HALTED,
    )
    actor = UserActor("admin", "api")

    res = commander.manual_fix_continue("p1", actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert "manual fix registered" in res.message

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.settings_json["manual_commit"] is True
        assert proj.settings_json["first_after_resume"] is True


def test_force_pass_validation_audit_and_auto_pilot_disable(tmp_path: Path) -> None:
    """force_pass requires >=20 chars, merges, audits, disables auto-pilot, and refuses if no head."""
    commander, _, session_factory, _, _, git, _, _ = setup_commander_env(tmp_path)

    # Set up brain store
    brain_dir = tmp_path / "brain"
    brain = BrainStore(brain_dir)
    commander._brain_for = lambda _: brain

    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_MAX_ATTEMPTS,
        module_status=ModuleStatus.HALTED,
        target_repo_path=str(tmp_path / "repo"),
    )
    actor = UserActor("admin", "api")

    # Short reason (< 20 chars) -> ValidationFailure
    with pytest.raises(ValidationFailure, match="at least 20 characters"):
        commander.force_pass("p1", "too short", actor=actor)

    # Branch head missing -> ok=False and nothing marked
    res_no_head = commander.force_pass(
        "p1", "A very long detailed reason that exceeds 20 characters", actor=actor
    )
    assert res_no_head.ok is False
    assert "branch head for 'gladron/mod-1' does not exist" in res_no_head.message

    # Now configure branch head in git port
    git.heads["gladron/mod-1"] = "head-sha-1234"

    # Set auto_pilot = True initially
    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        proj.auto_pilot = True
        session.commit()

    # Successful force pass
    valid_reason = "Manually verified through independent security audit and external review."
    res = commander.force_pass("p1", valid_reason, actor=actor)
    assert res.ok is True
    # With no other modules, transitions HALTED -> PREPARING -> COMPLETED
    assert res.state == RunState.COMPLETED
    assert len(git.merges) == 1

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.auto_pilot is False
        assert proj.settings_json.get("override_unacknowledged") is True

        mod = session.get(models_core.Module, "mod-1")
        assert mod is not None
        assert mod.status == ModuleStatus.PASSED
        assert mod.manual_override is True
        assert mod.passed_ref == "merge-commit-sha"

        # Check force_pass event in Event table
        ev = (
            session.query(Event)
            .filter(Event.project_id == "p1", Event.type == "force_pass")
            .first()
        )
        assert ev is not None
        assert ev.payload_json["reason"] == valid_reason
        assert ev.payload_json["actor"] == "admin"

    # Check Journal.md in brain
    journal_text = brain.read_text("Journal.md")
    assert "force-passed by admin" in journal_text
    assert valid_reason in journal_text

    # Acknowledge override
    res_ack = commander.acknowledge_override("p1", actor=actor)
    assert res_ack.ok is True
    assert res_ack.message == "override acknowledged"

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert "override_unacknowledged" not in proj.settings_json


def test_skip_module_and_blocking_dependents_reported(tmp_path: Path) -> None:
    """skip_module() marks module SKIPPED, reports dependent modules in message, and resumes."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_MAX_ATTEMPTS,
        module_status=ModuleStatus.HALTED,
        order_index=1,
    )

    # Add a dependent module mod-2
    with session_scope(session_factory) as session:
        mod2 = models_core.Module(
            id="mod-2",
            project_id="p1",
            kind=ModuleKind.FEATURE,
            order_index=2,
            title="Module 2 Dependent",
            description="",
            status=ModuleStatus.PENDING,
            code_attempts=0,
            human_resume_budget=0,
        )
        session.add(mod2)
        session.flush()

        dep = models_core.ModuleDependency(
            module_id="mod-2",
            depends_on_module_id="mod-1",
        )
        session.add(dep)
        session.commit()

    actor = UserActor("admin", "api")
    res = commander.skip_module("p1", "Out of current scope", actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert "module 1 skipped" in res.message
    assert "Module 2 Dependent" in res.message

    with session_scope(session_factory) as session:
        mod1 = session.get(models_core.Module, "mod-1")
        assert mod1 is not None
        assert mod1.status == ModuleStatus.SKIPPED


def test_edit_module_and_retry_starts_fresh_cycle(tmp_path: Path) -> None:
    """edit_module_and_retry() applies patch and resets code_attempts=0 for a fresh cycle."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_MAX_ATTEMPTS,
        module_status=ModuleStatus.HALTED,
    )
    actor = UserActor("admin", "api")

    patch = {
        "title": "Updated Title for Module",
        "description": "Updated description with new constraints",
    }
    res = commander.edit_module_and_retry("p1", patch, actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert "restarting fresh cycle at level 2" in res.message

    with session_scope(session_factory) as session:
        mod = session.get(models_core.Module, "mod-1")
        assert mod is not None
        assert mod.title == "Updated Title for Module"
        assert mod.description == "Updated description with new constraints"
        assert mod.code_attempts == 0  # Fresh cycle!
        assert mod.status == ModuleStatus.IN_PROGRESS

        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.settings_json["forced_level"] == 2


def test_toggle_auto_pilot_and_confirmation(tmp_path: Path) -> None:
    """toggle_auto_pilot() requires confirm=True when enabling, and blocks if override unacknowledged."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1")
    actor = UserActor("admin", "api")

    # Enabling without confirm -> ValidationFailure
    with pytest.raises(ValidationFailure, match="explicit confirmation"):
        commander.toggle_auto_pilot("p1", True, actor=actor, confirm=False)

    # Enabling with confirm
    res1 = commander.toggle_auto_pilot("p1", True, actor=actor, confirm=True)
    assert res1.ok is True
    assert res1.message == "auto-pilot enabled"

    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        assert proj.auto_pilot is True

    # Blocked if override_unacknowledged is set
    with session_scope(session_factory) as session:
        proj = session.get(models_core.Project, "p1")
        assert proj is not None
        proj.settings_json = {"override_unacknowledged": True}
        proj.auto_pilot = False
        session.commit()

    with pytest.raises(ValidationFailure, match="unacknowledged manual override"):
        commander.toggle_auto_pilot("p1", True, actor=actor, confirm=True)


def test_command_event_emitted_before_state_transition(tmp_path: Path) -> None:
    """Verify each command appends its 'command' event BEFORE the FSM transition event."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1", run_state=RunState.IDLE)
    actor = UserActor("admin", "api")

    res = commander.start("p1", actor=actor)
    assert res.ok is True

    # Query events ordered by seq
    with session_scope(session_factory) as session:
        events = (
            session.query(Event)
            .filter(Event.project_id == "p1")
            .order_by(Event.seq.asc())
            .all()
        )
        assert len(events) >= 2
        # Event 1 must be command
        assert events[0].type == "command"
        assert events[0].payload_json["name"] == "start"
        assert events[0].payload_json["actor"] == "admin"

        # Event 2 must be run_state_changed
        assert events[1].type == "run_state_changed"
        assert events[1].payload_json["from"] == "IDLE"
        assert events[1].payload_json["to"] == "PREPARING"


def test_stale_version_race_advances_once(tmp_path: Path) -> None:
    """Two concurrent approve calls seeing the same version only advance once."""
    commander, services, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory, project_id="p1", run_state=RunState.AWAITING_APPROVAL, run_version=0
    )
    actor = UserActor("admin", "api")

    # First call advances from version 0 to 1
    res1 = commander.approve("p1", actor=actor)
    assert res1.ok is True
    assert res1.state == RunState.PREPARING

    # Attempt transition with stale expected_version=0 directly
    with pytest.raises(StaleStateError):
        services.fsm.transition(
            "p1",
            RunState.PREPARING,
            expected_version=0,  # Stale! Version is now 1
            reason="concurrent approve",
        )


def test_add_rule_delegation(tmp_path: Path) -> None:
    """add_rule() delegates to configured rules_adder callback, or raises ValidationFailure if None."""
    commander, _, session_factory, _, _, _, wake_calls, rules_calls = setup_commander_env(tmp_path)
    create_project_and_module(session_factory, project_id="p1", run_state=RunState.HALTED_MAX_ATTEMPTS)
    actor = UserActor("admin", "api")

    # With rules_adder configured
    res = commander.add_rule("p1", "Never use raw pointers", reason="Security", scope="all", actor=actor)
    assert res.ok is True
    assert res.message == "rule added"
    assert len(rules_calls) == 1
    assert "p1" in wake_calls

    # Without rules_adder
    commander._rules_adder = None
    with pytest.raises(ValidationFailure, match="no rules adder configured"):
        commander.add_rule("p1", "Some rule", actor=actor)


def test_time_machine_with_edited_spec(tmp_path: Path) -> None:
    """time_machine() applies optional edited_spec through PlanModule validator."""
    commander, _, session_factory, _, _, git, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_MAX_ATTEMPTS,
        module_status=ModuleStatus.HALTED,
    )
    actor = UserActor("admin", "api")

    patch = {
        "title": "Module 1 Redesigned",
        "description": "Redesigned module description with new requirements",
    }
    res = commander.time_machine("p1", level=5, edited_spec=patch, actor=actor)
    assert res.ok is True
    assert res.state == RunState.PREPARING
    assert "retrying from level 5" in res.message
    assert len(git.resets) == 1

    with session_scope(session_factory) as session:
        mod = session.get(models_core.Module, "mod-1")
        assert mod is not None
        assert mod.title == "Module 1 Redesigned"
        assert mod.description == "Redesigned module description with new requirements"


def test_force_pass_with_remaining_modules_transitions_to_preparing(tmp_path: Path) -> None:
    """force_pass() transitions to PREPARING when unfinished modules remain in the project."""
    commander, _, session_factory, _, _, git, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory,
        project_id="p1",
        run_state=RunState.HALTED_MAX_ATTEMPTS,
        module_status=ModuleStatus.HALTED,
        order_index=1,
    )

    # Add second pending module
    with session_scope(session_factory) as session:
        mod2 = models_core.Module(
            id="mod-2",
            project_id="p1",
            kind=ModuleKind.FEATURE,
            order_index=2,
            title="Module 2 Pending",
            description="",
            status=ModuleStatus.PENDING,
            code_attempts=0,
            human_resume_budget=0,
        )
        session.add(mod2)
        session.commit()

    git.heads["gladron/mod-1"] = "head-sha-1234"
    actor = UserActor("admin", "api")

    res = commander.force_pass(
        "p1",
        "Extensive manual verification by external security audit team.",
        actor=actor,
    )
    assert res.ok is True
    assert res.state == RunState.PREPARING  # NOT COMPLETED, because mod-2 is pending!


def test_whisper_empty_text_raises_validation_failure(tmp_path: Path) -> None:
    """whisper() raises ValidationFailure if text is empty after fence stripping."""
    commander, _, session_factory, _, _, _, _, _ = setup_commander_env(tmp_path)
    create_project_and_module(
        session_factory, project_id="p1", run_state=RunState.HALTED_MAX_ATTEMPTS
    )
    actor = UserActor("admin", "api")

    with pytest.raises(ValidationFailure, match="whisper text cannot be empty"):
        commander.whisper("p1", "   ``` ```   ", actor=actor)

