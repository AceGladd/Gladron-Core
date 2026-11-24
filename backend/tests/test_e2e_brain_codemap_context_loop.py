"""End-to-end integration tests for automatic Brain, CodeMap, ContextBuilder, and Preflight loop."""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.freshness import MapManager
from app.codemap.pointer import CodeMapPointerProvider
from app.codemap.provider import CodeGraphProvider
from app.codemap.registry import ProviderRegistry
from app.codemap.selection import InterfaceSkeletonProvider
from app.codemap.service import CodeMapService
from app.core.auth import RateLimiter
from app.core.config import DataDirs, Settings, ensure_data_dirs
from app.core.enums import (
    GateId,
    GateStatus,
    ModuleKind,
    ModuleStatus,
    RunState,
    Severity,
)
from app.core.event_log import EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.orchestrator import Orchestrator
from app.core.ports import CompletionResult, RunServices
from app.core.redactor import get_redactor
from app.core.steps_prepare import prepare_module
from app.core.types import Finding
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.models_ext import Event
from app.db.session import make_engine, make_session_factory, session_scope
from app.git.repo import GitRepo
from app.llm.contract_tests import (
    ContractTestFile,
    ContractTestSet,
    load_contract_tests,
    save_contract_tests,
)
from app.llm.preflight import Ambiguities, AmbiguityChecker
from app.llm.prompts import PromptCompiler
from app.memory.actor import UserActor
from app.memory.adr import AdrService
from app.memory.brain_store import BrainStore
from app.memory.context_builder import ContextBuilder, ContextSectionProvider
from app.memory.hook_engine import HookEngine
from app.memory.mirror import MirrorWriter
from app.memory.proposals import ProposalService
from app.memory.providers import default_providers
from app.memory.rules import RuleSource, RulesStore
from app.memory.telemetry import TelemetryStore
from app.notify.base import Notification, Notifier
from app.pipeline.gates.g6r_redteam import RedTeamPromoter, RedTeamTest
from app.pipeline.report import GateOutcome, VerificationOutcome
from app.pipeline.verifier import VerifyRequest
from app.techintel.docs_pack import DocsCache, TechLockProvider
from app.techintel.tech_lock import TechLock
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll, WorkerState

PROJECT_ID = "0123456789abcdef0123456789abcdef"


def _init_git_repo(repo_dir: Path) -> str:
    """Create a real git repository with initial Python module files and return HEAD sha."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "E2E Tester"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "e2e@gladron.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    pkg = repo_dir / "src" / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('"""Demo package."""\n', encoding="utf-8")
    (pkg / "core.py").write_text(
        '"""Core module."""\n\n\ndef seed_fn() -> int:\n    """Return baseline number."""\n    return 1\n',
        encoding="utf-8",
    )
    (repo_dir / "AGENTS.md").write_text(
        "# Project Rules\n\n"
        "<!-- GLADRON:BEGIN generated-rules -->\n"
        "<!-- initial -->\n"
        "<!-- GLADRON:END generated-rules -->\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return head.stdout.strip()


class FakeAmbiguityRouter:
    """Offline mock router returning structured Ambiguities for AmbiguityChecker."""

    def __init__(self, items: list[str]) -> None:
        self._items = items
        self.calls: list[tuple[str, str]] = []

    async def complete_structured(
        self,
        project_id: str,
        purpose: str,
        messages: list[Any],
        schema: type[Ambiguities],
    ) -> Ambiguities:
        self.calls.append((project_id, purpose))
        return schema(items=self._items)


def _commit_worker_output(worktree_path: Path, module_id: str) -> str:
    bucket = "contracts" if module_id == "mod-1" else "features"
    pkg_dir = worktree_path / "src" / bucket
    pkg_dir.mkdir(parents=True, exist_ok=True)
    target = pkg_dir / f"{module_id.replace('-', '_')}.py"
    target.write_text(
        f'"""Module {module_id} implementation."""\n\n'
        f"def run_{module_id.replace('-', '_')}() -> str:\n"
        f'    """Return module status."""\n'
        f'    return "{module_id}:ok"\n',
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "add", str(target.relative_to(worktree_path))],
        cwd=worktree_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", f"implement {module_id}"],
        cwd=worktree_path,
        check=True,
        capture_output=True,
    )
    sha_res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree_path,
        check=True,
        capture_output=True,
        text=True,
    )
    return sha_res.stdout.strip()


class RecordingWorktreeWorker:
    """Fake worker creating real git commits in task.worktree_path and capturing prompts."""

    def __init__(self) -> None:
        self.tasks: list[TaskPackage] = []
        self.worktree_maps_seen: list[bool] = []
        self.commit_shas: dict[str, str] = {}

    async def dispatch(self, task: TaskPackage) -> tuple[str, DispatchHandle]:
        self.tasks.append(task)
        worktree_graph = task.cwd / "graphify-out" / "graph.json"
        self.worktree_maps_seen.append(worktree_graph.is_file())
        commit_sha = await asyncio.to_thread(
            _commit_worker_output,
            task.cwd,
            task.module_id,
        )
        self.commit_shas[task.module_id] = commit_sha
        handle = DispatchHandle(
            handle_id=f"handle-{task.module_id}",
            adapter="mock_worker",
            started_at=datetime.now(UTC),
            pid=None,
            extra={},
        )
        return "mock_worker", handle

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        _ = handle
        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="done",
            exit_code=0,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        _ = handle


class ScriptedCompletionPort:
    """Offline completion adapter returning the latest commit in watched worktrees."""

    def __init__(self, worker: RecordingWorktreeWorker) -> None:
        self._worker = worker
        self.unwatched: list[str] = []

    def watch(self, *args: Any, **kwargs: Any) -> None:
        _ = (args, kwargs)

    def unwatch(self, project_id: str) -> None:
        self.unwatched.append(project_id)

    async def wait(self, project_id: str, *, timeout_s: float) -> CompletionResult:
        _ = (project_id, timeout_s)
        mod_id = self._worker.tasks[-1].module_id
        sha = self._worker.commit_shas[mod_id]
        return CompletionResult(kind="signal", commit_sha=sha, signals=())

    def cancel_wait(self, project_id: str) -> None:
        _ = project_id


class RecordingVerifierPort:
    """Offline verifier returning deterministic GateOutcomes including G6R promotable tests."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory
        self.verified_modules: list[str] = []
        self.full_regressions: int = 0

    async def verify(self, request: VerifyRequest) -> VerificationOutcome:
        self.verified_modules.append(request.module_id)
        mod_idx = len(self.verified_modules)
        g0 = GateOutcome(
            gate=GateId.G0,
            status=GateStatus.PASSED,
            findings=(),
            duration_ms=5,
            output_excerpt="",
            degraded_reason=None,
            data={"dependency_diff": {"added": ["httpx"]}} if mod_idx == 2 else {},
        )
        red_test = RedTeamTest(
            severity="high",
            justification="Verify boundary handling for module output.",
            path=f"tests/redteam_mod_{mod_idx}.py",
            content="def test_redteam_boundary() -> None:\n    assert True\n",
        )
        g6r = GateOutcome(
            gate=GateId.G6R,
            status=GateStatus.PASSED,
            findings=(),
            duration_ms=8,
            output_excerpt="",
            degraded_reason=None,
            data={"promotable": [red_test]} if mod_idx == 2 else {},
        )
        advisory = Finding(
            gate=GateId.G1,
            severity=Severity.LOW,
            rule_id="G1_NOTE",
            message=f"Verified {request.module_id} cleanly",
            fingerprint=f"fp-{request.module_id}",
        )
        with session_scope(self._sf) as session:
            session.add(
                models_core.GateResult(
                    attempt_id=request.attempt_id,
                    gate=GateId.G0,
                    status=GateStatus.PASSED,
                    duration_ms=5,
                    findings_json=[],
                )
            )
            session.add(
                models_core.GateResult(
                    attempt_id=request.attempt_id,
                    gate=GateId.G6R,
                    status=GateStatus.PASSED,
                    duration_ms=8,
                    findings_json=[],
                )
            )
        return VerificationOutcome(
            passed=True,
            gate_results=(g0, g6r),
            findings=(advisory,),
            fingerprint="",
            duration_ms=20,
            degraded_gates=(),
            flaky_tests=(),
            impacted_modules=(),
        )

    async def full_regression(self, project_id: str) -> VerificationOutcome:
        _ = project_id
        self.full_regressions += 1
        return VerificationOutcome(
            passed=True,
            gate_results=(),
            findings=(),
            fingerprint="",
            duration_ms=10,
            degraded_gates=(),
            flaky_tests=(),
            impacted_modules=(),
        )


class DummyHaltReporter:
    """Halt reporter stub for Orchestrator tests."""

    def __init__(self) -> None:
        self.reports: list[tuple[str, str, str]] = []

    async def write(self, project_id: str, module_id: str, reason: Any) -> str:
        self.reports.append((project_id, module_id, str(reason)))
        return f"halt_{project_id}_{module_id}.md"


class NoOpNotifier(Notifier):
    """Offline notifier capturing emitted notifications."""

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    def notify(self, notification: Notification) -> bool:
        self.sent.append(notification)
        return True


@dataclass(slots=True)
class RealLoopEnv:
    services: RunServices
    session_factory: sessionmaker[Session]
    dirs: DataDirs
    repo_dir: Path
    brain: BrainStore
    worker: RecordingWorktreeWorker
    verifier: RecordingVerifierPort
    event_log: EventLog
    ambiguity_router: FakeAmbiguityRouter


def _build_real_loop_env(
    tmp_path: Path,
    *,
    repo_dir: Path,
    auto_pilot: bool = True,
    ambiguity_items: list[str] | None = None,
) -> RealLoopEnv:
    dirs = ensure_data_dirs(tmp_path / "data")
    engine = make_engine(dirs.root / "gladron.db")
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = make_session_factory(engine)

    with session_scope(sf) as session:
        session.add(
            models_core.Project(
                id=PROJECT_ID,
                name="E2E Brain CodeMap Project",
                target_repo_path=str(repo_dir),
                base_branch="main",
                spec_markdown="# Specification\nBuild deterministic pkg modules.\n",
                run_state=RunState.IDLE,
                run_version=1,
                auto_pilot=auto_pilot,
                settings_json={},
            )
        )

    brain = BrainStore(dirs.projects / PROJECT_ID / ".gladron_brain")
    brain_for = lambda _pid: brain  # noqa: E731
    repo_for = lambda _pid: repo_dir  # noqa: E731

    tech_lock = TechLock(
        schema_=1,
        generated_at=datetime.now(UTC).isoformat(),
        policy_sha256="a" * 64,
        components=[],
    )

    proposal_service = ProposalService(session_factory=sf, brain_for=brain_for)
    adr_service = AdrService(session_factory=sf, brain_for=brain_for)
    hook_engine = HookEngine(session_factory=sf, brain_for=brain_for, proposals=proposal_service)
    telemetry_store = TelemetryStore(session_factory=sf, brain_for=brain_for)
    mirror_writer = MirrorWriter(repo_for=repo_for, brain_for=brain_for, adrs=adr_service)

    codemap_registry = ProviderRegistry(
        {"builtin": cast(CodeGraphProvider, BuiltinAstProvider())},
        preferred="builtin",
        fallback="builtin",
    )
    map_manager = MapManager(registry=codemap_registry, dirs=dirs, session_factory=sf)
    codemap_service = CodeMapService(
        map_manager=map_manager,
        registry=codemap_registry,
        limiter=RateLimiter(rate_per_s=100.0, burst=100),
    )

    base_providers = default_providers(
        brain_for=brain_for,
        adrs=adr_service,
        session_factory=sf,
        protected_paths=lambda _pid: ("AGENTS.md",),
    )
    tech_lock_provider = TechLockProvider(
        session_factory=sf,
        lock_loader=lambda _pid: tech_lock,
        docs_cache_for=lambda _pid: DocsCache(dirs.cache / "docs"),
    )
    codemap_pointer_provider = CodeMapPointerProvider(codemap_service)
    interface_skeleton_provider = InterfaceSkeletonProvider(
        session_factory=sf,
        map_manager=map_manager,
        repo_resolver=repo_for,
    )
    context_builder = ContextBuilder(
        [
            *base_providers,
            tech_lock_provider,
            codemap_pointer_provider,
            cast(ContextSectionProvider, interface_skeleton_provider),
        ]
    )
    prompt_compiler = PromptCompiler(builder=context_builder, session_factory=sf)

    ambiguity_router = FakeAmbiguityRouter(ambiguity_items or [])
    ambiguity_checker = AmbiguityChecker(
        router=ambiguity_router,  # type: ignore[arg-type]  # offline fake ambiguity router test double
        mode="router" if ambiguity_items else "off",
    )

    from app.core.wiring import (
        RealGitPort,
        RealMapPort,
        RealMemoryPort,
        RealPreflightPort,
        RealPromptPort,
        build_run_services,
    )

    event_log = EventLog(dirs.events, get_redactor(), bus=EventBus())
    fsm = FsmStore(sf, event_log)
    settings = Settings()

    preflight_port = RealPreflightPort(
        session_factory=sf,
        repo_for=repo_for,
        brain_for=brain_for,
        tech_lock_for=lambda _pid: tech_lock,
        ambiguity_checker=ambiguity_checker,
    )
    git_port = RealGitPort(
        session_factory=sf,
        repo_for=lambda _pid: GitRepo(repo_dir),
        worktrees_dir_for=lambda _pid: dirs.worktrees,
    )
    maps_port = RealMapPort(map_manager, repo_for=repo_for)
    memory_port = RealMemoryPort(
        session_factory=sf,
        brain_for=brain_for,
        repo_for=repo_for,
        mirror_writer=mirror_writer,
        hook_engine=hook_engine,
        telemetry_store=telemetry_store,
        adr_service=adr_service,
        promoter=RedTeamPromoter(),
    )

    worker = RecordingWorktreeWorker()
    completion = ScriptedCompletionPort(worker)
    verifier = RecordingVerifierPort(sf)

    class _NullForensic:
        async def analyze(
            self,
            project_id: str,
            module_id: str,
            *,
            repo: Path,
            findings_markdown: str,
            test_output_tail: str,
        ) -> None:
            _ = (project_id, module_id, repo, findings_markdown, test_output_tail)
            return

    class _NullSlicer:
        async def propose(
            self,
            project_id: str,
            module_id: str,
            reason: str,
        ) -> None:
            _ = (project_id, module_id, reason)
            return

    services = build_run_services(
        session_factory=sf,
        fsm=fsm,
        event_log=event_log,
        settings_for=lambda _pid: settings,
        prompts=RealPromptPort(prompt_compiler),
        preflight=preflight_port,
        git=git_port,
        worker=worker,
        completion=completion,
        verifier=verifier,
        maps=maps_port,
        memory=memory_port,
        forensic=_NullForensic(),  # type: ignore[arg-type]  # offline no-op forensic test double
        slicer=_NullSlicer(),  # type: ignore[arg-type]  # offline no-op slicer test double
        notify=NoOpNotifier(),
        clock=lambda: datetime.now(UTC),
    )

    return RealLoopEnv(
        services=services,
        session_factory=sf,
        dirs=dirs,
        repo_dir=repo_dir,
        brain=brain,
        worker=worker,
        verifier=verifier,
        event_log=event_log,
        ambiguity_router=ambiguity_router,
    )


async def _wait_for_state(
    sf: sessionmaker[Session],
    project_id: str,
    target_states: set[RunState],
    *,
    timeout_s: float = 10.0,
) -> RunState:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        with session_scope(sf) as session:
            proj = session.query(models_core.Project).filter(
                models_core.Project.id == project_id
            ).one()
            if proj.run_state in target_states:
                return proj.run_state
        await asyncio.sleep(0.02)
    with session_scope(sf) as session:
        proj = session.query(models_core.Project).filter(
            models_core.Project.id == project_id
        ).one()
        events = (
            session.query(Event)
            .filter(Event.project_id == project_id)
            .order_by(Event.seq.desc())
            .limit(8)
            .all()
        )
        ev_summary = [(e.seq, e.type, e.payload_json) for e in reversed(events)]
        raise AssertionError(
            f"Timed out waiting for {target_states}; current={proj.run_state}; events={ev_summary}"
        )


@pytest.mark.asyncio
async def test_prepare_non_git_folder_blocks_cleanly_without_crash(tmp_path: Path) -> None:
    """Verify uninitialized non-git repo transitions cleanly to BLOCKED_INFRA instead of crashing."""
    non_git_dir = tmp_path / "plain_folder"
    non_git_dir.mkdir(parents=True, exist_ok=True)
    env = _build_real_loop_env(tmp_path, repo_dir=non_git_dir)

    with session_scope(env.session_factory) as session:
        session.add(
            models_core.Module(
                id="mod-nogit",
                project_id=PROJECT_ID,
                order_index=1,
                title="Mod NoGit",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.READY,
                description="Test non-git error handling",
                allowed_paths=["src/**"],
                acceptance_criteria=["Should block cleanly"],
                risk_tags=[],
            )
        )

    outcome = await prepare_module(env.services, PROJECT_ID)
    assert outcome.kind == "blocked"
    assert "git repository not ready" in outcome.reason

    orchestrator = Orchestrator(env.services, DummyHaltReporter())
    runner = orchestrator.runner(PROJECT_ID)
    runner.start_loop()
    try:
        env.services.fsm.transition(PROJECT_ID, RunState.PREPARING, expected_version=1, reason="start")
        final_state = await _wait_for_state(env.session_factory, PROJECT_ID, {RunState.BLOCKED_INFRA})
        assert final_state == RunState.BLOCKED_INFRA
    finally:
        await runner.stop_loop()


@pytest.mark.asyncio
async def test_preflight_failure_and_ambiguity_checker_flow(tmp_path: Path) -> None:
    """Verify AmbiguityChecker feeds advisory notes AND preflight failure emits DecisionRequired."""
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    env = _build_real_loop_env(
        tmp_path,
        repo_dir=repo_dir,
        ambiguity_items=["Clarify error code when input payload is empty."],
    )

    # Module 1: empty allowed_paths triggers deterministic P0 preflight failure + AmbiguityChecker
    with session_scope(env.session_factory) as session:
        session.add(
            models_core.Module(
                id="mod-ambig",
                project_id=PROJECT_ID,
                order_index=1,
                title="Ambiguous Module",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.READY,
                description="Build parser with unspecified edge cases",
                allowed_paths=[],
                acceptance_criteria=["Handle valid input"],
                risk_tags=[],
            )
        )

    outcome = await prepare_module(env.services, PROJECT_ID)
    assert outcome.kind == "needs_decision"
    assert outcome.preflight is not None
    assert "Clarify error code when input payload is empty." in outcome.preflight.advisory_notes
    assert "ambiguity_checker" in outcome.preflight.checks_run
    assert env.ambiguity_router.calls == [(PROJECT_ID, "preflight")]

    # Run through Orchestrator -> emits DecisionRequired(kind="preflight") and moves to AWAITING_DECISION
    orchestrator = Orchestrator(env.services, DummyHaltReporter())
    runner = orchestrator.runner(PROJECT_ID)
    runner.start_loop()
    try:
        env.services.fsm.transition(PROJECT_ID, RunState.PREPARING, expected_version=1, reason="start")
        final_state = await _wait_for_state(
            env.session_factory,
            PROJECT_ID,
            {RunState.AWAITING_DECISION},
        )
        assert final_state == RunState.AWAITING_DECISION
    finally:
        await runner.stop_loop()

    with session_scope(env.session_factory) as session:
        events = (
            session.query(Event)
            .filter(Event.project_id == PROJECT_ID, Event.type == "decision_required")
            .all()
        )
        assert len(events) >= 1
        assert events[-1].payload_json["kind"] == "preflight"
        assert events[-1].payload_json["ref_id"] == "mod-ambig"


@pytest.mark.asyncio
async def test_full_auto_pilot_multi_module_brain_codemap_context_loop(tmp_path: Path) -> None:
    """Verify full automatic multi-module progression with Brain, CodeMap worktrees, and ContextBuilder."""
    repo_dir = tmp_path / "repo"
    base_sha = _init_git_repo(repo_dir)
    env = _build_real_loop_env(tmp_path, repo_dir=repo_dir, auto_pilot=True)

    # Seed an active rule & lesson into BrainStore to verify ContextBuilder picks them up
    env.brain.scaffold()
    RulesStore(env.brain).add(
        "Always return deterministic lowercase strings.",
        reason="E2E Brain rule propagation check",
        scope="all",
        source=RuleSource.USER,
        actor=UserActor(name="test-user", channel="api"),
    )
    env.brain.write_text(
        "Lessons.md",
        "- Always return deterministic lowercase strings.\n",
    )
    save_contract_tests(
        env.brain,
        1,
        ContractTestSet(
            module_order=1,
            files=(
                ContractTestFile(
                    path="tests/contract/test_mod_1.py",
                    content="def test_contract_mod_1() -> None:\n    assert True\n",
                ),
            ),
        ),
    )
    save_contract_tests(
        env.brain,
        2,
        ContractTestSet(
            module_order=2,
            files=(
                ContractTestFile(
                    path="tests/contract/test_mod_2.py",
                    content="def test_contract_mod_2() -> None:\n    assert True\n",
                ),
            ),
        ),
    )

    with session_scope(env.session_factory) as session:
        session.add(
            models_core.Module(
                id="mod-1",
                project_id=PROJECT_ID,
                order_index=1,
                title="Contract Base API",
                kind=ModuleKind.CONTRACT,
                status=ModuleStatus.READY,
                description="Define pkg interface contract",
                allowed_paths=["src/contracts/**"],
                acceptance_criteria=["Export deterministic function signatures"],
                risk_tags=[],
            )
        )
        session.add(
            models_core.Module(
                id="mod-2",
                project_id=PROJECT_ID,
                order_index=2,
                title="Feature Implementation",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.PENDING,
                description="Implement pkg feature extending mod-1",
                allowed_paths=["src/features/**"],
                acceptance_criteria=["Implement feature cleanly"],
                risk_tags=[],
            )
        )
        session.add(
            models_core.ModuleDependency(
                module_id="mod-2",
                depends_on_module_id="mod-1",
            )
        )

    orchestrator = Orchestrator(env.services, DummyHaltReporter())
    commander = orchestrator.commander()
    runner = orchestrator.runner(PROJECT_ID)
    runner.start_loop()
    try:
        res = commander.start(PROJECT_ID, user=UserActor(name="tester", channel="cli"))
        assert res.ok
        final_state = await _wait_for_state(
            env.session_factory,
            PROJECT_ID,
            {RunState.COMPLETED},
            timeout_s=15.0,
        )
        assert final_state == RunState.COMPLETED
    finally:
        await runner.stop_loop()

    # 1) Both modules passed automatically via auto_pilot
    with session_scope(env.session_factory) as session:
        proj = session.query(models_core.Project).filter(models_core.Project.id == PROJECT_ID).one()
        assert proj.contract_version >= 1
        mods = (
            session.query(models_core.Module)
            .filter(models_core.Module.project_id == PROJECT_ID)
            .order_by(models_core.Module.order_index)
            .all()
        )
        assert [m.id for m in mods] == ["mod-1", "mod-2"]
        assert all(m.status == ModuleStatus.PASSED for m in mods)
        attempt_count = (
            session.query(func.count(models_core.Attempt.id))
            .filter(models_core.Attempt.module_id.in_(["mod-1", "mod-2"]))
            .scalar()
        )
        assert attempt_count == 2

    # 2) Worker saw isolated worktrees WITH graphify-out/graph.json published inside BOTH worktrees
    assert env.worker.worktree_maps_seen == [True, True]
    assert len(env.worker.tasks) == 2

    # 3) Prompts compiled by PromptCompiler / ContextBuilder contain required sections and Brain rules
    for task in env.worker.tasks:
        assert "# TASK: Module " in task.prompt_text
        assert "## Active rules" in task.prompt_text
        assert "## Module spec" in task.prompt_text
        assert "Required commit message: [GLADRON-MOD-" in task.prompt_text
        assert "Always return deterministic lowercase strings." in task.prompt_text
        assert "## Your job" in task.prompt_text

    # 4) BrainStore artifacts: AGENTS.md mirror refreshed, contract tests promoted from G6R, ADR drafted
    agents_text = (repo_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert "GLADRON:BEGIN generated-rules" in agents_text
    assert env.verifier.verified_modules == ["mod-1", "mod-2"]
    assert env.verifier.full_regressions >= 1

    # Verify CodeMap state created in DB and Brain ADR / redteam contract tests exist
    with session_scope(env.session_factory) as session:
        cm_states = (
            session.query(models_ext.CodeMapState)
            .filter(models_ext.CodeMapState.project_id == PROJECT_ID)
            .all()
        )
        assert any(s.commit_sha == base_sha for s in cm_states)

    adr_files = env.brain.list_files("knowledge/adr")
    assert len(adr_files) >= 1
    promoted_set = load_contract_tests(env.brain, 2)
    assert promoted_set is not None
    assert any("red-team" in f.content for f in promoted_set.files)
