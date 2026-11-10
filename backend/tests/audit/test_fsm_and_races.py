"""FSM completeness, optimistic concurrency, and race condition audit tests."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import hypothesis.strategies as st
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import given, settings
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.blast_radius import (
    Hunk,
    compute_blast_radius,
    plan_regression,
)
from app.codemap.freshness import MapManager
from app.codemap.provider import (
    CodeGraph,
    GraphSummary,
    QueryResult,
    Symbol,
    SymbolKind,
)
from app.codemap.registry import ProviderRegistry
from app.core.config import Settings, ensure_data_dirs
from app.core.enums import RunState
from app.core.errors import IllegalTransition, StaleStateError
from app.core.event_log import EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.ports import RunServices
from app.core.redactor import Redactor
from app.core.state_machine import (
    ALLOWED,
    TERMINAL,
    allowed_targets,
    is_terminal,
)
from app.core.triage import Commander, CommandResult
from app.core.types import ProbeResult
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.git.webhook import GitEvent, ReplayCache, build_webhook_router
from app.memory.actor import UserActor

# ---------------------------------------------------------------------------
# Fixtures & Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def fsm_env(tmp_path: Path) -> tuple[FsmStore, EventLog, sessionmaker[Session]]:
    """Create in-memory SQLite DB, EventLog, and FsmStore for concurrency testing."""
    engine = make_engine(tmp_path / "fsm.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    bus = EventBus()
    event_log = EventLog(tmp_path / "events", Redactor(), bus=bus)
    fsm = FsmStore(session_factory, event_log)
    return fsm, event_log, session_factory


def _seed_project(
    session_factory: sessionmaker[Session],
    project_id: str,
    initial_state: RunState = RunState.IDLE,
    initial_version: int = 1,
) -> None:
    """Insert a seed Project row in the database."""
    with session_scope(session_factory) as session:
        proj = models_core.Project(
            id=project_id,
            name=f"Project {project_id}",
            target_repo_path=f"target/{project_id}",
            run_state=initial_state,
            run_version=initial_version,
        )
        session.add(proj)


# ---------------------------------------------------------------------------
# 1. FSM Completeness & Reachability
# ---------------------------------------------------------------------------


def test_fsm_completeness_and_reachability() -> None:
    """Verify state machine completeness, terminal states, and full reachability from IDLE."""
    # 1. Every RunState appears in ALLOWED
    for state in RunState:
        assert state in ALLOWED, f"RunState.{state.name} missing from ALLOWED"

    # 2. Every non-terminal state has at least one outgoing transition
    for state in RunState:
        if not is_terminal(state):
            targets = allowed_targets(state)
            assert len(targets) > 0, f"Non-terminal state {state.name} has no outgoing transitions"

    # 3. Terminal states have no outgoing transitions
    for term_state in TERMINAL:
        targets = allowed_targets(term_state)
        assert len(targets) == 0, f"Terminal state {term_state.name} has outgoing transitions: {targets}"

    # 4. Graph search: Every state is reachable from IDLE
    reachable: set[RunState] = {RunState.IDLE}
    queue: list[RunState] = [RunState.IDLE]
    while queue:
        curr = queue.pop(0)
        for nxt in allowed_targets(curr):
            if nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)

    all_states = set(RunState)
    missing = all_states - reachable
    assert missing == set(), f"Unreachable states from IDLE: {[s.name for s in missing]}"


@settings(max_examples=500, deadline=None)
@given(st.lists(st.sampled_from(list(RunState)), min_size=1, max_size=15))
def test_hypothesis_fsm_walk(actions: list[RunState]) -> None:
    """Hypothesis walk: random action sequences never leave RunState nor decrease version."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    with tempfile.TemporaryDirectory() as td:
        event_log = EventLog(Path(td), Redactor(), bus=EventBus())
        fsm = FsmStore(session_factory, event_log)

        project_id = "hyp_proj"
        _seed_project(session_factory, project_id, RunState.IDLE, 1)

        current_state, current_version = fsm.get_state(project_id)
        assert isinstance(current_state, RunState)
        assert current_version == 1

        for target in actions:
            with contextlib.suppress(IllegalTransition, StaleStateError):
                fsm.transition(
                    project_id,
                    target,
                    expected_version=current_version,
                    reason="hypothesis step",
                )

            new_state, new_version = fsm.get_state(project_id)
            assert isinstance(new_state, RunState)
            assert new_version >= current_version, "run_version decreased"
            current_state = new_state
            current_version = new_version


# ---------------------------------------------------------------------------
# 2. Optimistic Concurrency on FsmStore
# ---------------------------------------------------------------------------


def test_optimistic_concurrency_barrier(tmp_path: Path) -> None:
    """Concurrent transitions with same expected_version: exactly 1 succeeds, other gets StaleStateError."""
    engine = make_engine(tmp_path / "race.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    event_log = EventLog(tmp_path / "events", Redactor(), bus=EventBus())
    fsm = FsmStore(session_factory, event_log)

    for trial in range(50):
        project_id = f"race_{trial}"
        _seed_project(session_factory, project_id, RunState.IDLE, 1)

        barrier = threading.Barrier(2)
        successes: list[str] = []
        stale_errors: list[str] = []

        def worker(
            thread_id: str,
            p_id: str = project_id,
            b: threading.Barrier = barrier,
            succ: list[str] = successes,
            stale: list[str] = stale_errors,
        ) -> None:
            b.wait()
            try:
                fsm.transition(
                    p_id,
                    RunState.PREPARING,
                    expected_version=1,
                    reason=f"thread {thread_id}",
                )
                succ.append(thread_id)
            except StaleStateError as exc:
                stale.append(str(exc))

        t1 = threading.Thread(target=worker, args=("A",))
        t2 = threading.Thread(target=worker, args=("B",))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert len(successes) == 1, f"Trial {trial}: expected 1 success, got {successes}"
        assert len(stale_errors) == 1, f"Trial {trial}: expected 1 StaleStateError, got {len(stale_errors)}"

        final_state, final_version = fsm.get_state(project_id)
        assert final_state == RunState.PREPARING
        assert final_version == 2

        with session_scope(session_factory) as session:
            verification = event_log.verify_chain(session, project_id)
            assert verification.ok, f"Trial {trial}: hash chain verification failed: {verification.reason}"
            assert verification.checked == 1


# ---------------------------------------------------------------------------
# 3. Approval Double-Click via Commander
# ---------------------------------------------------------------------------


def test_approval_double_click(tmp_path: Path) -> None:
    """Two concurrent approve commands through Commander: one succeeds, second returns ok=False."""
    engine = make_engine(tmp_path / "approve.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    event_log = EventLog(tmp_path / "events", Redactor(), bus=EventBus())
    fsm = FsmStore(session_factory, event_log)

    project_id = "p_approve"
    _seed_project(session_factory, project_id, RunState.AWAITING_APPROVAL, 1)

    cfg = Settings()
    # Mock minimal RunServices
    services = RunServices(
        session_factory=session_factory,
        fsm=fsm,
        event_log=event_log,
        settings_for=lambda pid: cfg,
        prompts=None,  # type: ignore[arg-type]  # type check workaround
        preflight=None,  # type: ignore[arg-type]  # type check workaround
        git=None,  # type: ignore[arg-type]  # type check workaround
        worker=None,  # type: ignore[arg-type]  # type check workaround
        completion=None,  # type: ignore[arg-type]  # type check workaround
        verifier=None,  # type: ignore[arg-type]  # type check workaround
        maps=None,  # type: ignore[arg-type]  # type check workaround
        memory=None,  # type: ignore[arg-type]  # type check workaround
        forensic=None,  # type: ignore[arg-type]  # type check workaround
        slicer=None,  # type: ignore[arg-type]  # type check workaround
        notify=None,  # type: ignore[arg-type]  # type check workaround
        push=None,  # type: ignore[arg-type]  # type check workaround
        clock=lambda: datetime.now(UTC),
        sleep=lambda s: asyncio.sleep(0),
        new_task_id=lambda: "t1",
    )

    wakes: list[str] = []
    commander = Commander(services=services, wake=lambda pid: wakes.append(pid))
    user = UserActor(name="alice", channel="cli")

    barrier = threading.Barrier(2)
    results: list[CommandResult] = []

    def run_approve() -> None:
        barrier.wait()
        try:
            res = commander.approve(project_id, actor=user)
            results.append(res)
        except Exception as exc:
            results.append(CommandResult(ok=False, state=RunState.AWAITING_APPROVAL, message=str(exc)))

    t1 = threading.Thread(target=run_approve)
    t2 = threading.Thread(target=run_approve)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(results) == 2
    # Exactly one command executed the transition; the other saw the advanced state or failed
    approved = [r for r in results if r.ok and r.message == "approved"]
    assert len(approved) == 1, f"Expected exactly 1 transition, got {len(approved)}"

    # End state is PREPARING and exactly 1 wake was triggered
    final_state, final_version = fsm.get_state(project_id)
    assert final_state == RunState.PREPARING
    assert final_version == 2
    assert len(wakes) == 1


# ---------------------------------------------------------------------------
# 4. Duplicate Webhook Replay Protection
# ---------------------------------------------------------------------------


def test_duplicate_webhooks_replay_prevention() -> None:
    """Same signed commit event delivered 5 times concurrently: exactly 1 starts verification."""
    secret = "a" * 64
    project_id = "0" * 32
    sha = "b" * 40
    branch = "gladron/mod-1"
    now_ts = 1700000000

    payload_dict = {"sha": sha, "branch": branch, "ts": now_ts}
    body = json.dumps(payload_dict).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    events_received: list[GitEvent] = []
    replay = ReplayCache(clock=lambda: float(now_ts))

    router = build_webhook_router(
        secret_for=lambda pid: secret if pid == project_id else None,
        on_event=lambda ev: events_received.append(ev),
        replay=replay,
        clock=lambda: float(now_ts),
    )

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    headers = {
        "X-Gladron-Project": project_id,
        "X-Gladron-Signature": sig,
        "Content-Type": "application/json",
    }

    barrier = threading.Barrier(5)
    responses: list[int] = []

    def send_webhook() -> None:
        barrier.wait()
        resp = client.post("/api/webhooks/git-event", content=body, headers=headers)
        responses.append(resp.status_code)

    threads = [threading.Thread(target=send_webhook) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(responses) == 5
    assert responses.count(200) == 1, f"Expected exactly 1 HTTP 200, got: {responses}"
    assert responses.count(401) == 4, f"Expected 4 HTTP 401 replay rejections, got: {responses}"
    assert len(events_received) == 1, "Verification callback was triggered more than once"
    assert events_received[0].sha == sha


# ---------------------------------------------------------------------------
# 5. Map-Refresh Single Flight & Retry After Failure
# ---------------------------------------------------------------------------


class _FakeMapProvider:
    """Fake CodeMapProvider tracking build calls and simulating delays/failures."""

    name: str = "fake"

    def __init__(self) -> None:
        self.build_count = 0
        self.should_fail = False

    def probe(self) -> ProbeResult:
        return ProbeResult(name="fake", ok=True, detail="ok", version="1.0")

    def build(self, repo: Path, out_dir: Path, *, commit: str | None) -> GraphSummary:
        self.build_count += 1
        if self.should_fail:
            raise RuntimeError("simulated codemap builder failure")
        time.sleep(0.05)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "graph.json").write_text("{}", encoding="utf-8")
        return GraphSummary(
            provider="fake",
            node_count=1,
            edge_count=0,
            languages=["python"],
            degraded=False,
        )

    def update(self, repo: Path, out_dir: Path, *, commit: str | None) -> GraphSummary:
        return self.build(repo, out_dir, commit=commit)

    def load(self, out_dir: Path) -> CodeGraph:
        return CodeGraph(symbols=[], edges=[])

    def query(self, out_dir: Path, question: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="", truncated=False)

    def path(self, out_dir: Path, source: str, target: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="", truncated=False)

    def explain(self, out_dir: Path, symbol: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="", truncated=False)


@pytest.mark.asyncio
async def test_map_refresh_single_flight(tmp_path: Path) -> None:
    """20 concurrent ensure_fresh calls execute only 1 build; failure is retried."""
    engine = make_engine(tmp_path / "map.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    fake_provider = _FakeMapProvider()
    data_dirs = ensure_data_dirs(tmp_path)

    registry = ProviderRegistry(
        providers={"fake": fake_provider},
        preferred="fake",
        fallback="fake",
    )
    manager = MapManager(
        registry=registry,
        dirs=data_dirs,
        session_factory=session_factory,
    )

    project_id = "p_map_race"
    _seed_project(session_factory, project_id, RunState.IDLE, 1)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    checkout = repo
    commit_sha = "c" * 40

    # 1. 20 concurrent ensure_fresh calls
    tasks = [
        manager.ensure_fresh(project_id, repo, checkout, commit_sha)
        for _ in range(20)
    ]
    results = await asyncio.gather(*tasks)

    assert len(results) == 20
    assert fake_provider.build_count == 1, f"Expected 1 build, got {fake_provider.build_count}"
    assert all(r.ok for r in results)
    assert all(r.commit == commit_sha for r in results)

    # 2. Simulated failure is not cached forever; retry works
    await asyncio.sleep(2.1)
    new_commit = "d" * 40
    fake_provider.should_fail = True

    res_fail = await manager.ensure_fresh(project_id, repo, checkout, new_commit)
    assert not res_fail.ok

    # Recovery: provider succeeds on subsequent call
    await asyncio.sleep(2.1)
    fake_provider.should_fail = False
    retry_res = await manager.ensure_fresh(project_id, repo, checkout, new_commit)
    assert retry_res.ok
    assert retry_res.commit == new_commit


# ---------------------------------------------------------------------------
# 6. Blast Radius False Negatives & Milestone Full Regression
# ---------------------------------------------------------------------------


def test_static_blast_radius_misses_dynamic_dispatch() -> None:
    """Static blast radius misses dynamic dispatch (getattr/registry), but milestone=True runs all."""
    # Module 1 invokes Module 3 via getattr(m3, 'handler') -> no static AST edge
    sym1 = Symbol(
        id="m1:call_dynamic",
        name="call_dynamic",
        kind=SymbolKind.FUNCTION,
        file="backend/app/m1.py",
        line_start=1,
        line_end=10,
    )
    sym3 = Symbol(
        id="m3:handler",
        name="handler",
        kind=SymbolKind.FUNCTION,
        file="backend/app/m3.py",
        line_start=1,
        line_end=10,
    )
    # File symbols
    file1 = Symbol(
        id="file:m1.py",
        name="m1.py",
        kind=SymbolKind.FILE,
        file="backend/app/m1.py",
        line_start=1,
        line_end=10,
    )
    file3 = Symbol(
        id="file:m3.py",
        name="m3.py",
        kind=SymbolKind.FILE,
        file="backend/app/m3.py",
        line_start=1,
        line_end=10,
    )

    # Empty edge set: no static reference exists
    graph = CodeGraph(
        symbols=[sym1, sym3, file1, file3],
        edges=[],
    )

    # Module ownership
    file_to_mod = {
        "backend/app/m1.py": "mod-1",
        "backend/app/m3.py": "mod-3",
    }

    # Hunk modifying Module 3's handler
    hunk = Hunk(file="backend/app/m3.py", start=5, end=8)

    # 1. Compute blast radius
    radius = compute_blast_radius(
        graph=graph,
        hunks=[hunk],
        deleted_files=[],
        file_to_module=file_to_mod,
        current_module_id="mod-3",
    )

    # Static analysis: mod-1 is NOT detected in impacted modules
    assert "mod-1" not in radius.impacted_modules
    assert not radius.low_confidence

    # 2. Standard static regression plan (milestone=False)
    plan_static = plan_regression(
        radius,
        passed_module_ids=["mod-1", "mod-2"],
        milestone=False,
    )
    # Static plan misses module 1
    assert "mod-1" not in plan_static.modules_to_run
    assert not plan_static.run_all_prior

    # 3. Milestone regression plan (milestone=True)
    plan_milestone = plan_regression(
        radius,
        passed_module_ids=["mod-1", "mod-2"],
        milestone=True,
    )
    # Milestone regression DOES run all prior passed modules, catching the break in mod-1
    assert "mod-1" in plan_milestone.modules_to_run
    assert plan_milestone.run_all_prior
    assert "milestone: run all prior" in plan_milestone.reasons
