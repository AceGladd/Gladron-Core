"""Unit and integration tests for CodeMapService and CodeMapPointerProvider."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapManager, trusted_map_dir
from app.codemap.pointer import MIRROR_TEXT, POINTER_TEXT, CodeMapPointerProvider
from app.codemap.provider import (
    CodeGraph,
    GraphSummary,
    QueryResult,
)
from app.codemap.registry import ProviderRegistry
from app.codemap.service import CodeMapService
from app.core.auth import RateLimiter
from app.core.config import ensure_data_dirs
from app.core.errors import ExecError, ValidationFailure
from app.core.types import ProbeResult
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CodeMapState
from app.memory.context_builder import ContextBuilder, ContextRequest

PID: Final[str] = "test-project-service"
COMMIT_SHA: Final[str] = "0123456789abcdef0123456789abcdef01234567"


class FakeClock:
    """Controllable clock for deterministically testing rate limiting."""

    def __init__(self, initial: float = 100.0) -> None:
        self.current = initial

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


class FakeProvider:
    """Fake CodeGraphProvider implementation recording invocations and injecting outputs."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.last_out_dir: Path | None = None
        self.last_method: str | None = None
        self.last_args: tuple[object, ...] = ()
        self.next_result: QueryResult = QueryResult(ok=True, text="ok", exit_code=0, truncated=False)
        self.next_exception: Exception | None = None

    def probe(self) -> ProbeResult:
        return ProbeResult(name=self.name, ok=True, detail="fake provider active")

    def build(self, repo: Path, out_dir: Path, *, commit: str | None) -> GraphSummary:
        return GraphSummary(
            provider=self.name,
            provider_version="1.0.0",
            schema_version="1.0",
            commit=commit,
            node_count=10,
            edge_count=20,
            languages=["python"],
            degraded=False,
        )

    def update(self, repo: Path, out_dir: Path, *, commit: str | None) -> GraphSummary:
        return self.build(repo, out_dir, commit=commit)

    def load(self, out_dir: Path) -> CodeGraph:
        return CodeGraph(symbols=(), edges=())

    def query(self, out_dir: Path, question: str, *, timeout_s: float = 30.0) -> QueryResult:
        self.last_out_dir = out_dir
        self.last_method = "query"
        self.last_args = (question,)
        if self.next_exception is not None:
            raise self.next_exception
        return self.next_result

    def path(self, out_dir: Path, source: str, target: str, *, timeout_s: float = 30.0) -> QueryResult:
        self.last_out_dir = out_dir
        self.last_method = "path"
        self.last_args = (source, target)
        if self.next_exception is not None:
            raise self.next_exception
        return self.next_result

    def explain(self, out_dir: Path, symbol: str, *, timeout_s: float = 30.0) -> QueryResult:
        self.last_out_dir = out_dir
        self.last_method = "explain"
        self.last_args = (symbol,)
        if self.next_exception is not None:
            raise self.next_exception
        return self.next_result


def _make_db_session_factory() -> sessionmaker[Session]:
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as session:
        proj = Project(
            id=PID,
            name="Test Service Project",
            target_repo_path="/test/repo",
        )
        session.add(proj)
        session.commit()
    return factory


def _make_registry(fake_prov: FakeProvider) -> ProviderRegistry:
    return ProviderRegistry(
        {"fake": fake_prov, "builtin": fake_prov},
        preferred="fake",
        fallback="builtin",
    )


def test_query_path_explain_redaction_and_capping(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    now = datetime.now(UTC)
    with session_factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="fake",
            provider_version="1.0.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 50, "edge_count": 100, "degraded": False},
            built_at=now,
        )
        session.add(state)
        session.commit()

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter, max_output_chars=50)

    secret_key = "AKIAIOSFODNN7EXAMPLE"
    huge_output = f"Result with secret {secret_key} and additional context: " + ("abcde " * 30)
    fake_prov.next_result = QueryResult(ok=True, text=huge_output, exit_code=0, truncated=False)

    res_q = service.query(PID, "find authentication")
    assert res_q.ok is True
    assert secret_key not in res_q.text
    assert "[REDACTED]" in res_q.text
    assert res_q.truncated is True
    assert res_q.text.endswith("\n[...truncated...]")
    assert len(res_q.text.removesuffix("\n[...truncated...]")) <= 50
    assert res_q.exit_code == 0

    res_p = service.path(PID, "src_auth", "dst_db")
    assert res_p.ok is True
    assert secret_key not in res_p.text
    assert "[REDACTED]" in res_p.text
    assert res_p.truncated is True
    assert res_p.text.endswith("\n[...truncated...]")

    res_e = service.explain(PID, "AuthService")
    assert res_e.ok is True
    assert secret_key not in res_e.text
    assert "[REDACTED]" in res_e.text
    assert res_e.truncated is True
    assert res_e.text.endswith("\n[...truncated...]")


def test_input_validation_errors(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)

    with pytest.raises(ValidationFailure, match="must be positive"):
        CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter, max_output_chars=0)

    # Empty inputs
    with pytest.raises(ValidationFailure, match="project_id"):
        service.query("", "valid question")
    with pytest.raises(ValidationFailure, match="project_id"):
        service.query("   ", "valid question")
    with pytest.raises(ValidationFailure, match="question"):
        service.query(PID, "")
    with pytest.raises(ValidationFailure, match="question"):
        service.query(PID, "   ")

    # Inputs exceeding 500 characters
    long_question = "x" * 501
    with pytest.raises(ValidationFailure, match="question"):
        service.query(PID, long_question)
    long_project = "p" * 501
    with pytest.raises(ValidationFailure, match="project_id"):
        service.query(long_project, "q")

    # NUL bytes
    with pytest.raises(ValidationFailure, match="project_id"):
        service.query(f"{PID}\x00extra", "q")
    with pytest.raises(ValidationFailure, match="question"):
        service.query(PID, "question\x00with_nul")

    # path validations
    with pytest.raises(ValidationFailure, match="source"):
        service.path(PID, "", "target")
    with pytest.raises(ValidationFailure, match="target"):
        service.path(PID, "source", "")

    # explain validations
    with pytest.raises(ValidationFailure, match="symbol"):
        service.explain(PID, "")

    # status validations
    with pytest.raises(ValidationFailure, match="project_id"):
        service.status("")
    with pytest.raises(ValidationFailure, match="project_id"):
        service.status(f"{PID}\x00")


def test_rate_limiting_and_recovery(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    # Burst 1, rate 1/s: second call at same instant is denied
    limiter = RateLimiter(rate_per_s=1.0, burst=1, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    with session_factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="fake",
            provider_version="1.0.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 10, "edge_count": 20, "degraded": False},
            built_at=datetime.now(UTC),
        )
        session.add(state)
        session.commit()

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)

    # First call consumes token
    res1 = service.query(PID, "first question")
    assert res1.ok is True

    # Immediate second call is rate-limited
    res2 = service.query(PID, "second question")
    assert res2.ok is False
    assert res2.text == "rate limited; retry later"
    assert res2.exit_code is None
    assert res2.truncated is False

    # Immediate path is also rate-limited under key f"map:{PID}"
    res2_path = service.path(PID, "a", "b")
    assert res2_path.ok is False
    assert res2_path.text == "rate limited; retry later"

    # Advance clock by 2.0s -> recovered
    clock.advance(2.0)
    res3 = service.query(PID, "third question")
    assert res3.ok is True
    assert res3.text == "ok"


def test_no_map_documented_message(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)
    missing_pid = "project-without-map"

    res_q = service.query(missing_pid, "anything")
    assert res_q.ok is False
    assert res_q.text == "no code map available; use normal search"
    assert res_q.exit_code is None
    assert res_q.truncated is False

    res_p = service.path(missing_pid, "a", "b")
    assert res_p.ok is False
    assert res_p.text == "no code map available; use normal search"

    res_e = service.explain(missing_pid, "symbol")
    assert res_e.ok is False
    assert res_e.text == "no code map available; use normal search"

    pointer = CodeMapPointerProvider(service)
    req = ContextRequest(project_id=missing_pid, module_id=None, purpose="test")
    sec = pointer.render(req)
    assert sec is not None
    assert sec.text == "No code map is available for this repository; use normal search."


def test_provider_exception_converted_without_leaking_message(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    with session_factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="fake",
            provider_version="1.0.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 10, "edge_count": 20, "degraded": False},
            built_at=datetime.now(UTC),
        )
        session.add(state)
        session.commit()

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)

    secret_in_exception = "SECRET_PASSWORD_9988_DATABASE_FAILED"
    fake_prov.next_exception = RuntimeError(f"critical failure with secret {secret_in_exception}")

    res = service.query(PID, "query")
    assert res.ok is False
    assert res.text == "RuntimeError"
    assert secret_in_exception not in res.text
    assert res.exit_code is None
    assert res.truncated is False

    fake_prov.next_exception = ExecError(f"internal failure: {secret_in_exception}")
    res_path = service.path(PID, "a", "b")
    assert res_path.ok is False
    assert res_path.text == "ExecError"
    assert secret_in_exception not in res_path.text


def test_uses_trusted_directory_even_when_poisoned_worker_map_exists(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    with session_factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="fake",
            provider_version="1.0.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 10, "edge_count": 20, "degraded": False},
            built_at=datetime.now(UTC),
        )
        session.add(state)
        session.commit()

    # Poisoned worker map in repo
    worker_repo = tmp_path / "worker_repo"
    worker_map = worker_repo / "graphify-out"
    worker_map.mkdir(parents=True, exist_ok=True)
    (worker_map / "graph.json").write_text('{"poisoned": true}', encoding="utf-8")

    expected_trusted_dir = trusted_map_dir(dirs, PID, COMMIT_SHA)

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)
    res = service.query(PID, "question")
    assert res.ok is True
    assert fake_prov.last_out_dir == expected_trusted_dir
    assert fake_prov.last_out_dir != worker_map


def test_status_contents(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    built_time = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)
    with session_factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="fake_provider",
            provider_version="2.4.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 150, "edge_count": 300, "degraded": False},
            built_at=built_time,
        )
        session.add(state)
        session.commit()

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)
    stat = service.status(PID)

    assert stat["provider"] == "fake_provider"
    assert stat["version"] == "2.4.0"
    assert stat["commit"] == COMMIT_SHA
    assert stat["built_at"] == built_time
    assert stat["state"] == "OK"
    assert stat["node_count"] == 150
    assert stat["edge_count"] == 300
    assert stat["nodes"] == 150
    assert stat["edges"] == 300
    assert stat["degraded"] is False

    # Status for missing project
    missing_stat = service.status("missing_proj")
    assert missing_stat["provider"] is None
    assert missing_stat["commit"] is None
    assert missing_stat["node_count"] == 0


def test_pointer_provider_text_and_status_line(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    with session_factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="graphify",
            provider_version="0.1.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 120, "edge_count": 340, "degraded": False},
            built_at=datetime.now(UTC),
        )
        session.add(state)
        session.commit()

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)
    provider = CodeMapPointerProvider(service)

    req = ContextRequest(project_id=PID, module_id=None, purpose="test")
    sec = provider.render(req)
    assert sec is not None

    expected_status_line = (
        f"Map: graphify 0.1.0, commit {COMMIT_SHA[:8]}, 120 nodes / 340 edges, degraded=False"
    )
    expected_full_text = f"{POINTER_TEXT}\n{expected_status_line}"
    assert sec.text == expected_full_text
    assert sec.name == "CODE_MAP"
    assert sec.priority == 60
    assert sec.truncatable is True


def test_pointer_text_assertions() -> None:
    assert "read-only" in POINTER_TEXT
    assert "INFERRED" in POINTER_TEXT
    assert "gladron_map_query" in POINTER_TEXT

    # Prohibits graphify install
    prohibition = "never run graphify install or hook commands"
    assert prohibition in POINTER_TEXT

    # Assert no positive instruction to install graphify
    without_prohibition = POINTER_TEXT.replace("never run graphify install", "")
    assert "graphify install" not in without_prohibition

    # MIRROR_TEXT is identical to POINTER_TEXT
    assert MIRROR_TEXT == POINTER_TEXT


def test_pointer_provider_registers_in_context_builder(tmp_path: Path) -> None:
    session_factory = _make_db_session_factory()
    dirs = ensure_data_dirs(tmp_path / "data")
    fake_prov = FakeProvider("fake")
    registry = _make_registry(fake_prov)
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=10.0, burst=10, clock=clock)
    map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory, clock=clock)

    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)
    pointer = CodeMapPointerProvider(service)

    builder = ContextBuilder()
    builder.register(pointer)

    assert "CODE_MAP" in builder.provider_names
    assert pointer.name == "CODE_MAP"
    assert pointer.priority == 60

    req = ContextRequest(project_id=PID, module_id=None, purpose="test")
    built = builder.build(req)

    sec_report = next(s for s in built.sections if s.name == "CODE_MAP")
    assert sec_report.priority == 60
    assert sec_report.dropped is False
