"""Tests for work phase execution, worker dispatch, polling, and signal detection."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.enums import FailureClass
from app.core.errors import ExecError
from app.core.ports import (
    BranchInfo,
    CompletionResult,
    RunServices,
)
from app.core.steps_work import run_work
from app.db import models_core
from app.db.base import Base
from app.git.completion import CompletionSignal
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll, WorkerState


class FakeGitPort:
    def __init__(self, current_head: str = "base-sha-1234") -> None:
        self.current_head = current_head
        self.head_calls: list[str] = []

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        return BranchInfo(
            branch=f"gladron/mod-{module_id}",
            worktree=Path(f"worktree/{module_id}"),
            checkpoint_tag=f"gladron/checkpoint-{module_id}",
            base_sha="base-sha-1234",
        )

    def head_of(self, project_id: str, branch: str) -> str:
        self.head_calls.append(branch)
        return self.current_head

    def reset_to_checkpoint(self, project_id: str, module_id: str) -> str:
        return self.current_head

    def merge(self, project_id: str, module_id: str, *, strategy: str, message: str) -> str:
        return self.current_head

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        self.head_calls.append(f"tag:{ref}")

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        return []

    def hooks_ok(self, project_id: str) -> bool:
        return True

    def install_hooks(self, project_id: str) -> None:
        self.head_calls.append("install_hooks")

    def commit_brain_files(self, project_id: str, files: Mapping[str, str], message: str) -> str | None:
        return None


class FakeWorkerPort:
    def __init__(self) -> None:
        self.dispatch_calls: list[TaskPackage] = []
        self.cancel_calls: list[DispatchHandle] = []
        self.dispatch_errors: list[Exception] = []
        self.poll_queue: list[WorkerPoll] = []
        self.next_handle_num = 1

    async def dispatch(self, task: TaskPackage) -> tuple[str, DispatchHandle]:
        self.dispatch_calls.append(task)
        if self.dispatch_errors:
            err = self.dispatch_errors.pop(0)
            raise err

        handle = DispatchHandle(
            handle_id=f"handle-{self.next_handle_num}",
            adapter="fake_worker",
            started_at=datetime(2026, 11, 2, 22, 0, tzinfo=UTC),
            pid=1234,
            extra={},
        )
        self.next_handle_num += 1
        return ("fake_worker", handle)

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        if self.poll_queue:
            return self.poll_queue.pop(0)
        return WorkerPoll(
            state=WorkerState.RUNNING,
            failure_class=None,
            detail="still running",
            exit_code=None,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        self.cancel_calls.append(handle)


class FakeCompletionPort:
    def __init__(self) -> None:
        self.watched: list[dict[str, Any]] = []
        self.unwatched: list[str] = []
        self.cancel_wait_calls: list[str] = []
        self.wait_queue: list[CompletionResult | None] = []

    def watch(
        self,
        *,
        project_id: str,
        worktree: Path,
        module_order: int,
        attempt: int,
        branch: str,
        baseline_sha: str,
    ) -> None:
        self.watched.append(
            {
                "project_id": project_id,
                "worktree": worktree,
                "module_order": module_order,
                "attempt": attempt,
                "branch": branch,
                "baseline_sha": baseline_sha,
            }
        )

    def unwatch(self, project_id: str) -> None:
        self.unwatched.append(project_id)

    async def wait(self, project_id: str, *, timeout_s: float) -> CompletionResult:
        if self.wait_queue:
            item = self.wait_queue.pop(0)
            if item is not None:
                return item
        ev = asyncio.Event()
        await ev.wait()
        return CompletionResult(kind="timeout", commit_sha=None, signals=())

    def cancel_wait(self, project_id: str) -> None:
        self.cancel_wait_calls.append(project_id)


def build_test_harness(
    tmp_path: Path,
    git: FakeGitPort,
    worker: FakeWorkerPort,
    completion: FakeCompletionPort,
    sleep_delays: list[float],
) -> tuple[RunServices, sessionmaker[Session], Callable[[], datetime]]:
    """Build in-memory database and test RunServices container."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    clock_time = datetime(2026, 11, 2, 22, 0, tzinfo=UTC)

    async def fake_sleep(duration: float) -> None:
        sleep_delays.append(duration)
        await asyncio.sleep(0)

    settings = Settings()

    services = RunServices(
        session_factory=session_factory,
        fsm=None,  # type: ignore[arg-type]  # type check workaround
        event_log=None,  # type: ignore[arg-type]  # type check workaround
        settings_for=lambda pid: settings,
        prompts=None,  # type: ignore[arg-type]  # type check workaround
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
        clock=lambda: clock_time,
        sleep=fake_sleep,
        new_task_id=lambda: "t-1",
    )

    return services, session_factory, lambda: clock_time


def make_task_and_branch(tmp_path: Path, module_id: str = "mod-1") -> tuple[TaskPackage, BranchInfo]:
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)
    branch = BranchInfo(
        branch=f"gladron/{module_id}",
        worktree=worktree,
        checkpoint_tag=f"gladron/checkpoint-{module_id}",
        base_sha="base-sha-1234",
    )
    task = TaskPackage(
        task_id="task-1",
        project_id="p1",
        module_id=module_id,
        module_order=1,
        attempt=1,
        prompt_text="# Prompt",
        prompt_path=worktree / "prompt.md",
        cwd=worktree,
        timeout_s=3600.0,
        handoff_path=worktree / "handoff.json",
        context_sha256="sha-prompt",
        branch=branch.branch,
    )
    return task, branch


@pytest.mark.anyio
async def test_run_work_happy_path(tmp_path: Path) -> None:
    """Verify happy path detects completion signal and returns completed with commit SHA."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # Signal with commit SHA ready in completion port
    completion.wait_queue.append(
        CompletionResult(kind="signal", commit_sha="commit-sha-9999", signals=())
    )

    outcome = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)

    assert outcome.kind == "completed"
    assert outcome.commit_sha == "commit-sha-9999"
    assert outcome.adapter == "fake_worker"
    assert "p1" in completion.unwatched

    # Verify adapter was recorded on Attempt row
    with session_factory() as s:
        a = s.query(models_core.Attempt).filter(models_core.Attempt.id == "att-1").one()
        assert a.worker_adapter == "fake_worker"


@pytest.mark.anyio
async def test_run_work_quota_at_dispatch(tmp_path: Path) -> None:
    """Verify quota ExecError at dispatch returns quota_paused with parsed and capped resume_at."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, clock_fn = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # Quota error with retry_after_s = 300
    worker.dispatch_errors.append(
        ExecError(
            "Rate limit reached",
            details={"failure_class": "QUOTA", "retry_after_s": 300, "adapter": "agy"},
        )
    )

    outcome = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)

    assert outcome.kind == "quota_paused"
    assert outcome.resume_at == clock_fn() + timedelta(seconds=300)
    assert outcome.adapter == "agy"
    assert "p1" in completion.unwatched

    # Test quota cap at 24 hours (86400s)
    worker.dispatch_errors.append(
        ExecError(
            "Exceeded limit",
            details={"failure_class": "QUOTA", "retry_after_s": 200000, "adapter": "agy"},
        )
    )
    outcome_capped = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)
    assert outcome_capped.resume_at == clock_fn() + timedelta(seconds=86400)


@pytest.mark.anyio
async def test_run_work_infra_failures_at_dispatch(tmp_path: Path) -> None:
    """Verify infra failures at dispatch are retried with backoffs 1, 2, 4s then return infra_blocked."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # 4 consecutive infra errors: 1 initial + 3 retries
    for _ in range(4):
        worker.dispatch_errors.append(
            ExecError("Host unreachable", details={"failure_class": "INFRA", "adapter": "cli_worker"})
        )

    outcome = await run_work(
        services, "p1", "mod-1", task, branch, attempt_number=1, max_infra_retries=3
    )

    assert outcome.kind == "infra_blocked"
    assert outcome.infra_failures == 4
    # Exact backoff sleep calls: 1.0, 2.0, 4.0
    assert sleep_delays == [1.0, 2.0, 4.0]
    assert "p1" in completion.unwatched


@pytest.mark.anyio
async def test_run_work_poll_reported_infra_failure(tmp_path: Path) -> None:
    """Verify poll-reported INFRA failure triggers backoff and re-dispatch within budget."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # First attempt: poll reports INFRA failure
    worker.poll_queue.append(
        WorkerPoll(
            state=WorkerState.FAILED,
            failure_class=FailureClass.INFRA,
            detail="Worker container crashed unexpectedly",
            exit_code=137,
            output_tail="",
        )
    )

    # First attempt: completion.wait waits while poller reports failure;
    # Second attempt: completion signal is ready
    completion.wait_queue.append(None)
    completion.wait_queue.append(
        CompletionResult(kind="signal", commit_sha="commit-after-infra-re-dispatch", signals=())
    )

    outcome = await run_work(
        services, "p1", "mod-1", task, branch, attempt_number=1, max_infra_retries=3
    )

    assert outcome.kind == "completed"
    assert outcome.commit_sha == "commit-after-infra-re-dispatch"
    # Backoff sleep of 1.0 plus poller sleep 10.0
    assert 1.0 in sleep_delays
    assert len(worker.cancel_calls) == 1


@pytest.mark.anyio
async def test_run_work_poll_reported_quota(tmp_path: Path) -> None:
    """Verify poll-reported QUOTA failure cancels worker and returns quota_paused."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    worker.poll_queue.append(
        WorkerPoll(
            state=WorkerState.FAILED,
            failure_class=FailureClass.QUOTA,
            detail="Tokens exhausted",
            exit_code=1,
            output_tail="",
        )
    )

    outcome = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)

    assert outcome.kind == "quota_paused"
    assert len(worker.cancel_calls) == 1
    assert "p1" in completion.unwatched


@pytest.mark.anyio
async def test_run_work_worker_crashed_other_class(tmp_path: Path) -> None:
    """Verify worker crash with non-infra non-quota failure class returns worker_failed."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    worker.poll_queue.append(
        WorkerPoll(
            state=WorkerState.FAILED,
            failure_class=FailureClass.CODE,
            detail="Process terminated with SIGSEGV",
            exit_code=139,
            output_tail="",
        )
    )

    outcome = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)

    assert outcome.kind == "worker_failed"
    assert outcome.detail == "Process terminated with SIGSEGV"
    assert len(worker.cancel_calls) == 1


@pytest.mark.anyio
async def test_run_work_finished_without_signal_probe_finds_commit(tmp_path: Path) -> None:
    """Verify FINISHED without signal triggers probe and returns completed when marker commit found."""
    sleep_delays: list[float] = []
    git = FakeGitPort(current_head="new-marker-sha-8888")
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # Adapter reports FINISHED
    worker.poll_queue.append(
        WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="Task finished successfully",
            exit_code=0,
            output_tail="",
        )
    )

    outcome = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)

    assert outcome.kind == "completed"
    assert outcome.commit_sha == "new-marker-sha-8888"
    assert 60.0 in sleep_delays


@pytest.mark.anyio
async def test_run_work_handoff_only_signal(tmp_path: Path) -> None:
    """Verify handoff-only signal waits for 30s grace period then returns commit_sha=None."""
    sleep_delays: list[float] = []
    git = FakeGitPort(current_head="base-sha-1234")  # Head does not change
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # Signal without a commit sha
    handoff_sig = CompletionSignal(
        project_id="p1",
        module_order=1,
        attempt=1,
        kind="handoff",
        commit_sha=None,
        detected_at=datetime(2026, 11, 2, 22, 0, tzinfo=UTC),
        dedupe_key="k1",
    )
    completion.wait_queue.append(
        CompletionResult(kind="signal", commit_sha=None, signals=(handoff_sig,))
    )

    outcome = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)

    assert outcome.kind == "completed"
    assert outcome.commit_sha is None
    assert outcome.detail == "handoff without commit"
    assert 30.0 in sleep_delays


@pytest.mark.anyio
async def test_run_work_stall_retry_then_success(tmp_path: Path) -> None:
    """Verify stalled wait triggers one retry and returns completed if second attempt succeeds."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # First wait stalls; second wait returns signal
    completion.wait_queue.append(CompletionResult(kind="stalled", commit_sha=None, signals=()))
    completion.wait_queue.append(
        CompletionResult(kind="signal", commit_sha="commit-sha-after-stall", signals=())
    )

    outcome = await run_work(
        services, "p1", "mod-1", task, branch, attempt_number=1, stall_retries=1
    )

    assert outcome.kind == "completed"
    assert outcome.commit_sha == "commit-sha-after-stall"
    # Worker was cancelled on first stall
    assert len(worker.cancel_calls) == 1
    # Two dispatches occurred
    assert len(worker.dispatch_calls) == 2


@pytest.mark.anyio
async def test_run_work_two_stalls_returns_stalled(tmp_path: Path) -> None:
    """Verify two consecutive stalls exceed stall_retries=1 and return stalled outcome."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # Two consecutive stalls
    completion.wait_queue.append(CompletionResult(kind="stalled", commit_sha=None, signals=()))
    completion.wait_queue.append(CompletionResult(kind="stalled", commit_sha=None, signals=()))

    outcome = await run_work(
        services, "p1", "mod-1", task, branch, attempt_number=1, stall_retries=1
    )

    assert outcome.kind == "stalled"
    assert len(worker.cancel_calls) == 2


@pytest.mark.anyio
async def test_run_work_cancelled(tmp_path: Path) -> None:
    """Verify cancelled wait outcome cancels worker and returns cancelled."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att = models_core.Attempt(id="att-1", module_id="mod-1", number=1, ladder_level=1)
        s.add_all([proj, mod, att])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    completion.wait_queue.append(CompletionResult(kind="cancelled", commit_sha=None, signals=()))

    outcome = await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)

    assert outcome.kind == "cancelled"
    assert len(worker.cancel_calls) == 1
    assert "p1" in completion.unwatched


@pytest.mark.anyio
async def test_run_work_unwatch_always_called_on_exception(tmp_path: Path) -> None:
    """Verify completion.unwatch is called in finally block even if unexpected exception occurs."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, _, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # Inject unexpected non-ExecError during dispatch
    async def bad_dispatch(t: TaskPackage) -> tuple[str, DispatchHandle]:
        raise RuntimeError("Catastrophic disk corruption")

    worker.dispatch = bad_dispatch  # type: ignore[assignment]  # type check workaround

    outcome = await run_work(
        services, "p1", "mod-1", task, branch, attempt_number=1, max_infra_retries=0
    )
    assert outcome.kind == "infra_blocked"
    assert "p1" in completion.unwatched


@pytest.mark.anyio
async def test_run_work_baseline_sha_selection(tmp_path: Path) -> None:
    """Verify first attempt uses base sha, fix attempt uses previous commit, level 4 restart uses base sha."""
    sleep_delays: list[float] = []
    git = FakeGitPort()
    worker = FakeWorkerPort()
    completion = FakeCompletionPort()
    services, session_factory, _ = build_test_harness(tmp_path, git, worker, completion, sleep_delays)

    with session_factory() as s:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path))
        mod = models_core.Module(id="mod-1", project_id="p1", order_index=1, title="M1")
        att1 = models_core.Attempt(
            id="att-1",
            module_id="mod-1",
            number=1,
            ladder_level=1,
            commit_sha="commit-from-att1",
        )
        att2 = models_core.Attempt(
            id="att-2",
            module_id="mod-1",
            number=2,
            ladder_level=2,
        )
        att4 = models_core.Attempt(
            id="att-4",
            module_id="mod-1",
            number=4,
            ladder_level=4,  # Restart
        )
        s.add_all([proj, mod, att1, att2, att4])
        s.commit()

    task, branch = make_task_and_branch(tmp_path, "mod-1")

    # Attempt 1: should watch with branch.base_sha ("base-sha-1234")
    completion.wait_queue.append(
        CompletionResult(kind="signal", commit_sha="commit-sha-att1", signals=())
    )
    await run_work(services, "p1", "mod-1", task, branch, attempt_number=1)
    assert completion.watched[-1]["baseline_sha"] == "base-sha-1234"

    # Attempt 2 (fix): should watch with previous commit ("commit-from-att1")
    completion.wait_queue.append(
        CompletionResult(kind="signal", commit_sha="commit-sha-att2", signals=())
    )
    await run_work(services, "p1", "mod-1", task, branch, attempt_number=2)
    assert completion.watched[-1]["baseline_sha"] == "commit-from-att1"

    # Attempt 4 (level 4 restart): should watch with branch.base_sha
    completion.wait_queue.append(
        CompletionResult(kind="signal", commit_sha="commit-sha-att4", signals=())
    )
    await run_work(services, "p1", "mod-1", task, branch, attempt_number=4)
    assert completion.watched[-1]["baseline_sha"] == "base-sha-1234"
