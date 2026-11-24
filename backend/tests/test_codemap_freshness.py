"""Unit and integration tests for code map freshness, trusted builds, and worker publishing."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import (
    IGNORE_LINES,
    MAP_DIR_DEFAULT,
    MapManager,
    ensure_info_exclude,
    publish_worker_map,
    trusted_map_dir,
    write_graph_ignore,
)
from app.codemap.provider import (
    CodeGraph,
    GraphSummary,
    QueryResult,
    Symbol,
    SymbolKind,
)
from app.codemap.registry import ProviderRegistry
from app.core.config import ensure_data_dirs
from app.core.errors import ExecError, PathEscapeError, ValidationFailure
from app.core.safe_exec import safe_run
from app.core.types import ProbeResult
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CodeMapState

PID: Final[str] = "test-project-1"
SHA1: Final[str] = "0123456789abcdef0123456789abcdef01234567"
SHA2: Final[str] = "abcdef0123456789abcdef0123456789abcdef01"
SHA3: Final[str] = "1111222233334444555566667777888899990000"
SHA4: Final[str] = "aaaabbbbccccddddeeeeffff0000111122223333"
SHA5: Final[str] = "9999888877776666555544443333222211110000"
SHA6: Final[str] = "ababababcdcdcdcdefefefef0101010123232323"


class FakeClock:
    """Controllable clock for deterministically testing debounce windows."""

    def __init__(self, initial: float = 100.0) -> None:
        self.current = initial

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


class FakeProvider:
    """Configurable fake implementing CodeGraphProvider for MapManager tests."""

    def __init__(
        self,
        name: str,
        *,
        ok: bool = True,
        degraded: bool = False,
        sleep_s: float = 0.0,
        fail: bool = False,
    ) -> None:
        self.name = name
        self.ok = ok
        self.degraded = degraded
        self.sleep_s = sleep_s
        self.fail = fail
        self.build_calls = 0
        self.update_calls = 0

    def probe(self) -> ProbeResult:
        return ProbeResult(name=self.name, ok=self.ok, detail="probe ok" if self.ok else "probe failed")

    def build(self, repo: Path, out_dir: Path, *, commit: str | None = None) -> GraphSummary:
        self.build_calls += 1
        if self.sleep_s > 0:
            time.sleep(self.sleep_s)
        if self.fail:
            raise ExecError(f"{self.name} build failed intentional")
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "graph.json").write_text(
            json.dumps({"provider": self.name, "commit": commit}),
            encoding="utf-8",
        )
        (out_dir / "GRAPH_REPORT.md").write_text("# Report\n", encoding="utf-8")
        (out_dir / "graph.html").write_text("<html></html>\n", encoding="utf-8")
        return GraphSummary(
            provider=self.name,
            provider_version="1.0.0",
            schema_version="1.0",
            commit=commit,
            node_count=10,
            edge_count=15,
            languages=["python"],
            degraded=self.degraded,
            notes=["test note"],
        )

    def update(self, repo: Path, out_dir: Path, *, commit: str | None = None) -> GraphSummary:
        self.update_calls += 1
        if self.sleep_s > 0:
            time.sleep(self.sleep_s)
        if self.fail:
            raise ExecError(f"{self.name} update failed intentional")
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "graph.json").write_text(
            json.dumps({"provider": self.name, "commit": commit, "updated": True}),
            encoding="utf-8",
        )
        return GraphSummary(
            provider=self.name,
            provider_version="1.0.0",
            schema_version="1.0",
            commit=commit,
            node_count=12,
            edge_count=18,
            languages=["python"],
            degraded=self.degraded,
            notes=["test note updated"],
        )

    def load(self, out_dir: Path) -> CodeGraph:
        content = (out_dir / "graph.json").read_text(encoding="utf-8")
        data = json.loads(content)
        sym = Symbol(
            id=f"{self.name}::sym",
            name=f"{self.name}_sym",
            kind=SymbolKind.FUNCTION,
            file="mod.py",
        )
        return CodeGraph(symbols=[sym], edges=[], notes=[data.get("provider", self.name)])

    def query(self, out_dir: Path, question: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="query ok", exit_code=0, truncated=False)

    def path(self, out_dir: Path, source: str, target: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="path ok", exit_code=0, truncated=False)

    def explain(self, out_dir: Path, symbol: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="explain ok", exit_code=0, truncated=False)


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    res_init = safe_run(["git", "init"], cwd=path, timeout_s=30.0)
    assert res_init.returncode == 0
    safe_run(["git", "config", "user.email", "tester@gladron.local"], cwd=path, timeout_s=30.0)
    safe_run(["git", "config", "user.name", "GladronTester"], cwd=path, timeout_s=30.0)
    return path


def _make_db_session_factory() -> sessionmaker[Session]:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as session:
        proj = Project(
            id=PID,
            name="Test Freshness Project",
            target_repo_path="/test/repo",
        )
        session.add(proj)
        session.commit()
    return factory


def test_trusted_map_dir_validation(tmp_path: Path) -> None:
    """Verify trusted_map_dir constructs correct path and raises ValidationFailure otherwise."""
    dirs = ensure_data_dirs(tmp_path / "data")

    # Valid commits (7 to 64 hex characters)
    p7 = trusted_map_dir(dirs, "p1", "1234567")
    assert p7 == dirs.projects / "p1" / "codemap" / "1234567"

    p40 = trusted_map_dir(dirs, "p1", SHA1)
    assert p40 == dirs.projects / "p1" / "codemap" / SHA1

    p64 = trusted_map_dir(dirs, "p1", "a" * 64)
    assert p64 == dirs.projects / "p1" / "codemap" / ("a" * 64)

    # Invalid commits
    with pytest.raises(ValidationFailure, match="invalid commit SHA"):
        trusted_map_dir(dirs, "p1", "123456")  # too short (< 7)

    with pytest.raises(ValidationFailure, match="invalid commit SHA"):
        trusted_map_dir(dirs, "p1", "a" * 65)  # too long (> 64)

    with pytest.raises(ValidationFailure, match="invalid commit SHA"):
        trusted_map_dir(dirs, "p1", "ABCDEF1234567")  # uppercase

    with pytest.raises(ValidationFailure, match="invalid commit SHA"):
        trusted_map_dir(dirs, "p1", "not_a_sha!!")

    with pytest.raises(ValidationFailure, match="invalid commit SHA"):
        trusted_map_dir(dirs, "p1", "")


def test_write_graph_ignore(tmp_path: Path) -> None:
    """Verify write_graph_ignore creates .graphifyignore with default lines and never overwrites existing."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    # First write creates file
    target = write_graph_ignore(checkout)
    assert target.is_file()
    content1 = target.read_text(encoding="utf-8")
    for pattern in IGNORE_LINES:
        assert pattern in content1

    # Overwrite test: modify content and call write_graph_ignore again
    target.write_text("CUSTOM_LINE\n", encoding="utf-8")
    target2 = write_graph_ignore(checkout)
    assert target2 == target
    assert target.read_text(encoding="utf-8") == "CUSTOM_LINE\n"


def test_ensure_info_exclude_normal_repo_and_worktree(tmp_path: Path) -> None:
    """Verify ensure_info_exclude adds entries once, supports worktrees, and never touches .gitignore."""
    # 1. Normal git repo
    repo = _init_git_repo(tmp_path / "main_repo")
    added1 = ensure_info_exclude(repo, [f"{MAP_DIR_DEFAULT}/", ".venv/"])
    assert added1 is True

    # Idempotent call
    added2 = ensure_info_exclude(repo, [f"{MAP_DIR_DEFAULT}/", ".venv/"])
    assert added2 is False

    exclude_file = repo / ".git" / "info" / "exclude"
    assert exclude_file.is_file()
    content = exclude_file.read_text(encoding="utf-8")
    assert f"{MAP_DIR_DEFAULT}/\n" in content
    assert ".venv/\n" in content

    # .gitignore was NOT created or touched
    assert not (repo / ".gitignore").exists()

    # 2. Git worktree
    (repo / "README.md").write_text("# Initial\n", encoding="utf-8")
    safe_run(["git", "add", "README.md"], cwd=repo, timeout_s=30.0)
    safe_run(["git", "commit", "-m", "initial commit"], cwd=repo, timeout_s=30.0)

    wt = tmp_path / "worktree_repo"
    res_wt = safe_run(["git", "worktree", "add", str(wt), "HEAD"], cwd=repo, timeout_s=30.0)
    assert res_wt.returncode == 0
    assert (wt / ".git").is_file()  # Worktree has a .git file pointing to gitdir

    wt_added1 = ensure_info_exclude(wt, [f"{MAP_DIR_DEFAULT}/"])
    assert wt_added1 is True

    wt_added2 = ensure_info_exclude(wt, [f"{MAP_DIR_DEFAULT}/"])
    assert wt_added2 is False
    assert not (wt / ".gitignore").exists()


def test_publish_worker_map_and_git_status_clean(tmp_path: Path) -> None:
    """Verify publish_worker_map copies outputs and leaves git status clean."""
    repo = _init_git_repo(tmp_path / "worker_repo")
    (repo / "app.py").write_text("print('app')\n", encoding="utf-8")
    safe_run(["git", "add", "app.py"], cwd=repo, timeout_s=30.0)
    safe_run(["git", "commit", "-m", "app init"], cwd=repo, timeout_s=30.0)

    # Trusted map output dir
    trusted_dir = tmp_path / "trusted"
    trusted_dir.mkdir()
    (trusted_dir / "graph.json").write_text('{"nodes": 5}\n', encoding="utf-8")
    (trusted_dir / "GRAPH_REPORT.md").write_text("# Report\n", encoding="utf-8")
    (trusted_dir / "graph.html").write_text("<html></html>\n", encoding="utf-8")

    published = publish_worker_map(trusted_dir, repo)
    assert published == repo / MAP_DIR_DEFAULT
    assert (published / "graph.json").read_text(encoding="utf-8") == '{"nodes": 5}\n'
    assert (published / "GRAPH_REPORT.md").read_text(encoding="utf-8") == "# Report\n"
    assert not (published / "graph.html").exists()

    # Git status remains clean because info/exclude was configured
    res_status = safe_run(["git", "status", "--short"], cwd=repo, timeout_s=30.0)
    assert res_status.returncode == 0
    assert res_status.stdout.strip() == ""
    assert not (repo / ".gitignore").exists()


def test_publish_worker_map_atomic_overwrite_and_tamper(tmp_path: Path) -> None:
    """Verify publish_worker_map atomically replaces an existing map and overwrites tampered worker files."""
    repo = _init_git_repo(tmp_path / "worker_repo2")
    trusted_dir = tmp_path / "trusted2"
    trusted_dir.mkdir()
    (trusted_dir / "graph.json").write_text('{"v": 1}\n', encoding="utf-8")

    # First publish
    published = publish_worker_map(trusted_dir, repo)
    assert (published / "graph.json").read_text(encoding="utf-8") == '{"v": 1}\n'

    # Tamper with file in worker map
    (published / "graph.json").write_text('{"TAMPERED": true}\n', encoding="utf-8")
    assert "TAMPERED" in (published / "graph.json").read_text(encoding="utf-8")

    # Second publish with updated trusted output
    (trusted_dir / "graph.json").write_text('{"v": 2}\n', encoding="utf-8")
    publish_worker_map(trusted_dir, repo)
    assert (published / "graph.json").read_text(encoding="utf-8") == '{"v": 2}\n'


def test_publish_worker_map_escape_rejection(tmp_path: Path) -> None:
    """Verify publish_worker_map rejects target escaping the repository boundary."""
    repo = tmp_path / "repo"
    repo.mkdir()
    trusted = tmp_path / "trusted"
    trusted.mkdir()

    with pytest.raises(PathEscapeError):
        publish_worker_map(trusted, repo, map_dir_name="../escaped")


@pytest.mark.asyncio
async def test_build_trusted_success_and_degraded(tmp_path: Path) -> None:
    """Verify build_trusted writes OK state on success and DEGRADED state on fallback provider."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    # Case 1: Healthy provider -> OK
    healthy_p = FakeProvider("healthy", ok=True, degraded=False)
    reg = ProviderRegistry(
        {"healthy": healthy_p, "builtin": healthy_p},
        preferred="healthy",
        fallback="builtin",
    )
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory)

    res1 = await manager.build_trusted(PID, checkout, SHA1)
    assert res1.ok is True
    assert res1.degraded is False
    assert res1.provider == "healthy"

    with session_factory() as session:
        row1 = session.scalars(
            select(CodeMapState).where(CodeMapState.commit_sha == SHA1)
        ).first()
        assert row1 is not None
        assert row1.status == "OK"
        assert row1.stats_json["node_count"] == 10

    # Case 2: Degraded fallback provider -> DEGRADED
    failing_pref = FakeProvider("pref", ok=False)
    degraded_fb = FakeProvider("fb", ok=True, degraded=True)
    reg2 = ProviderRegistry(
        {"pref": failing_pref, "fb": degraded_fb},
        preferred="pref",
        fallback="fb",
    )
    manager2 = MapManager(registry=reg2, dirs=dirs, session_factory=session_factory)

    res2 = await manager2.build_trusted(PID, checkout, SHA2)
    assert res2.ok is True
    assert res2.degraded is True
    assert res2.provider == "fb"

    with session_factory() as session:
        row2 = session.scalars(
            select(CodeMapState).where(CodeMapState.commit_sha == SHA2)
        ).first()
        assert row2 is not None
        assert row2.status == "DEGRADED"


@pytest.mark.asyncio
async def test_build_trusted_provider_exception_does_not_raise(tmp_path: Path) -> None:
    """Verify provider exception returns ok=False, records FAILED in DB, and never raises."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    failing_p = FakeProvider("failing", ok=True, fail=True)
    reg = ProviderRegistry(
        {"failing": failing_p, "builtin": failing_p},
        preferred="failing",
        fallback="builtin",
    )
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory)

    res = await manager.build_trusted(PID, checkout, SHA3)
    assert res.ok is False
    assert res.degraded is True
    assert "intentional" in res.message

    with session_factory() as session:
        row = session.scalars(
            select(CodeMapState).where(CodeMapState.commit_sha == SHA3)
        ).first()
        assert row is not None
        assert row.status == "FAILED"
        assert "intentional" in str(row.stats_json.get("error"))


@pytest.mark.asyncio
async def test_build_trusted_timeout_does_not_raise(tmp_path: Path) -> None:
    """Verify build timeout records FAILED state and returns ok=False without raising."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    slow_p = FakeProvider("slow", ok=True, sleep_s=1.0)
    reg = ProviderRegistry(
        {"slow": slow_p, "builtin": slow_p},
        preferred="slow",
        fallback="builtin",
    )
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory, build_timeout_s=0.05)

    res = await manager.build_trusted(PID, checkout, SHA4)
    assert res.ok is False
    assert res.degraded is True
    assert "timed out" in res.message

    with session_factory() as session:
        row = session.scalars(
            select(CodeMapState).where(CodeMapState.commit_sha == SHA4)
        ).first()
        assert row is not None
        assert row.status == "FAILED"


@pytest.mark.asyncio
async def test_build_trusted_single_flight(tmp_path: Path) -> None:
    """Verify concurrent build_trusted calls for the same commit invoke provider only once."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    provider = FakeProvider("singleflight", ok=True, sleep_s=0.1)
    reg = ProviderRegistry(
        {"singleflight": provider, "builtin": provider},
        preferred="singleflight",
        fallback="builtin",
    )
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory)

    # Launch two concurrent calls for the same commit SHA5
    t1 = asyncio.create_task(manager.build_trusted(PID, checkout, SHA5))
    t2 = asyncio.create_task(manager.build_trusted(PID, checkout, SHA5))
    res1, res2 = await asyncio.gather(t1, t2)

    assert res1.ok is True
    assert res2.ok is True
    assert provider.build_calls == 1  # Exactly one provider invocation

    # A separate commit invokes provider separately (incremental update since earlier trusted dir exists)
    res3 = await manager.build_trusted(PID, checkout, SHA6)
    assert res3.ok is True
    assert provider.update_calls == 1
    assert provider.build_calls + provider.update_calls == 2


@pytest.mark.asyncio
async def test_ensure_fresh_reuse_existing_and_debounce(tmp_path: Path) -> None:
    """Verify ensure_fresh reuses existing state, respects debounce window, and publishes worker map."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    repo = _init_git_repo(tmp_path / "repo")
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    provider = FakeProvider("freshness", ok=True)
    reg = ProviderRegistry(
        {"freshness": provider, "builtin": provider},
        preferred="freshness",
        fallback="builtin",
    )
    fake_clock = FakeClock(100.0)
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory, clock=fake_clock)

    # 1. Initial build and publish
    res1 = await manager.ensure_fresh(PID, repo, checkout, SHA1)
    assert res1.ok is True
    assert provider.build_calls == 1
    assert (repo / MAP_DIR_DEFAULT / "graph.json").is_file()

    # 2. Debounce window (< 2s) shares same result immediately
    fake_clock.advance(1.0)
    res2 = await manager.ensure_fresh(PID, repo, checkout, SHA1)
    assert res2 == res1
    assert provider.build_calls == 1

    # 3. Debounce window expired (> 2s), but existing CodeMapState in DB + dir exists -> reuses existing map
    fake_clock.advance(3.0)
    res3 = await manager.ensure_fresh(PID, repo, checkout, SHA1)
    assert res3.ok is True
    assert res3.message == "reused existing map"
    assert provider.build_calls == 1  # Still no rebuild!


@pytest.mark.asyncio
async def test_ensure_fresh_timeout_fallback(tmp_path: Path) -> None:
    """Verify ensure_fresh times out and returns degraded fallback without raising."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    repo = tmp_path / "repo"
    repo.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    slow_p = FakeProvider("slow_fresh", ok=True, sleep_s=1.0)
    reg = ProviderRegistry(
        {"slow_fresh": slow_p, "builtin": slow_p},
        preferred="slow_fresh",
        fallback="builtin",
    )
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory)

    res = await manager.ensure_fresh(PID, repo, checkout, SHA4, wait_s=0.05)
    assert res.ok is False
    assert res.degraded is True
    assert "map refresh timed out; run full regression, no pruning" in res.message


def test_latest_ok_and_load_graph_isolation(tmp_path: Path) -> None:
    """Verify latest_ok retrieves newest OK/DEGRADED row and load_graph is isolated."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    repo = _init_git_repo(tmp_path / "repo")
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    provider = FakeProvider("prov", ok=True)
    reg = ProviderRegistry({"prov": provider, "builtin": provider}, preferred="prov", fallback="builtin")
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory)

    # Initially None
    assert manager.latest_ok(PID) is None

    # Build SHA1
    asyncio.run(manager.build_trusted(PID, checkout, SHA1))
    latest = manager.latest_ok(PID)
    assert latest is not None
    assert latest.commit_sha == SHA1
    assert latest.status == "OK"

    # Publish worker map
    trusted_dir = trusted_map_dir(dirs, PID, SHA1)
    publish_worker_map(trusted_dir, repo)

    # Load graph succeeds from trusted dir
    graph = manager.load_graph(PID, SHA1)
    assert graph is not None
    assert "prov::sym" in graph.symbols

    # Corrupt worker map completely
    worker_graph_file = repo / MAP_DIR_DEFAULT / "graph.json"
    worker_graph_file.write_text("CORRUPTED_GARBAGE_JSON!!!", encoding="utf-8")

    # load_graph STILL succeeds because worker map is NEVER read by load_graph!
    graph2 = manager.load_graph(PID, SHA1)
    assert graph2 is not None
    assert "prov::sym" in graph2.symbols


@pytest.mark.asyncio
async def test_build_trusted_sole_caller_exception_never_emits_unretrieved_future(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When build_trusted raises with no secondary waiter, GC must not log unretrieved future."""
    import gc

    from app.codemap.freshness import MapResult

    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    provider = FakeProvider("prov", ok=True)
    reg = ProviderRegistry(
        {"prov": provider, "builtin": provider},
        preferred="prov",
        fallback="builtin",
    )
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory)

    async def _boom(*_args: object, **_kwargs: object) -> MapResult:
        raise RuntimeError("simulated unguarded failure")

    monkeypatch.setattr(manager, "_execute_build_or_update", _boom)

    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(dict(ctx)))
    try:
        with pytest.raises(RuntimeError, match="simulated unguarded failure"):
            await manager.build_trusted(PID, checkout, SHA1)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(prev_handler)

    assert not any(
        "Future exception was never retrieved" in str(ctx.get("message", ""))
        for ctx in loop_errors
    )


@pytest.mark.asyncio
async def test_build_trusted_registry_resolve_error_returns_failed_result(
    tmp_path: Path,
) -> None:
    """When ProviderRegistry.resolve() raises ExecError, build_trusted returns ok=False and records FAILED."""
    from app.core.errors import ExecError

    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    failing_pref = FakeProvider("pref", ok=False)
    failing_fb = FakeProvider("builtin", ok=False)
    reg = ProviderRegistry(
        {"pref": failing_pref, "builtin": failing_fb},
        preferred="pref",
        fallback="builtin",
    )
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory)

    # Verify resolve() itself raises ExecError when both preferred and fallback fail probe
    with pytest.raises(ExecError):
        reg.resolve()

    res = await manager.build_trusted(PID, checkout, SHA2)
    assert res.ok is False
    assert res.degraded is True
    assert res.provider == "unknown"
    assert res.summary is None
    assert res.message

    with session_factory() as session:
        row = session.scalars(
            select(CodeMapState).where(CodeMapState.commit_sha == SHA2)
        ).first()
        assert row is not None
        assert row.status == "FAILED"
        assert row.provider == "unknown"


@pytest.mark.asyncio
async def test_ensure_fresh_timeout_does_not_cancel_concurrent_waiter_or_poison_cache(
    tmp_path: Path,
) -> None:
    """When one ensure_fresh caller times out, concurrent waiters finish cleanly without CancelledError."""
    dirs = ensure_data_dirs(tmp_path / "data")
    session_factory = _make_db_session_factory()
    repo = tmp_path / "repo"
    repo.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    slow_p = FakeProvider("slow_shared", ok=True, sleep_s=0.18)
    reg = ProviderRegistry(
        {"slow_shared": slow_p, "builtin": slow_p},
        preferred="slow_shared",
        fallback="builtin",
    )
    fake_clock = FakeClock(500.0)
    manager = MapManager(registry=reg, dirs=dirs, session_factory=session_factory, clock=fake_clock)

    caller1 = asyncio.create_task(manager.ensure_fresh(PID, repo, checkout, SHA5, wait_s=0.05))
    await asyncio.sleep(0.01)
    caller2 = asyncio.create_task(manager.ensure_fresh(PID, repo, checkout, SHA5, wait_s=2.0))

    res1, res2 = await asyncio.gather(caller1, caller2)
    assert res1.ok is False
    assert "timed out" in res1.message
    assert res2.ok is True
    assert res2.provider == "slow_shared"
    assert slow_p.build_calls == 1

    # Immediate follow-up call within 2s debounce window succeeds (not poisoned by res1 timeout)
    res3 = await manager.ensure_fresh(PID, repo, checkout, SHA5, wait_s=2.0)
    assert res3.ok is True
