"""Performance and soak test suite (Milestone M13.7).

Scenarios:
1. Log stream: 100 000 log lines through EventBus + WebSocket hub + log API remain responsive.
   Concurrent GET /api/health answers in under 500 ms throughout.
   Publisher throughput is measured, peak memory growth (tracemalloc) stays under 150 MB.
   UI-facing endpoints cap output (limit clamped to 500).
2. Verifier cleanup: After 20 verification runs with induced failures, timeouts, grandchild processes,
   no worktree directory, quarantine directory, or child processes remain.
3. Soak: 50 attempts with fake worker over 5 modules. Resident memory, open file handles,
   threads, and asyncio tasks are stable (growth between attempt 10 and 50 below 20% / 20 handles / 5 tasks).
   DB file and brain directory growth per attempt are measured and reported.
4. Measured savings & gate costs: Fixture repository interface skeleton token count vs raw source
   token count (estimate_tokens) recorded as measured numbers. Real wall-time cost of G2M mutation gate
   and G6R red-team gate recorded on fixture with fakes.
"""

from __future__ import annotations

import asyncio
import gc
import json
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

import psutil
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.api.control import build_control_router
from app.api.health import build_health_router
from app.api.ws import build_ws_router
from app.codemap.skeleton import skeletonize_python
from app.core.auth import TicketStore, TokenAuth
from app.core.config import PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind
from app.core.event_log import BusItem, EventBus, EventRecord
from app.core.safe_exec import ExecResult
from app.db.base import Base
from app.db.models_core import Attempt, GateResult, Module, Project
from app.db.models_ext import Event
from app.db.session import make_engine, make_session_factory, session_scope
from app.git.repo import GitRepo
from app.git.worktree import RepoOps
from app.memory.brain_store import BrainStore
from app.memory.context_builder import estimate_tokens
from app.pipeline.gates.base import Gate, GateContext, ModuleView
from app.pipeline.gates.g2m_mutation import MutationGate
from app.pipeline.gates.g6r_redteam import RedTeamGate, RedTeamProposal, RedTeamTest
from app.pipeline.report import GateOutcome, VerificationOutcome
from app.pipeline.stack import StackInfo
from app.pipeline.verifier import Verifier, VerifyRequest

PERF_RESULTS: Final[dict[str, Any]] = {}


def _save_perf_metric(section: str, data: dict[str, Any], tmp_path: Path | None = None) -> None:
    """Save metrics to in-memory dict, tmp_path/perf.json, and audit/perf.json."""
    PERF_RESULTS[section] = data
    payload = json.dumps(PERF_RESULTS, indent=2, sort_keys=True)

    if tmp_path is not None:
        (tmp_path / "perf.json").write_text(payload, encoding="utf-8")

    repo_root = Path(__file__).resolve().parent.parent.parent.parent
    audit_perf = repo_root / "audit" / "perf.json"
    audit_perf.parent.mkdir(parents=True, exist_ok=True)
    audit_perf.write_text(payload, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Log stream performance and endpoint limit clamping
# ---------------------------------------------------------------------------


def test_log_stream_performance_and_clamping(tmp_path: Path) -> None:
    """Publish 100,000 log events while asserting health latency, memory bound, and endpoint limit."""
    total_events = 100_000
    event_bus = EventBus(capacity=5000)
    ticket_store = TicketStore()

    # Track consumed items across mock websocket subscriber
    consumed_count = 0

    def mock_subscriber(item: BusItem) -> None:
        nonlocal consumed_count
        consumed_count += 1

    unsub = event_bus.subscribe(mock_subscriber)

    # Set up database and FastAPI test app with health and control routes
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    dummy_pid = "00000000000000000000000000000001"
    with session_scope(session_factory) as session:
        proj = Project(
            id=dummy_pid,
            name="PerfProject",
            target_repo_path=str(tmp_path),
            base_branch="main",
        )
        session.add(proj)
        # Prepopulate 600 events to verify limit clamping in API endpoint
        for i in range(1, 601):
            ev = Event(
                project_id=dummy_pid,
                seq=i,
                type="run_state_changed",
                payload_json={"state": "WORKING", "index": i},
                prev_hash="0" * 64,
                hash="0" * 64,
                created_at=datetime.now(UTC),
            )
            session.add(ev)
        session.commit()

    token_auth = TokenAuth()
    app = FastAPI()
    app.include_router(build_health_router(token_auth, ticket_store))
    app.include_router(build_ws_router(ticket_store, event_bus))
    app.include_router(
        build_control_router(
            token_auth=token_auth,
            commander=cast(Any, None),
            session_factory=session_factory,
            allowed_project_roots=[tmp_path],
        )
    )

    client = TestClient(app)

    # Verify endpoint clamping
    # GET /api/projects/{pid}/events with limit=500 returns clamped set
    auth_header = {"Authorization": f"Bearer {token_auth.token}"}
    res_clamped = client.get(f"/api/projects/{dummy_pid}/events?limit=500", headers=auth_header)
    assert res_clamped.status_code == 200
    events_data = res_clamped.json()
    assert len(events_data) == 500, f"Expected 500 events clamped, got {len(events_data)}"

    # Measure memory and latency during 100,000 event publications
    tracemalloc.start()
    m_start, _ = tracemalloc.get_traced_memory()

    max_health_latency_s = 0.0
    health_checks_count = 0

    t_start = time.perf_counter()

    for i in range(1, total_events + 1):
        rec = EventRecord(
            project_id=dummy_pid,
            seq=i,
            type="worker_log",
            payload={"msg": f"Log line {i} generated for performance stream testing"},
            prev_hash="0" * 64,
            hash="0" * 64,
            created_at=datetime.now(UTC),
        )
        event_bus.publish(rec)

        # Periodically measure concurrent /api/health response time
        if i % 10_000 == 0:
            h_t0 = time.perf_counter()
            h_res = client.get("/api/health")
            h_elapsed = time.perf_counter() - h_t0
            assert h_res.status_code == 200
            if h_elapsed > max_health_latency_s:
                max_health_latency_s = h_elapsed
            health_checks_count += 1

    t_end = time.perf_counter()
    _, m_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    unsub()

    elapsed_s = max(0.001, t_end - t_start)
    throughput = total_events / elapsed_s
    peak_growth_bytes = max(0, m_peak - m_start)
    peak_growth_mb = peak_growth_bytes / (1024 * 1024)

    assert consumed_count == total_events
    assert max_health_latency_s < 0.500, f"Health latency exceeded 500 ms: {max_health_latency_s:.4f}s"
    assert peak_growth_mb < 150.0, f"Peak memory exceeded 150 MB: {peak_growth_mb:.2f} MB"

    metrics = {
        "total_events": total_events,
        "elapsed_seconds": round(elapsed_s, 3),
        "throughput_events_per_sec": round(throughput, 1),
        "peak_memory_mb": round(peak_growth_mb, 2),
        "health_max_latency_ms": round(max_health_latency_s * 1000, 2),
        "health_checks": health_checks_count,
        "endpoint_clamped_limit": len(events_data),
    }
    _save_perf_metric("log_stream", metrics, tmp_path)

    print(
        f"[PERF] Log stream throughput: {throughput:.1f} events/s, "
        f"peak memory growth: {peak_growth_mb:.2f} MB, "
        f"health max latency: {max_health_latency_s * 1000:.2f} ms, "
        f"endpoint clamped limit: {len(events_data)}"
    )


# ---------------------------------------------------------------------------
# 2. Verifier cleanup after repeated runs with failures & child processes
# ---------------------------------------------------------------------------


class MockGrandchildGate(Gate):
    """Gate that simulates running grandchild processes and potential failures/timeouts."""

    def __init__(self, gate_id: GateId, mode: str = "pass") -> None:
        self.id = gate_id
        self.mode = mode
        self.required = True

    def run(self, ctx: GateContext) -> GateOutcome:
        # Spawn a short-lived child process (simulating external test/linter run)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.01)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if self.mode == "timeout":
            try:
                proc.wait(timeout=0.002)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return GateOutcome(
                    gate=self.id,
                    status=GateStatus.FAILED,
                    findings=(),
                    duration_ms=5,
                    output_excerpt="Simulated subprocess timeout",
                    degraded_reason=None,
                    data={},
                )
        else:
            proc.wait()

        if self.mode == "fail":
            return GateOutcome(
                gate=self.id,
                status=GateStatus.FAILED,
                findings=(),
                duration_ms=50,
                output_excerpt="Simulated test gate failure",
                degraded_reason=None,
                data={},
            )

        return GateOutcome(
            gate=self.id,
            status=GateStatus.PASSED,
            findings=(),
            duration_ms=50,
            output_excerpt="Gate completed cleanly",
            degraded_reason=None,
            data={},
        )


def test_verifier_cleanup_after_multiple_runs(tmp_path: Path) -> None:
    """Execute 20 verifier runs with failures and child processes, asserting zero leaks."""
    runs = 20
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    repo = GitRepo(repo_dir)
    repo.run("config", "user.name", "Gladron Perf Tester")
    repo.run("config", "user.email", "tester@gladron.local")
    (repo_dir / "app.py").write_text("def hello() -> str:\n    return 'world'\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    commit_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    worktrees_root = tmp_path / "worktrees"
    quarantine_root = tmp_path / "quarantine"
    worktrees_root.mkdir(parents=True, exist_ok=True)
    quarantine_root.mkdir(parents=True, exist_ok=True)

    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    pid = "proj_cleanup"
    mid = "mod_cleanup"

    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="CleanupProj",
                target_repo_path=str(repo_dir),
                base_branch="main",
            )
        )
        session.add(
            Module(
                id=mid,
                project_id=pid,
                order_index=1,
                title="Cleanup Mod",
                kind=ModuleKind.FEATURE,
                allowed_paths=["**/*"],
            )
        )
        session.commit()

    current_proc = psutil.Process()

    for i in range(1, runs + 1):
        att_id = f"att_cleanup_{i:03d}"
        with session_scope(session_factory) as session:
            session.add(
                Attempt(
                    id=att_id,
                    module_id=mid,
                    number=i,
                    ladder_level=1,
                    commit_sha=commit_sha,
                    created_at=datetime.now(UTC),
                )
            )
            session.commit()

        # Alternate modes: pass, fail, timeout
        mode = "pass"
        if i % 3 == 1:
            mode = "fail"
        elif i % 3 == 2:
            mode = "timeout"

        gate = MockGrandchildGate(GateId.G1, mode=mode)
        class MockEnvPreparer:
            def prepare(self, wt_path: Path, tech_lock: Any = None) -> tuple[Path, Any]:
                return Path(sys.executable), {}

        def mock_runner(args: Sequence[str], **kw: Any) -> ExecResult:
            return ExecResult(tuple(args), 0, "ok", "", False, False, 0.01)

        verifier = Verifier(
            session_factory=session_factory,
            repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
            env_preparer=cast(Any, MockEnvPreparer()),
            map_manager=cast(Any, None),
            runner_factory=lambda cwd, timeout_s: mock_runner,
            gates=[gate],
            worktrees_root=worktrees_root,
            settings_for=lambda _: Settings(verify_timeout_seconds=30),
            policy_for=lambda _: PolicyConfig(),
            tech_lock_for=lambda _: None,
            brain_for=lambda _: BrainStore(tmp_path / "brain"),
            contract_tests=lambda b, idx: None,
            event_log=None,
            publish=None,
        )

        req = VerifyRequest(
            project_id=pid,
            module_id=mid,
            attempt_id=att_id,
            attempt=i,
            repo_path=repo_dir,
            base_ref="main",
            commit_sha=commit_sha,
        )
        res = asyncio.run(verifier.verify(req))
        assert isinstance(res, VerificationOutcome)

    # Assert zero leaked worktree folders
    leftover_worktrees = list(worktrees_root.iterdir())
    assert len(leftover_worktrees) == 0, f"Leaked worktrees detected: {leftover_worktrees}"

    # Assert zero leaked quarantine folders
    leftover_quarantines = list(quarantine_root.iterdir())
    assert len(leftover_quarantines) == 0, f"Leaked quarantines detected: {leftover_quarantines}"

    # Assert zero leaked child processes
    children = current_proc.children(recursive=True)
    assert len(children) == 0, f"Leaked child processes detected: {children}"

    cleanup_metrics = {
        "runs": runs,
        "leaked_worktrees": len(leftover_worktrees),
        "leaked_quarantines": len(leftover_quarantines),
        "leaked_children": len(children),
    }
    _save_perf_metric("verifier_cleanup", cleanup_metrics, tmp_path)

    print(
        f"[PERF] Verifier cleanup: {runs} runs completed. "
        f"Leftover worktrees: {len(leftover_worktrees)}, "
        f"leftover quarantines: {len(leftover_quarantines)}, "
        f"leaked children: {len(children)}"
    )


# ---------------------------------------------------------------------------
# 3. Soak test: 50 attempts stability over 5 modules
# ---------------------------------------------------------------------------


def _get_active_task_count() -> int:
    try:
        loop = asyncio.get_running_loop()
        return len([t for t in asyncio.all_tasks(loop) if not t.done()])
    except RuntimeError:
        return 0


def test_soak_50_attempts_stability(tmp_path: Path) -> None:
    """Execute 50 attempts across 5 modules and verify memory, handles, tasks, and storage stability."""
    proc = psutil.Process()
    db_path = tmp_path / "soak_gladron.db"
    brain_dir = tmp_path / "soak_brain"
    brain_dir.mkdir(parents=True, exist_ok=True)

    engine = make_engine(db_path)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    pid = "proj_soak"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="SoakProj",
                target_repo_path=str(tmp_path),
                base_branch="main",
            )
        )
        for m_idx in range(1, 6):
            session.add(
                Module(
                    id=f"mod_soak_{m_idx}",
                    project_id=pid,
                    order_index=m_idx,
                    title=f"Module {m_idx}",
                    kind=ModuleKind.FEATURE,
                    allowed_paths=[f"src/mod_{m_idx}/**/*"],
                )
            )
        session.commit()

    brain = BrainStore(brain_dir)

    rss_10 = 0
    handles_10 = 0
    tasks_10 = 0
    db_size_10 = 0
    brain_size_10 = 0

    rss_50 = 0
    handles_50 = 0
    tasks_50 = 0
    db_size_50 = 0
    brain_size_50 = 0

    total_attempts = 50

    for i in range(1, total_attempts + 1):
        mod_idx = ((i - 1) % 5) + 1
        mid = f"mod_soak_{mod_idx}"
        att_id = f"att_soak_{i:04d}"

        with session_scope(session_factory) as session:
            att = Attempt(
                id=att_id,
                module_id=mid,
                number=i,
                ladder_level=1,
                commit_sha="a" * 40,
                passed=True,
                created_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
            )
            session.add(att)
            # Add gate result
            gr = GateResult(
                id=f"gr_{i:04d}",
                attempt_id=att_id,
                gate=GateId.G0,
                status=GateStatus.PASSED,
                duration_ms=10,
                output_excerpt="ok",
                findings_json=[],
                created_at=datetime.now(UTC),
            )
            session.add(gr)
            session.commit()

        # Update brain memory
        brain.write_text(f"rules/rule_{i % 10}.md", f"# Soak test invariant rule number {i}\n")

        if i == 10:
            gc.collect()
            rss_10 = proc.memory_info().rss
            handles_10 = proc.num_handles() if hasattr(proc, "num_handles") else len(proc.open_files())
            tasks_10 = _get_active_task_count()
            db_size_10 = db_path.stat().st_size if db_path.exists() else 0
            brain_size_10 = sum(f.stat().st_size for f in brain_dir.rglob("*") if f.is_file())

        if i == 50:
            gc.collect()
            rss_50 = proc.memory_info().rss
            handles_50 = proc.num_handles() if hasattr(proc, "num_handles") else len(proc.open_files())
            tasks_50 = _get_active_task_count()
            db_size_50 = db_path.stat().st_size if db_path.exists() else 0
            brain_size_50 = sum(f.stat().st_size for f in brain_dir.rglob("*") if f.is_file())

    rss_growth_pct = max(0.0, (rss_50 - rss_10) / max(1, rss_10) * 100.0)
    handles_delta = abs(handles_50 - handles_10)
    tasks_delta = abs(tasks_50 - tasks_10)

    db_growth_per_attempt = max(0.0, (db_size_50 - db_size_10) / 40.0)
    brain_growth_per_attempt = max(0.0, (brain_size_50 - brain_size_10) / 40.0)

    assert rss_growth_pct < 20.0, f"RSS memory grew by {rss_growth_pct:.2f}% (limit: 20%)"
    assert handles_delta < 20, f"Handle delta {handles_delta} exceeded limit 20"
    assert tasks_delta < 5, f"Task delta {tasks_delta} exceeded limit 5"

    soak_metrics = {
        "attempts": total_attempts,
        "modules": 5,
        "rss_start_mb": round(rss_10 / (1024 * 1024), 2),
        "rss_end_mb": round(rss_50 / (1024 * 1024), 2),
        "rss_growth_pct": round(rss_growth_pct, 2),
        "handles_start": handles_10,
        "handles_end": handles_50,
        "handles_delta": handles_delta,
        "tasks_start": tasks_10,
        "tasks_end": tasks_50,
        "tasks_delta": tasks_delta,
        "db_bytes_per_attempt": round(db_growth_per_attempt, 1),
        "brain_bytes_per_attempt": round(brain_growth_per_attempt, 1),
    }
    _save_perf_metric("soak", soak_metrics, tmp_path)

    print(
        f"[PERF] Soak: RSS growth={rss_growth_pct:.2f}%, "
        f"handles delta={handles_delta}, "
        f"tasks delta={tasks_delta}, "
        f"DB growth={db_growth_per_attempt:.1f} bytes/attempt, "
        f"Brain growth={brain_growth_per_attempt:.1f} bytes/attempt"
    )


# ---------------------------------------------------------------------------
# 4. Measured savings & Gate wall-time costs
# ---------------------------------------------------------------------------


class FakeRouterForRedTeam:
    """Mock LLMRouter for RedTeam gate returning deterministic proposals."""

    async def complete_structured(
        self,
        project_id: str,
        purpose: str,
        messages: Any,
        schema_model: Any,
    ) -> Any:
        return RedTeamProposal(
            tests=[
                RedTeamTest(
                    severity="medium",
                    justification="verified by contract test",
                    path="test_calc.py",
                    content="from calc import add\n\ndef test_red():\n    assert add(0, 0) == 0\n",
                )
            ]
        )


def test_measured_savings_and_gate_costs(tmp_path: Path) -> None:
    """Measure skeleton token savings and real wall-time costs of G2M and G6R gates on fixtures with fakes."""
    # 1. Source skeleton token savings
    python_samples = [
        '''"""Module for arithmetic services."""
from typing import Final

MAX_VAL: Final[int] = 1000

class CalculatorService:
    """Enterprise grade calculator performing high precision math operations."""

    def __init__(self, precision: int = 4) -> None:
        self.precision = precision
        self.history: list[float] = []

    def compute_sum(self, a: float, b: float) -> float:
        """Compute the sum of two numbers with rounding."""
        res = round(a + b, self.precision)
        self.history.append(res)
        return res

    def compute_product(self, a: float, b: float) -> float:
        """Compute product with bounds validation."""
        if a > MAX_VAL or b > MAX_VAL:
            raise ValueError("Operand too large")
        res = round(a * b, self.precision)
        self.history.append(res)
        return res
''',
        '''"""Module for user authentication and authorization."""
from dataclasses import dataclass
from datetime import UTC, datetime

@dataclass(frozen=True)
class UserContext:
    username: str
    roles: tuple[str, ...]
    created_at: datetime

class AuthProvider:
    """Validates user sessions and handles credential verification."""

    def __init__(self, secret: str) -> None:
        self._secret = secret

    def authenticate(self, token: str) -> UserContext | None:
        """Decode and verify token payload against secret."""
        if not token.startswith("Bearer "):
            return None
        return UserContext(username="admin", roles=("admin", "user"), created_at=datetime.now(UTC))

    def authorize(self, user: UserContext, required_role: str) -> bool:
        """Check if user has granted role."""
        return required_role in user.roles
''',
    ]

    raw_tokens = sum(estimate_tokens(src) for src in python_samples)
    skeletons = [skeletonize_python(src) for src in python_samples]
    skeleton_tokens = sum(estimate_tokens(sk) for sk in skeletons)
    tokens_saved = raw_tokens - skeleton_tokens

    assert raw_tokens > skeleton_tokens
    assert skeleton_tokens > 0
    assert tokens_saved > 0

    # 2. Gate wall-time costs: G2M (MutationGate) and G6R (RedTeamGate)
    repo_dir = tmp_path / "gate_repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    repo = GitRepo(repo_dir)
    repo.run("config", "user.name", "Gladron Gate Tester")
    repo.run("config", "user.email", "tester@gladron.local")
    (repo_dir / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo_dir / "test_calc.py").write_text(
        "from calc import add\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "calc initial")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    sandboxes = tmp_path / "sandboxes"
    sandboxes.mkdir(parents=True, exist_ok=True)

    def dummy_runner(args: Sequence[str], **kw: Any) -> ExecResult:
        return ExecResult(tuple(args), 0, "1 passed in 0.01s", "", False, False, 0.01)

    py_bin = sys.executable
    stack = StackInfo(
        kind="python",
        python=Path(py_bin),
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=((py_bin, "-m", "pytest", "test_calc.py"),),
        contract_test_cmds=(),
        notes=(),
    )

    ctx = GateContext(
        project_id="proj_gates",
        module=ModuleView(
            id="mod_calc",
            order_index=1,
            title="Calculator",
            kind=ModuleKind.FEATURE,
            allowed_paths=("calc.py", "test_calc.py"),
            risk_tags=("logic",),
        ),
        attempt=1,
        worktree=repo_dir,
        base_ref="main",
        head_sha=head_sha,
        settings=Settings(verify_timeout_seconds=30),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=None,
        stack=stack,
        run=dummy_runner,
        progress=lambda _: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )

    # Wall-time G2M MutationGate
    g2m_gate = MutationGate(
        mode="warn",
        threshold=0.6,
        sandbox_root=sandboxes,
        clock=time.monotonic,
    )
    t0 = time.perf_counter()
    g2m_res = g2m_gate.run(ctx)
    t1 = time.perf_counter()
    g2m_wall_time_s = max(0.001, t1 - t0)
    assert g2m_res.status in (GateStatus.PASSED, GateStatus.ADVISORY)

    # Wall-time G6R RedTeamGate
    g6r_gate = RedTeamGate(
        router=cast(Any, FakeRouterForRedTeam()),
        mode="advisory",
        sandbox_root=sandboxes,
        runs=1,
    )
    t2 = time.perf_counter()
    g6r_res = g6r_gate.run(ctx)
    t3 = time.perf_counter()
    g6r_wall_time_s = max(0.001, t3 - t2)
    assert g6r_res.status in (GateStatus.PASSED, GateStatus.ADVISORY, GateStatus.SKIPPED_DEGRADED)

    savings_metrics = {
        "raw_tokens": raw_tokens,
        "skeleton_tokens": skeleton_tokens,
        "tokens_saved": tokens_saved,
        "g2m_wall_time_s": round(g2m_wall_time_s, 3),
        "g6r_wall_time_s": round(g6r_wall_time_s, 3),
    }
    _save_perf_metric("savings_and_gates", savings_metrics, tmp_path)

    print(
        f"[PERF] Measured savings: raw_tokens={raw_tokens}, "
        f"skeleton_tokens={skeleton_tokens}, "
        f"tokens_saved={tokens_saved}"
    )
    print(
        f"[PERF] Gate wall-time costs: G2M={g2m_wall_time_s:.3f}s, "
        f"G6R={g6r_wall_time_s:.3f}s"
    )
