"""Unit tests for wiring adapters connecting run loop ports to concrete subsystem implementations."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapResult
from app.core.config import Settings
from app.core.enums import ModuleKind, ModuleStatus
from app.core.ports import RunServices
from app.core.safe_exec import ExecResult
from app.core.wiring import (
    RealCompletionPort,
    RealForensicPort,
    RealGitPort,
    RealMapPort,
    RealMemoryPort,
    RealNotifyPort,
    RealPreflightPort,
    RealPromptPort,
    RealSlicePort,
    RealVerifierPort,
    RealWorkerPort,
    build_run_services,
)
from app.db import models_core
from app.db.base import Base
from app.git.completion import CompletionSignal
from app.llm.forensic import ForensicLite, VerifiedForensic
from app.llm.preflight import PreflightReport
from app.llm.prompts import CompiledPrompt, FixReport
from app.llm.slicer import SliceProposal
from app.memory.brain_store import BrainStore
from app.notify.base import build_notification
from app.pipeline.gates.g6r_redteam import RedTeamTest
from app.pipeline.report import VerificationOutcome
from app.pipeline.verifier import VerifyRequest
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll, WorkerState


def _setup_db() -> sessionmaker[Session]:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def test_real_prompt_port() -> None:
    compiler = MagicMock()
    prompt = CompiledPrompt(
        text="prompt text",
        sha256="abc",
        tokens=100,
        template_version="1.0",
        sections=(),
        truncated_sections=(),
    )
    compiler.build_task_prompt.return_value = prompt
    compiler.build_fix_prompt.return_value = prompt

    port = RealPromptPort(compiler)
    res_task = port.task_prompt("p1", "m1", attempt=1, preflight_notes=["note"])
    assert res_task == prompt
    compiler.build_task_prompt.assert_called_once_with(
        project_id="p1",
        module_id="m1",
        attempt=1,
        preflight_notes=["note"],
    )

    fix_report = FixReport(
        findings_markdown="markdown",
        test_output_tail="test tail",
        forensic=None,
        lessons=(),
        do_not=(),
        whisper=None,
        preserve_note=None,
    )
    res_fix = port.fix_prompt("p1", "m1", attempt=2, ladder_level=2, report=fix_report)
    assert res_fix == prompt
    compiler.build_fix_prompt.assert_called_once_with(
        project_id="p1",
        module_id="m1",
        attempt=2,
        ladder_level=2,
        report=fix_report,
    )


@pytest.mark.asyncio
async def test_real_preflight_port(tmp_path: Path) -> None:
    pid = "a" * 32
    session_factory = _setup_db()
    with session_factory() as session:
        proj = models_core.Project(id=pid, name="Proj", target_repo_path=str(tmp_path), base_branch="main")
        mod = models_core.Module(
            id="m1",
            project_id=pid,
            order_index=1,
            title="Mod 1",
            kind=ModuleKind.FEATURE,
            description="desc",
            status=ModuleStatus.PENDING,
        )
        session.add_all([proj, mod])
        session.commit()

    brain = BrainStore(tmp_path / "brain")
    port = RealPreflightPort(
        session_factory=session_factory,
        repo_for=lambda _: tmp_path,
        brain_for=lambda _: brain,
    )

    report = await port.run(pid, "m1", prompt_tokens=500)
    assert isinstance(report, PreflightReport)
    assert isinstance(report.passed, bool)


def test_real_git_port(tmp_path: Path) -> None:
    session_factory = _setup_db()
    pid = "0" * 31 + "1"
    with session_factory() as session:
        proj = models_core.Project(id=pid, name="Proj", target_repo_path=str(tmp_path), base_branch="main")
        mod = models_core.Module(
            id="m1",
            project_id=pid,
            order_index=1,
            title="Mod 1",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.PENDING,
        )
        session.add_all([proj, mod])
        session.commit()

    git_dir = tmp_path / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    repo = MagicMock()
    repo.path = tmp_path
    repo.git_common_dir.return_value = git_dir
    repo.run.return_value = ExecResult(
        args=("git",),
        returncode=0,
        stdout="main\n",
        stderr="",
        timed_out=False,
        truncated=False,
        duration_s=0.01,
    )
    repo.rev_parse.return_value = "sha1234"

    port = RealGitPort(
        session_factory=session_factory,
        repo_for=lambda _: repo,
        worktrees_dir_for=lambda _: tmp_path / "worktrees",
    )

    branch_info = port.prepare_branch(pid, "m1")
    assert branch_info.branch == "gladron/mod-1"
    assert branch_info.base_sha == "sha1234"
    assert branch_info.checkpoint_tag == "gladron/chk-1-0"

    head = port.head_of(pid, "main")
    assert head == "sha1234"

    reset_sha = port.reset_to_checkpoint(pid, "m1")
    assert reset_sha == "sha1234"

    merge_sha = port.merge(pid, "m1", strategy="squash", message="merge m1")
    assert merge_sha == "sha1234"

    port.tag_passed(pid, "m1", "sha1234")
    repo.run.assert_any_call("tag", "-f", "gladron/pass-1", "sha1234")

    repo.run.return_value = ExecResult(
        args=("git",),
        returncode=0,
        stdout="file1.py\nfile2.py\n",
        stderr="",
        timed_out=False,
        truncated=False,
        duration_s=0.01,
    )
    changed = port.changed_files(pid, "base", "head")
    assert changed == ["file1.py", "file2.py"]


@pytest.mark.asyncio
async def test_real_worker_port() -> None:
    registry = MagicMock()
    adapter = MagicMock()
    adapter.name = "cli_adapter"
    handle = DispatchHandle(
        handle_id="h1",
        adapter="cli_adapter",
        started_at=datetime.now(UTC),
        pid=100,
        extra={},
    )
    registry.dispatch_with_fallback = AsyncMock(return_value=(adapter, handle))
    registry._adapters = {"cli_adapter": adapter}

    port = RealWorkerPort(registry)

    task = TaskPackage(
        task_id="t1",
        project_id="p1",
        module_id="m1",
        module_order=1,
        attempt=1,
        prompt_text="do work",
        prompt_path=Path("/tmp/prompt.md"),
        cwd=Path("/tmp/repo"),
        timeout_s=60.0,
        handoff_path=Path("/tmp/handoff.json"),
        context_sha256="abc",
        branch="gladron/mod-1",
    )
    name, res_handle = await port.dispatch(task)
    assert name == "cli_adapter"
    assert res_handle == handle
    registry.dispatch_with_fallback.assert_called_once_with(task, max_infra_retries=0)

    poll_result = WorkerPoll(
        state=WorkerState.FINISHED,
        failure_class=None,
        detail="ok",
        exit_code=0,
        output_tail="done",
    )
    adapter.poll = AsyncMock(return_value=poll_result)
    res_poll = await port.poll(handle)
    assert res_poll == poll_result

    adapter.cancel = AsyncMock()
    await port.cancel(handle)
    adapter.cancel.assert_called_once_with(handle)


@pytest.mark.asyncio
async def test_real_completion_port(tmp_path: Path) -> None:
    detector = MagicMock()
    repo = MagicMock()
    repo.git_common_dir.return_value = tmp_path

    port = RealCompletionPort(
        detector=detector,
        repo_for=lambda _: repo,
        poll_interval_s=100.0,
    )

    port.watch(
        project_id="p1",
        worktree=tmp_path / "wt",
        module_order=1,
        attempt=1,
        branch="gladron/mod-1",
        baseline_sha="base123",
    )
    detector.watch.assert_called_once()

    # Simulate arrival of signal
    sig = CompletionSignal(
        project_id="p1",
        module_order=1,
        attempt=1,
        kind="handoff",
        commit_sha="commit_123",
        detected_at=datetime.now(UTC),
        dedupe_key="k1",
    )
    port.record_signal(sig)

    res = await port.wait("p1", timeout_s=1.0)
    assert res.kind == "signal"
    assert res.commit_sha == "commit_123"
    assert len(res.signals) == 1

    port.unwatch("p1")
    assert detector.unwatch.call_count == 2
    detector.unwatch.assert_called_with("p1")


@pytest.mark.asyncio
async def test_real_verifier_port() -> None:
    verifier = MagicMock()
    outcome = VerificationOutcome(
        passed=True,
        gate_results=(),
        findings=(),
        fingerprint="fp123",
        duration_ms=100,
        degraded_gates=(),
        flaky_tests=(),
        impacted_modules=(),
    )
    verifier.verify = AsyncMock(return_value=outcome)

    session_factory = _setup_db()
    repo = MagicMock()
    repo.path = Path("/tmp")
    repo.rev_parse.return_value = "head_sha"

    port = RealVerifierPort(
        verifier=verifier,
        session_factory=session_factory,
        repo_for=lambda _: repo,
    )

    req = VerifyRequest(
        project_id="p1",
        module_id="m1",
        attempt_id="att1",
        attempt=1,
        commit_sha="sha123",
        base_ref="main",
        repo_path=Path("/tmp/wt"),
    )
    res = await port.verify(req)
    assert res == outcome
    verifier.verify.assert_called_once_with(req)

    # full_regression when no modules passed returns empty passed outcome
    reg_outcome = await port.full_regression("p1")
    assert reg_outcome.passed is True


@pytest.mark.asyncio
async def test_real_map_port(tmp_path: Path) -> None:
    map_mgr = MagicMock()
    map_res = MapResult(
        ok=True,
        provider="graphify",
        degraded=False,
        commit="commit123",
        out_dir=None,
        summary=None,
        message="ok",
    )
    map_mgr.ensure_fresh = AsyncMock(return_value=map_res)

    port = RealMapPort(map_mgr, repo_for=lambda _: tmp_path)
    fresh = await port.ensure_fresh("p1", base_head="sha1")
    assert fresh == map_res
    map_mgr.ensure_fresh.assert_called_once_with("p1", repo=tmp_path, checkout=tmp_path, base_head="sha1")

    await port.refresh_after_merge("p1", new_head="sha2")
    map_mgr.ensure_fresh.assert_called_with("p1", repo=tmp_path, checkout=tmp_path, base_head="sha2")


def test_real_memory_port(tmp_path: Path) -> None:
    session_factory = _setup_db()
    with session_factory() as session:
        proj = models_core.Project(id="p1", name="Proj", target_repo_path=str(tmp_path), base_branch="main")
        mod = models_core.Module(
            id="m1",
            project_id="p1",
            order_index=1,
            title="Mod 1",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.PENDING,
            allowed_paths=["src/*"],
        )
        session.add_all([proj, mod])
        session.commit()

    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    mirror_writer = MagicMock()
    hook_engine = MagicMock()
    hook_engine.on_module_end.return_value = ["Journal.md"]
    telemetry = MagicMock()
    adr_service = MagicMock()
    promoter = MagicMock()
    promoter.promote.return_value = ["test1.py"]

    port = RealMemoryPort(
        session_factory=session_factory,
        brain_for=lambda _: brain,
        repo_for=lambda _: tmp_path,
        mirror_writer=mirror_writer,
        hook_engine=hook_engine,
        telemetry_store=telemetry,
        adr_service=adr_service,
        promoter=promoter,
    )

    port.refresh_mirror("p1", "m1")
    mirror_writer.build_inputs.assert_called_once_with("p1")

    end_paths = port.on_module_end("p1", "m1")
    assert end_paths == ["Journal.md"]

    port.record_attempt_telemetry(
        "p1",
        "m1",
        1,
        template_version="1.0",
        ladder_level=1,
        sections={"task": 100},
        adapter="cli",
    )
    telemetry.record_attempt.assert_called_once()

    port.finalize_telemetry("p1", "m1", passed=True, attempts_to_pass=1)
    telemetry.finalize.assert_called_once()

    key = port.create_adr_draft(
        "p1",
        "m1",
        diff_stat="1 file changed",
        findings_summary=[],
        new_dependencies=[],
    )
    assert key == "ADR-001"
    adr_service.create.assert_called_once()

    # Promote red-team
    promoted_count = port.promote_red_team(
        "p1",
        "m1",
        [
            RedTeamTest(
                path="tests/test_rt.py",
                content="assert True",
                severity="high",
                justification="security test justification",
            )
        ],
    )
    assert promoted_count == 1

    # Save forensic
    forensic = ForensicLite(
        kind="TEST",
        failing_symbols=(),
        files=(),
        summary="syntax error",
    )
    port.save_forensic("p1", 1, 1, forensic)
    assert brain.exists("forensics/mod-1-att-1.json")

    # Load lessons
    brain.write_text("Lessons.md", "- Never ignore timeouts\n- Check inputs\n")
    lessons = port.load_lessons("p1", 1)
    assert len(lessons) == 2
    assert lessons[0].text == "Never ignore timeouts"


@pytest.mark.asyncio
async def test_real_forensic_port(tmp_path: Path) -> None:
    engine = MagicMock()
    forensic = MagicMock(spec=VerifiedForensic)
    engine.analyze = AsyncMock(return_value=forensic)

    port = RealForensicPort(engine)
    res = await port.analyze(
        "p1",
        "m1",
        repo=tmp_path,
        findings_markdown="### Findings",
        test_output_tail="tail",
        previous_failed=[],
    )
    assert res == forensic
    engine.analyze.assert_called_once_with(
        project_id="p1",
        repo=tmp_path,
        findings_markdown="### Findings",
        test_output_tail="tail",
        previous_failed_approaches=[],
    )


@pytest.mark.asyncio
async def test_real_slice_port() -> None:
    slicer = MagicMock()
    proposal = MagicMock(spec=SliceProposal)
    slicer.propose = AsyncMock(return_value=proposal)
    slicer.apply.return_value = ["sub-1", "sub-2"]

    port = RealSlicePort(slicer)
    res_prop = await port.propose("p1", "m1", "too complex")
    assert res_prop == proposal

    applied = port.apply("p1", proposal, auto=True)
    assert applied == ["sub-1", "sub-2"]
    slicer.apply.assert_called_once()


def test_real_notify_port() -> None:
    notifier = MagicMock()
    port = RealNotifyPort(notifier)

    notif = build_notification("module_passed", "p1", module_order=1, title="Mod 1")
    port.notify(notif)
    notifier.notify.assert_called_once_with(notif)


def test_build_run_services(tmp_path: Path) -> None:
    session_factory = _setup_db()
    fsm = MagicMock()
    event_log = MagicMock()

    def settings_for(_: str) -> Settings:
        return Settings()

    prompts = MagicMock()
    preflight = MagicMock()
    git = MagicMock()
    worker = MagicMock()
    completion = MagicMock()
    verifier = MagicMock()
    maps = MagicMock()
    memory = MagicMock()
    forensic = MagicMock()
    slicer = MagicMock()
    notify = MagicMock()

    services = build_run_services(
        session_factory=session_factory,
        fsm=fsm,
        event_log=event_log,
        settings_for=settings_for,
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
    )
    assert isinstance(services, RunServices)
    assert services.session_factory == session_factory
    assert services.fsm == fsm
    assert services.event_log == event_log
    assert services.git == git
