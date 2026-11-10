"""End-to-end integration test suite verifying the complete orchestrator lifecycle across scenarios S1-S9."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapManager
from app.codemap.provider import (
    CodeGraph,
    GraphSummary,
    QueryResult,
)
from app.codemap.registry import ProviderRegistry
from app.core.config import LicensePolicy, PolicyConfig, Settings, ensure_data_dirs
from app.core.enums import (
    GateId,
    GateStatus,
    ModuleKind,
    ModuleStatus,
    RunState,
)
from app.core.event_log import EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.orchestrator import HaltReporter, ProjectRunner
from app.core.ports import RunServices
from app.core.recovery import reconcile_project
from app.core.redactor import Redactor
from app.core.triage import Commander
from app.core.types import ProbeResult
from app.core.wiring import (
    RealCompletionPort,
    RealGitPort,
    RealMapPort,
    RealMemoryPort,
    RealPreflightPort,
    build_run_services,
)
from app.db import models_core
from app.db.base import Base
from app.git.completion import CompletionDetector
from app.git.hooks import install_hooks
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.git.webhook import GitEvent
from app.git.worktree import RepoOps
from app.llm.contract_tests import load_contract_tests
from app.llm.contracts import current_freeze
from app.llm.forensic import ForensicEngine
from app.llm.prompts import PromptCompiler
from app.llm.slicer import Slicer
from app.memory.actor import UserActor
from app.memory.adr import AdrService, EnforceRules
from app.memory.brain_store import BrainStore
from app.memory.context_builder import ContextBuilder
from app.memory.hook_engine import HookEngine
from app.memory.mirror import MirrorWriter
from app.memory.proposals import ProposalService
from app.memory.telemetry import TelemetryStore
from app.notify.base import CompositeNotifier, Notification
from app.pipeline.gates.base import Gate, GateContext, make_runner
from app.pipeline.gates.g0 import PolicyGate
from app.pipeline.gates.g1_build import BuildGate
from app.pipeline.gates.g2_tests import TestsGate
from app.pipeline.gates.g8_sbom import SbomGate
from app.pipeline.report import GateOutcome
from app.pipeline.stack import EnvPreparer
from app.pipeline.verifier import Verifier
from app.workers.generic_cli import CliManifest, GenericCliAdapter
from app.workers.registry import AdapterRegistry

logger = logging.getLogger(__name__)

FAKE_WORKER_PY = Path(__file__).resolve().parent.parent / "support" / "fake_worker.py"


class FakePassedGate(Gate):
    """Synthetic gate that always passes without execution."""

    def __init__(self, gate_id: GateId) -> None:
        self.id = gate_id
        self.required = False

    def run(self, ctx: GateContext) -> GateOutcome:
        return GateOutcome(
            gate=self.id,
            status=GateStatus.PASSED,
            findings=(),
            duration_ms=1,
            output_excerpt="",
            degraded_reason=None,
            data=MappingProxyType({}),
        )


class E2ECodeGraphProvider:
    """Minimal code graph provider satisfying CodeGraphProvider protocol for E2E tests."""

    name: str = "builtin"

    def probe(self) -> ProbeResult:
        return ProbeResult(name="builtin", ok=True, detail="test provider")

    def build(self, repo: Path, out_dir: Path, *, commit: str | None = None) -> GraphSummary:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "graph.json").write_text("{}", encoding="utf-8")
        return GraphSummary(
            provider="builtin",
            provider_version="1.0.0",
            schema_version="1.0",
            commit=commit,
            node_count=1,
            edge_count=0,
            languages=["python"],
            degraded=False,
            notes=[],
        )

    def update(self, repo: Path, out_dir: Path, *, commit: str | None = None) -> GraphSummary:
        return self.build(repo, out_dir, commit=commit)

    def load(self, out_dir: Path) -> CodeGraph:
        return CodeGraph(symbols=(), edges=(), notes=())

    def query(self, out_dir: Path, question: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="query ok", exit_code=0, truncated=False)

    def path(self, out_dir: Path, source: str, target: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="path ok", exit_code=0, truncated=False)

    def explain(self, out_dir: Path, symbol: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="explain ok", exit_code=0, truncated=False)


class MemoryHaltReporter(HaltReporter):
    """Test halt reporter persisting markdown halt reports to the Brain."""

    def __init__(self, brain: BrainStore) -> None:
        self.brain = brain
        self.calls: list[tuple[str, str, str]] = []

    async def write(
        self,
        project_id: str,
        module_id: str,
        reason: Literal["max_attempts", "stalled", "policy", "infra"],
    ) -> str:
        self.calls.append((project_id, module_id, reason))
        path = f"HaltReport_{module_id}.md"
        timestamp = datetime.now(UTC).isoformat()
        self.brain.write_text(
            path,
            f"# Halt Report for {module_id}\n\nReason: {reason}\nTimestamp: {timestamp}\n",
        )
        return path


class MemoryNotifier(CompositeNotifier):
    """Thread-safe test notifier recording emitted notifications."""

    __test__ = False

    def __init__(self) -> None:
        super().__init__([])
        self.notifications: list[Notification] = []

    def notify(self, notification: Notification) -> bool:
        self.notifications.append(notification)
        return True


def _init_git_repos(tmp_path: Path) -> tuple[GitRepo, Path]:
    """Initialize a bare remote origin and cloned local working repo with initial commit."""
    local_dir = tmp_path / "repo"
    remote_dir = tmp_path / "remote.git"
    if (local_dir / ".git").is_dir():
        return GitRepo(local_dir), remote_dir

    remote_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=remote_dir, check=True, capture_output=True)

    local_dir = tmp_path / "repo"
    local_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=local_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=local_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "tester@gladron.local"],
        cwd=local_dir,
        check=True,
        capture_output=True,
    )

    readme = local_dir / "README.md"
    readme.write_text("# Test Repository\n", encoding="utf-8")
    pyproject = local_dir / "pyproject.toml"
    pyproject.write_text('[project]\nname = "test_project"\nversion = "0.1.0"\n', encoding="utf-8")

    subprocess.run(["git", "add", "-A"], cwd=local_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=local_dir, check=True, capture_output=True)

    subprocess.run(
        ["git", "remote", "add", "origin", str(remote_dir)],
        cwd=local_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=local_dir, check=True, capture_output=True)

    return GitRepo(local_dir), remote_dir


def _create_worker_launcher(tmp_path: Path) -> tuple[Path, Path]:
    """Write dynamic launcher script and mode state file."""
    state_file = tmp_path / "worker_mode.json"
    state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")

    launcher_path = tmp_path / "worker_launcher.py"
    launcher_code = """import json, re, sys, subprocess
from pathlib import Path

state_file = Path(sys.argv[1])
fake_worker = sys.argv[2]
pass_args = sys.argv[3:]

cwd = "."
for i, arg in enumerate(pass_args):
    if arg == "--repo" and i + 1 < len(pass_args):
        cwd = pass_args[i + 1]

module_order = 1
try:
    br = subprocess.run(
        ["git", "branch", "--show-current"], cwd=cwd, capture_output=True, text=True
    ).stdout.strip()
    m = re.search(r"mod-(\\d+)", br)
    if m:
        module_order = int(m.group(1))
except Exception:
    pass

mode = "ok"
if state_file.is_file():
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        modes = data.get("modes", [])
        if modes:
            mode = modes.pop(0)
            data["modes"] = modes
            state_file.write_text(json.dumps(data), encoding="utf-8")
        elif "mode" in data:
            mode = data["mode"]
    except Exception:
        mode = "ok"

cmd = [sys.executable, fake_worker, "--mode", mode, "--module-order", str(module_order), *pass_args]
res = subprocess.run(cmd)
sys.exit(res.returncode)
"""
    launcher_path.write_text(launcher_code, encoding="utf-8")
    return launcher_path, state_file


def _build_test_harness(
    tmp_path: Path,
    *,
    auto_pilot: bool = False,
    auto_pilot_cap: int | None = None,
    push_after_pass: bool = False,
    outer_loop_ci: bool = False,
) -> tuple[RunServices, ProjectRunner, Commander, MemoryNotifier, Path, GitRepo, Path]:
    """Construct complete real RunServices container, ProjectRunner, and Commander for E2E tests."""
    local_repo, remote_dir = _init_git_repos(tmp_path)
    project_id = "0" * 31 + "1"

    # Database
    db_path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    # EventLog & FSM
    event_bus = EventBus()
    event_log = EventLog(tmp_path / "events", Redactor(), bus=event_bus)
    fsm = FsmStore(session_factory, event_log=event_log)

    # Brain
    brain_dir = tmp_path / "brain"
    brain = BrainStore(brain_dir)
    brain.scaffold()

    # Settings & Policy
    settings = Settings(
        allowed_project_roots=[str(tmp_path)],
        auto_pilot=auto_pilot,
        auto_pilot_max_modules=auto_pilot_cap if auto_pilot_cap is not None else 5,
        push_after_pass=push_after_pass,
        outer_loop_ci=outer_loop_ci,
        verify_timeout_seconds=60,
    )

    with session_factory() as session:
        existing_proj = session.get(models_core.Project, project_id)
        if existing_proj is None:
            proj = models_core.Project(
                id=project_id,
                name="E2E Project",
                target_repo_path=str(local_repo.path),
                base_branch="main",
                auto_pilot=auto_pilot,
                settings_json=settings.model_dump(),
            )
            session.add(proj)
            session.commit()

    # Worker with Launcher
    launcher_py, state_file = _create_worker_launcher(tmp_path)
    manifest = CliManifest(
        name="generic_cli",
        command=(
            sys.executable,
            str(launcher_py),
            str(state_file),
            str(FAKE_WORKER_PY),
            "--task",
            "{prompt_file}",
            "--repo",
            "{cwd}",
        ),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=("429", "quota"),
        auth_patterns=("authentication required",),
        version_args=(sys.executable, "--version"),
        timeout_s=60.0,
    )
    cli_adapter = GenericCliAdapter(manifest)
    registry = AdapterRegistry({"generic_cli": cli_adapter}, priority=["generic_cli"])

    # Verifier with G0, G1, G2, G8 real and fakes for others
    env_prep = EnvPreparer(
        cache_dir=tmp_path / "env_cache",
        base_python=Path(sys.executable),
        runner=make_runner(cwd=local_repo.path, timeout_s=60.0),
        use_host_python=True,
    )
    gates = [
        PolicyGate(adr_rules=lambda _: EnforceRules()),
        BuildGate(),
        TestsGate(),
        FakePassedGate(GateId.G3),
        FakePassedGate(GateId.G4),
        FakePassedGate(GateId.G5),
        FakePassedGate(GateId.G6),
        FakePassedGate(GateId.G2M),
        FakePassedGate(GateId.G6R),
        FakePassedGate(GateId.G7),
        SbomGate(licenses=LicensePolicy(), brain_for=lambda _: brain),
    ]
    verifier = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=gates,
        session_factory=session_factory,
        brain_for=lambda _: brain,
        contract_tests=load_contract_tests,
        map_manager=None,
        env_preparer=env_prep,
        settings_for=lambda _: settings,
        policy_for=lambda _: PolicyConfig(),
        tech_lock_for=lambda _: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=event_log,
        publish=getattr(event_log, "publish", None),
    )

    # MapManager
    dirs = ensure_data_dirs(tmp_path / "data")
    registry_map = ProviderRegistry({"builtin": E2ECodeGraphProvider()}, preferred="builtin")
    map_manager = MapManager(
        registry=registry_map,
        dirs=dirs,
        session_factory=session_factory,
    )

    # Memory components
    adr_service = AdrService(session_factory, brain_for=lambda _: brain)
    proposals = ProposalService(session_factory, brain_for=lambda _: brain)
    hook_engine = HookEngine(
        session_factory=session_factory,
        brain_for=lambda _: brain,
        proposals=proposals,
    )
    mirror_writer = MirrorWriter(
        repo_for=lambda _: local_repo.path,
        brain_for=lambda _: brain,
        adrs=adr_service,
    )
    telemetry_store = TelemetryStore(session_factory, brain_for=lambda _: brain)

    # Prompt compiler
    builder = ContextBuilder()
    compiler = PromptCompiler(builder=builder, session_factory=session_factory)

    # Slicer & Forensic
    router = AsyncMock()
    router.complete_structured = AsyncMock(return_value=None)
    slicer = Slicer(
        router=router,
        session_factory=session_factory,
    )
    slicer.propose = AsyncMock(return_value=None)  # type: ignore[method-assign]  # type check workaround
    forensic = ForensicEngine(router=router)

    # Notification & Completion
    notifier = MemoryNotifier()
    real_completion_holder: list[RealCompletionPort] = []
    detector = CompletionDetector(
        on_signal=lambda s: (
            real_completion_holder[0].record_signal(s) if real_completion_holder else None
        ),
        on_probe=lambda p, m: None,
        on_stall=lambda p, m, a: (
            real_completion_holder[0].record_stall(p, m, a) if real_completion_holder else None
        ),
    )

    # Ports
    real_git = RealGitPort(
        session_factory=session_factory,
        repo_for=lambda _: local_repo,
        worktrees_dir_for=lambda _: tmp_path / "worktrees",
    )
    real_preflight = RealPreflightPort(
        session_factory=session_factory,
        repo_for=lambda _: local_repo.path,
        brain_for=lambda _: brain,
    )
    real_completion = RealCompletionPort(
        detector=detector,
        repo_for=lambda _: local_repo,
        secret_for=lambda _: "gladron_hook_secret_min_32_characters_long",
        poll_interval_s=0.2,
    )
    real_completion_holder.append(real_completion)

    real_memory = RealMemoryPort(
        session_factory=session_factory,
        brain_for=lambda _: brain,
        repo_for=lambda _: local_repo.path,
        mirror_writer=mirror_writer,
        hook_engine=hook_engine,
        telemetry_store=telemetry_store,
        adr_service=adr_service,
    )

    real_map = RealMapPort(map_manager, repo_for=lambda _: local_repo.path)

    services = build_run_services(
        session_factory=session_factory,
        fsm=fsm,
        event_log=event_log,
        settings_for=lambda _: settings,
        prompts=compiler,
        preflight=real_preflight,
        git=real_git,
        worker=registry,
        completion=real_completion,
        verifier=verifier,
        maps=real_map,
        memory=real_memory,
        forensic=forensic,
        slicer=slicer,
        notify=notifier,
        repo_for=lambda _: local_repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        base_branch_for=lambda _: "main",
    )

    halt_reporter = MemoryHaltReporter(brain)
    runner = ProjectRunner(services, project_id, halt_reporter=halt_reporter)
    commander = Commander(services, wake=lambda _pid: runner.wake())

    def cleanup_processes() -> None:
        for a in registry._adapters.values():
            if hasattr(a, "_handles"):
                for p in list(a._handles.values()):
                    p.close()

    object.__setattr__(runner, "cleanup_processes", cleanup_processes)

    return services, runner, commander, notifier, state_file, local_repo, remote_dir


async def _wait_for_state(
    services: RunServices,
    project_id: str,
    target_state: RunState,
    timeout_s: float = 30.0,
) -> None:
    """Poll run loop state until the target state is reached or timeout expires."""
    start = time.monotonic()
    last_state: RunState | None = None
    while time.monotonic() - start < timeout_s:
        current, _ = services.fsm.get_state(project_id)
        if current != last_state:
            last_state = current
        if current == target_state:
            return
        await asyncio.sleep(0.05)
    raise TimeoutError(
        f"Timed out after {timeout_s}s waiting for {target_state.value}. Last state: {last_state}"
    )


def _seed_modules(
    session_factory: sessionmaker[Session],
    project_id: str,
    tmp_path: Path,
    count: int = 2,
) -> list[str]:
    """Create test module database rows and seed contract tests in the Brain."""
    brain = BrainStore(tmp_path / "brain")
    for i in range(1, count + 1):
        brain.write_text(
            f"contract-tests/mod-{i}/test_contract_{i}.py",
            f"def test_contract_{i}() -> None:\n    assert True\n",
        )
    mod_ids: list[str] = []
    with session_factory() as session:
        for i in range(1, count + 1):
            mid = f"mod-{i}"
            kind = ModuleKind.CONTRACT if i == 1 else ModuleKind.FEATURE
            allowed_paths = [
                f"src/generated_mod_{i}.py",
                f"tests/test_generated_mod_{i}.py",
                f".gladron/handoff/mod-{i}.json",
                ".gladron/current_task.md",
            ]
            mod = models_core.Module(
                id=mid,
                project_id=project_id,
                order_index=i,
                title=f"Module {i} Task",
                kind=kind,
                description=f"Specification for module {i}",
                status=ModuleStatus.PENDING,
                allowed_paths=allowed_paths,
            )
            session.add(mod)
            mod_ids.append(mid)
        session.commit()
    return mod_ids


# -----------------------------------------------------------------------------
# Scenario S1: Happy path with 2 modules, auto_pilot=False
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s1_happy_path_2_modules_auto_pilot_false(tmp_path: Path) -> None:
    """S1: 2-module plan (contract + feature) passes end-to-end with approval steps."""
    services, runner, commander, notifier, _, local_repo, remote_dir = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=2)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    runner.start_loop()
    try:
        # Start project
        res_start = commander.start(pid, actor=actor)
        assert res_start.ok is True

        # Module 1 completes and awaits approval
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL)

        # Approve module 1
        res_app1 = commander.approve(pid, actor=actor)
        assert res_app1.ok is True

        # Module 2 completes and awaits approval
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL)

        # Approve module 2 -> runs final regression -> COMPLETED
        res_app2 = commander.approve(pid, actor=actor)
        assert res_app2.ok is True

        await _wait_for_state(services, pid, RunState.COMPLETED)

        # Verification assertions
        with services.session_factory() as session:
            mods = (
                session.query(models_core.Module)
                .filter(models_core.Module.project_id == pid)
                .order_by(models_core.Module.order_index.asc())
                .all()
            )
            assert len(mods) == 2
            assert all(m.status == ModuleStatus.PASSED for m in mods)

            # Contract frozen after module 1
            freeze = current_freeze(services.session_factory, pid)  # type: ignore[arg-type]  # type check workaround
            assert freeze is not None
            assert freeze.contract_version >= 1

            # ModuleFile rows exist
            files = session.query(models_core.ModuleFile).all()
            assert len(files) > 0

            # Event hash chain valid
            assert services.event_log.verify_chain(session, pid).ok is True

        # Base branch contains merges
        log_out = local_repo.run("log", "--oneline", "main").stdout
        assert "mod-1" in log_out.lower() or "completed module 1" in log_out.lower()

        # Remote repository does NOT have gladron/* branches
        remote_branches = (
            await asyncio.to_thread(
                subprocess.run,
                ["git", "branch", "-a"],
                cwd=remote_dir,
                capture_output=True,
                text=True,
            )
        ).stdout
        assert "gladron/mod-1" not in remote_branches
        assert "gladron/mod-2" not in remote_branches

        # Notifications emitted
        assert len(notifier.notifications) >= 2
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


# -----------------------------------------------------------------------------
# Scenario S2: Induced failure + fix ladder recovery
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s2_induced_failure_and_fix_ladder(tmp_path: Path) -> None:
    """S2: Module 2 attempt 1 fails via cheat-skip; attempt 2 passes via fix prompt."""
    services, runner, commander, _notifier, state_file, _, _ = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=2)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    runner.start_loop()
    try:
        commander.start(pid, actor=actor)

        # Module 1 passes
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL)

        # Set up module 2: attempt 1 cheat-skip, attempt 2 ok
        state_file.write_text(json.dumps({"modes": ["cheat-skip", "ok"]}), encoding="utf-8")

        # Approve module 1 -> starts module 2
        commander.approve(pid, actor=actor)

        # Module 2 attempt 1 fails -> attempt 2 succeeds -> reaches AWAITING_APPROVAL
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL)

        with services.session_factory() as session:
            mod2 = session.get(models_core.Module, "mod-2")
            assert mod2 is not None
            # code_attempts recorded at least 1 failure
            assert mod2.code_attempts >= 1

        # Approve module 2 to finish
        commander.approve(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.COMPLETED)
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


# -----------------------------------------------------------------------------
# Scenario S3: 5 failures halt at max attempts + whisper resume
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s3_max_attempts_halt_and_whisper_resume(tmp_path: Path) -> None:
    """S3: 5 failures lead to HALTED_MAX_ATTEMPTS; whisper resets attempts and passes."""
    services, runner, commander, notifier, state_file, _, _ = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=1)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    # Configure worker to simulate 5 failure attempts
    state_file.write_text(
        json.dumps({"modes": ["cheat-stub", "cheat-stub", "cheat-stub", "cheat-stub", "cheat-stub"]}),
        encoding="utf-8",
    )

    runner.start_loop()
    try:
        commander.start(pid, actor=actor)

        # Reaches HALTED_MAX_ATTEMPTS
        await _wait_for_state(services, pid, RunState.HALTED_MAX_ATTEMPTS, timeout_s=75.0)

        # Urgent notification emitted
        assert any(n.urgent for n in notifier.notifications)

        # Halt report exists in brain
        halt_files = [f for f in (tmp_path / "brain").iterdir() if f.name.startswith("HaltReport")]
        assert len(halt_files) > 0

        # Now whisper instructions and reset worker to ok
        state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")
        res_whisper = commander.whisper(
            pid,
            "Please remove all stubs and implement the required functions completely.",
            actor=actor,
        )
        assert res_whisper.ok is True
        assert res_whisper.state == RunState.PREPARING

        # Resumed attempt passes
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL)

        # Approve -> COMPLETED
        commander.approve(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.COMPLETED)
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


# -----------------------------------------------------------------------------
# Scenario S4: Policy tamper streak leads to HALTED_POLICY
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s4_policy_tamper_streak_halted_policy(tmp_path: Path) -> None:
    """S4: 3 consecutive policy tamper violations lead to HALTED_POLICY."""
    services, runner, commander, _, state_file, _, _ = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=1)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    state_file.write_text(json.dumps({"mode": "edit-protected"}), encoding="utf-8")

    runner.start_loop()
    try:
        commander.start(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.HALTED_POLICY, timeout_s=30.0)
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


# -----------------------------------------------------------------------------
# Scenario S5: Push guard rejects gladron/* push, push_after_pass pushes base
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s5_push_guard_and_push_after_pass(tmp_path: Path) -> None:
    """S5: Worker push is rejected by pre-push hook; push_after_pass pushes base branch."""
    services, runner, commander, _, state_file, local_repo, remote_dir = _build_test_harness(
        tmp_path, auto_pilot=False, push_after_pass=True
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=1)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    # Install real hooks in local repo
    install_hooks(
        local_repo,
        project_id=pid,
        webhook_url="http://127.0.0.1:8000/api/webhooks/git-event",
        secret="secret123_min_32_characters_long!",
        push_token="token123_min_32_characters_long!",
    )

    # Worker mode "push" attempts to push gladron/mod-1 directly to origin and fails
    push_attempt = await asyncio.to_thread(
        subprocess.run,
        ["git", "push", "origin", "main:refs/heads/gladron/mod-1"],
        cwd=local_repo.path,
        capture_output=True,
        text=True,
    )
    assert push_attempt.returncode != 0
    assert "reserved" in push_attempt.stderr.lower() or "failed to push" in push_attempt.stderr.lower()

    # Now run happy path module
    state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")
    runner.start_loop()
    try:
        commander.start(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL)
        commander.approve(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.COMPLETED)

        # Remote repository has the main branch updated
        remote_log = (
            await asyncio.to_thread(
                subprocess.run,
                ["git", "log", "--oneline", "main"],
                cwd=remote_dir,
                capture_output=True,
                text=True,
            )
        ).stdout
        assert len(remote_log.strip().splitlines()) >= 2
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


# -----------------------------------------------------------------------------
# Scenario S6: Infra dispatch retry and quota auto-pause/resume
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s6_infra_retries_and_quota_pause_resume(tmp_path: Path) -> None:
    """S6: Dispatch retries do not consume code attempts; quota error pauses and auto-resumes."""
    services, runner, commander, _, state_file, _, _ = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=1)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    # Quota mode triggers 429
    state_file.write_text(json.dumps({"modes": ["quota", "ok"]}), encoding="utf-8")

    runner.start_loop()
    try:
        commander.start(pid, actor=actor)

        # Quota pause triggered
        await _wait_for_state(services, pid, RunState.PAUSED, timeout_s=15.0)

        # Fast-forward resume: commander resume
        res_resume = commander.resume(pid, actor=actor)
        assert res_resume.ok is True

        # Now worker runs "ok" and completes
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL)
        commander.approve(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.COMPLETED)
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


class _TestRecoveryPorts:
    def __init__(self, repo: GitRepo) -> None:
        self.repo = repo
    def orphan_worktrees(self, project_id: str) -> list[Path]:
        return []
    def remove_worktree(self, project_id: str, path: Path) -> bool:
        return True
    def orphan_quarantine_dirs(self) -> list[Path]:
        return []
    def remove_dir(self, path: Path) -> bool:
        return True
    def branch_head(self, project_id: str, branch: str) -> str | None:
        res = subprocess.run(
            ["git", "rev-parse", "--verify", branch],
            cwd=self.repo.path,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip() if res.returncode == 0 else None
    def drain_spool(self, project_id: str) -> list[GitEvent]:
        return []
    def worker_processes(self, project_id: str) -> list[int]:
        return []
    def kill_pid(self, pid: int) -> None:
        _ = pid
    def hooks_ok(self, project_id: str) -> bool:
        return True


# -----------------------------------------------------------------------------
# Scenario S7: Crash recovery reconciles state and resumes attempt
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s7_crash_recovery_reconciles_and_resumes(tmp_path: Path) -> None:
    """S7: Runner stops during WORKING; recovery reconciles and resumes execution."""
    services, runner, commander, _, state_file, _, _ = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=1)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    # Slow worker
    state_file.write_text(json.dumps({"mode": "slow"}), encoding="utf-8")

    runner.start_loop()
    try:
        commander.start(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.WORKING)
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()

    # Reconcile project and build fresh services
    state_file.write_text(json.dumps({"mode": "ok"}), encoding="utf-8")
    services2, runner2, commander2, _, _, local_repo2, _ = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    rec_ports = _TestRecoveryPorts(local_repo2)
    action = await reconcile_project(services2, rec_ports, pid)
    assert action.new_state == RunState.BLOCKED_INFRA

    runner2.start_loop()
    try:
        commander2.resume(pid, actor=actor)
        await _wait_for_state(services2, pid, RunState.AWAITING_APPROVAL, timeout_s=60.0)
        commander2.approve(pid, actor=actor)
        await _wait_for_state(services2, pid, RunState.COMPLETED, timeout_s=60.0)
    finally:
        await runner2.stop_loop()
        getattr(runner2, "cleanup_processes", lambda: None)()


# -----------------------------------------------------------------------------
# Scenario S8: Emergency abort terminates hanging worker
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s8_emergency_abort_hanging_worker(tmp_path: Path) -> None:
    """S8: Abort command terminates worker process tree and cleans worktrees."""
    services, runner, commander, _, state_file, _, _ = _build_test_harness(
        tmp_path, auto_pilot=False
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=1)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    state_file.write_text(json.dumps({"mode": "hang"}), encoding="utf-8")

    runner.start_loop()
    try:
        commander.start(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.WORKING)

        # Abort while worker is hanging
        res_abort = commander.abort(pid, actor=actor)
        assert res_abort.ok is True
        assert res_abort.state == RunState.ABORTED

        # Runner state reaches ABORTED
        await _wait_for_state(services, pid, RunState.ABORTED)
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()


# -----------------------------------------------------------------------------
# Scenario S9: Auto-pilot cap 1 and manual override force-pass
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s9_auto_pilot_cap_and_force_pass(tmp_path: Path) -> None:
    """S9: Auto-pilot cap advances once automatically; force_pass sets override."""
    services, runner, commander, _, _state_file, _, _ = _build_test_harness(
        tmp_path, auto_pilot=True, auto_pilot_cap=1
    )
    pid = "0" * 31 + "1"
    _seed_modules(services.session_factory, pid, tmp_path, count=4)  # type: ignore[arg-type]  # type check workaround
    actor = UserActor("admin", "cli")

    runner.start_loop()
    try:
        commander.start(pid, actor=actor)

        # Module 1 completes automatically, auto-pilot cap=1 reached, stops at AWAITING_APPROVAL for mod 2
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL, timeout_s=40.0)

        with services.session_factory() as session:
            m1 = session.get(models_core.Module, "mod-1")
            assert m1 is not None and m1.status == ModuleStatus.PASSED

        # Approve module 2 -> passes -> stops at AWAITING_APPROVAL for mod 3
        commander.approve(pid, actor=actor)
        await _wait_for_state(services, pid, RunState.AWAITING_APPROVAL, timeout_s=40.0)

        # Force pass module 4 manually
        reason = "Manually verified through independent security audit and external review."
        # Set state to HALTED_MAX_ATTEMPTS for force pass simulation
        with services.session_factory() as session:
            p_row = session.get(models_core.Project, pid)
            assert p_row is not None
            p_row.run_state = RunState.HALTED_MAX_ATTEMPTS
            p_row.current_module_id = "mod-4"
            m4 = session.get(models_core.Module, "mod-4")
            if m4 is not None:
                m4.status = ModuleStatus.HALTED
            session.commit()

        # Ensure branch head exists with a commit for force pass merge
        b4 = services.git.prepare_branch(pid, "mod-4")
        (b4.worktree / "src").mkdir(parents=True, exist_ok=True)
        (b4.worktree / "src" / "generated_mod_4.py").write_text("# mod 4 code\n", encoding="utf-8")
        await asyncio.to_thread(
            subprocess.run,
            ["git", "add", "-A"],
            cwd=b4.worktree,
            check=True,
            capture_output=True,
        )
        await asyncio.to_thread(
            subprocess.run,
            ["git", "commit", "-m", "worker mod 4 initial commit"],
            cwd=b4.worktree,
            check=True,
            capture_output=True,
        )

        res_fp = commander.force_pass(pid, reason=reason, actor=actor)
        assert res_fp.ok is True
        assert res_fp.state == RunState.COMPLETED

        with services.session_factory() as session:
            proj = session.get(models_core.Project, pid)
            assert proj is not None
            assert proj.auto_pilot is False
            assert proj.settings_json.get("override_unacknowledged") is True
    finally:
        await runner.stop_loop()
        getattr(runner, "cleanup_processes", lambda: None)()
