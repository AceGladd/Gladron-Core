"""Unit and integration tests for CodeMap API endpoints, auth, and sandboxed serving."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.codemap import build_codemap_router
from app.codemap.freshness import MapManager, trusted_map_dir
from app.codemap.provider import CodeGraph, GraphSummary, QueryResult
from app.codemap.registry import ProviderRegistry
from app.codemap.service import CodeMapService
from app.core.auth import RateLimiter, TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.types import ProbeResult
from app.db import models_core
from app.db.migrate import run_migrations
from app.db.models_ext import CodeMapState
from app.db.session import make_engine, make_session_factory
from app.main import create_app

PID: Final[str] = "11111111111111111111111111111111"
UNKNOWN_PID: Final[str] = "99999999999999999999999999999999"
COMMIT_SHA: Final[str] = "abcdef0123456789abcdef0123456789abcdef01"


@dataclass(frozen=True, slots=True)
class ApiEnv:
    """Encapsulated test environment for codemap API endpoints."""

    client: TestClient
    headers: dict[str, str]
    data_root: Path
    factory: sessionmaker[Session]
    auth: TokenAuth
    service: CodeMapService
    map_mgr: MapManager


class FakeProvider:
    """Configurable fake implementing CodeGraphProvider for API tests."""

    def __init__(self, name: str) -> None:
        self.name = name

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
        return QueryResult(ok=True, text=f"answer to: {question}", exit_code=0, truncated=False)

    def path(self, out_dir: Path, source: str, target: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text=f"path {source} -> {target}", exit_code=0, truncated=False)

    def explain(self, out_dir: Path, symbol: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text=f"explanation for {symbol}", exit_code=0, truncated=False)


@pytest.fixture
def env(tmp_path: Path) -> ApiEnv:
    data_dirs = ensure_data_dirs(tmp_path / "data")
    run_migrations(data_dirs.db_path)
    engine = make_engine(data_dirs.db_path)
    factory = make_session_factory(engine)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)

    with factory() as session:
        proj = models_core.Project(
            id=PID,
            name="Test Project API",
            target_repo_path=str(repo_dir),
        )
        session.add(proj)
        session.commit()

    auth = TokenAuth()
    raw_token = auth.token
    headers = {"Authorization": f"Bearer {raw_token}"}

    fake_prov = FakeProvider("fake")
    registry = ProviderRegistry(
        {"fake": fake_prov, "builtin": fake_prov},
        preferred="fake",
        fallback="builtin",
    )
    map_mgr = MapManager(registry=registry, dirs=data_dirs, session_factory=factory)
    limiter = RateLimiter(rate_per_s=50.0, burst=100)
    service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter)

    router = build_codemap_router(
        token_auth=auth,
        service=service,
        map_manager=map_mgr,
        session_factory=factory,
    )

    settings = Settings()
    app = create_app(settings=settings, token_auth=auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    return ApiEnv(
        client=client,
        headers=headers,
        data_root=data_dirs.root,
        factory=factory,
        auth=auth,
        service=service,
        map_mgr=map_mgr,
    )


def test_routes_require_authentication(env: ApiEnv) -> None:
    client = env.client

    # Without token, every route returns 401
    assert client.get(f"/api/projects/{PID}/codemap/status").status_code == 401
    assert client.post(f"/api/projects/{PID}/codemap/query", json={"question": "q"}).status_code == 401
    path_payload = {"source": "a", "target": "b"}
    assert client.post(f"/api/projects/{PID}/codemap/path", json=path_payload).status_code == 401
    assert client.post(f"/api/projects/{PID}/codemap/explain", json={"symbol": "s"}).status_code == 401
    assert client.get(f"/api/projects/{PID}/codemap/report").status_code == 401
    assert client.post(f"/api/projects/{PID}/codemap/refresh").status_code == 401


def test_status_query_path_explain(env: ApiEnv) -> None:
    client = env.client
    headers = env.headers

    # 1. Status before map exists triggers on-demand build and returns 200
    res_status0 = client.get(f"/api/projects/{PID}/codemap/status", headers=headers)
    assert res_status0.status_code == 200
    stat0 = res_status0.json()
    assert stat0["provider"] == "fake"
    assert stat0["node_count"] == 10

    # Insert newer CodeMapState row with graph.json on disk
    dirs = getattr(env.map_mgr, "dirs", getattr(env.map_mgr, "_dirs", None))
    assert dirs is not None
    trusted_dir = trusted_map_dir(dirs, PID, COMMIT_SHA)
    trusted_dir.mkdir(parents=True, exist_ok=True)
    (trusted_dir / "graph.json").write_text('{"nodes": [], "edges": []}\n', encoding="utf-8")

    with env.factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="fake",
            provider_version="1.0.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 42, "edge_count": 84, "degraded": False},
            built_at=datetime.now(UTC),
        )
        session.add(state)
        session.commit()

    # 2. Status with map
    res_status = client.get(f"/api/projects/{PID}/codemap/status", headers=headers)
    assert res_status.status_code == 200
    stat = res_status.json()
    assert stat["provider"] == "fake"
    assert stat["node_count"] == 42
    assert stat["edge_count"] == 84
    assert stat["commit"] == COMMIT_SHA

    # 3. Query
    res_q = client.post(
        f"/api/projects/{PID}/codemap/query",
        headers=headers,
        json={"question": "where is auth handled?"},
    )
    assert res_q.status_code == 200
    q_data = res_q.json()
    assert q_data["ok"] is True
    assert "where is auth handled?" in q_data["text"]

    # 4. Path
    res_p = client.post(
        f"/api/projects/{PID}/codemap/path",
        headers=headers,
        json={"source": "ServiceA", "target": "ServiceB"},
    )
    assert res_p.status_code == 200
    p_data = res_p.json()
    assert p_data["ok"] is True
    assert "ServiceA -> ServiceB" in p_data["text"]

    # 5. Explain
    res_e = client.post(
        f"/api/projects/{PID}/codemap/explain",
        headers=headers,
        json={"symbol": "TokenAuth"},
    )
    assert res_e.status_code == 200
    e_data = res_e.json()
    assert e_data["ok"] is True
    assert "explanation for TokenAuth" in e_data["text"]


def test_input_validation_errors(env: ApiEnv) -> None:
    client = env.client
    headers = env.headers

    # Invalid project ID format (not 32-hex) -> 400 ValidationFailure (as in M2.11)
    resp_bad = client.get("/api/projects/invalid-id/codemap/status", headers=headers)
    assert resp_bad.status_code == 400
    assert resp_bad.json()["error"]["code"] == "VALIDATION_FAILURE"
    assert client.get("/api/projects/123/codemap/status", headers=headers).status_code == 400

    # Extra fields in request body -> 422 (extra="forbid")
    res_extra_q = client.post(
        f"/api/projects/{PID}/codemap/query",
        headers=headers,
        json={"question": "valid", "extra_field": "disallowed"},
    )
    assert res_extra_q.status_code == 422

    # Missing fields in request body -> 422
    assert client.post(f"/api/projects/{PID}/codemap/query", headers=headers, json={}).status_code == 422
    missing_path = {"source": "a"}
    res_missing_path = client.post(
        f"/api/projects/{PID}/codemap/path",
        headers=headers,
        json=missing_path,
    )
    assert res_missing_path.status_code == 422
    assert client.post(f"/api/projects/{PID}/codemap/explain", headers=headers, json={}).status_code == 422


def test_graph_html_permanently_removed(env: ApiEnv) -> None:
    res = env.client.get(f"/api/projects/{PID}/codemap/graph.html", headers=env.headers)
    assert res.status_code == 404


def test_report_redacted_capped_and_404(env: ApiEnv) -> None:
    client = env.client
    headers = env.headers

    # 404 when missing
    res_404 = client.get(f"/api/projects/{PID}/codemap/report", headers=headers)
    assert res_404.status_code == 404

    dirs = getattr(env.map_mgr, "dirs", getattr(env.map_mgr, "_dirs", None))
    assert dirs is not None
    trusted_dir = trusted_map_dir(dirs, PID, COMMIT_SHA)
    trusted_dir.mkdir(parents=True, exist_ok=True)

    secret = "AKIAIOSFODNN7EXAMPLE"
    huge_report = f"# Code Map Report\nFound key {secret}\n" + ("line of data\n" * 25000)
    (trusted_dir / "GRAPH_REPORT.md").write_text(huge_report, encoding="utf-8")

    with env.factory() as session:
        state = CodeMapState(
            project_id=PID,
            commit_sha=COMMIT_SHA,
            provider="fake",
            provider_version="1.0.0",
            schema_version="1.0",
            status="OK",
            stats_json={"node_count": 10, "edge_count": 20},
            built_at=datetime.now(UTC),
        )
        session.add(state)
        session.commit()

    res = client.get(f"/api/projects/{PID}/codemap/report", headers=headers)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain")
    assert secret not in res.text
    assert "[REDACTED]" in res.text
    # Capped at 200 KB
    assert len(res.text) <= 200 * 1024

    status_with_report = client.get(f"/api/projects/{PID}/codemap/status", headers=headers)
    assert status_with_report.status_code == 200
    assert status_with_report.json()["has_report"] is True


def test_refresh_202_and_no_exception_leak(env: ApiEnv) -> None:
    headers = env.headers

    # Resolver that raises an exception in the background
    def failing_resolve(pid: str) -> tuple[Path, Path, str]:
        raise RuntimeError("git failure inside resolve_repo_state")

    router = build_codemap_router(
        token_auth=env.auth,
        service=env.service,
        map_manager=env.map_mgr,
        session_factory=env.factory,
        resolve_repo_state=failing_resolve,
    )
    app = create_app(settings=Settings(), token_auth=env.auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # POST /refresh returns 202 and does NOT raise to client even though background fails
    res = client.post(f"/api/projects/{PID}/codemap/refresh", headers=headers)
    assert res.status_code == 202
    assert res.json() == {"status": "started"}


def test_unknown_project_404(env: ApiEnv) -> None:
    client = env.client
    headers = env.headers

    # Valid 32-hex string not present in DB returns 404 for all endpoints
    assert client.get(f"/api/projects/{UNKNOWN_PID}/codemap/status", headers=headers).status_code == 404
    assert client.post(
        f"/api/projects/{UNKNOWN_PID}/codemap/query",
        headers=headers,
        json={"question": "q"},
    ).status_code == 404
    assert client.post(
        f"/api/projects/{UNKNOWN_PID}/codemap/path",
        headers=headers,
        json={"source": "a", "target": "b"},
    ).status_code == 404
    assert client.post(
        f"/api/projects/{UNKNOWN_PID}/codemap/explain",
        headers=headers,
        json={"symbol": "s"},
    ).status_code == 404
    assert client.get(f"/api/projects/{UNKNOWN_PID}/codemap/report", headers=headers).status_code == 404
    assert client.get(f"/api/projects/{UNKNOWN_PID}/codemap/graph.html", headers=headers).status_code == 404
    assert client.post(f"/api/projects/{UNKNOWN_PID}/codemap/refresh", headers=headers).status_code == 404


class _BrokenPrimaryProvider(FakeProvider):
    """Primary provider that either raises or omits graph.json."""

    def __init__(self, name: str, *, mode: str = "raise") -> None:
        super().__init__(name)
        self.mode = mode

    def build(self, repo: Path, out_dir: Path, *, commit: str | None) -> GraphSummary:
        if self.mode == "raise":
            raise RuntimeError("graphify cli crashed")
        if self.mode == "nested":
            nested = out_dir / "graphify-out"
            nested.mkdir(parents=True, exist_ok=True)
            (nested / "graph.json").write_text(
                '{"nodes": [{"id": "n1", "name": "Nested"}], "edges": []}\n',
                encoding="utf-8",
            )
            (nested / "GRAPH_REPORT.md").write_text("# Nested Report\n", encoding="utf-8")
            return GraphSummary(
                provider=self.name,
                provider_version="0.4.0",
                schema_version="1.0",
                commit=commit,
                node_count=1,
                edge_count=0,
                languages=["python"],
                degraded=False,
            )
        # mode == "missing_file": succeeds without writing graph.json
        return super().build(repo, out_dir, commit=commit)


@pytest.mark.asyncio
async def test_map_manager_primary_failure_auto_falls_back_to_builtin(tmp_path: Path) -> None:
    """When primary provider fails or omits graph.json, MapManager falls back to builtin and records OK."""
    from sqlalchemy import select

    from app.codemap.builtin_python import BuiltinAstProvider

    data_dirs = ensure_data_dirs(tmp_path / "data")
    run_migrations(data_dirs.db_path)
    engine = make_engine(data_dirs.db_path)
    factory = make_session_factory(engine)

    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "service.py").write_text(
        "def compute(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )

    with factory() as session:
        session.add(models_core.Project(id=PID, name="Fallback Project", target_repo_path=str(repo)))
        session.commit()

    # Case 1: Primary raises -> auto-falls back to builtin
    builtin = BuiltinAstProvider()
    reg_raise = ProviderRegistry(
        {"graphify": _BrokenPrimaryProvider("graphify", mode="raise"), "builtin": builtin},
        preferred="graphify",
        fallback="builtin",
    )
    mgr_raise = MapManager(registry=reg_raise, dirs=data_dirs, session_factory=factory)
    res1 = await mgr_raise.build_trusted(PID, repo, COMMIT_SHA)
    assert res1.ok is True
    assert res1.provider == "builtin"
    assert res1.degraded is False
    assert res1.out_dir is not None
    assert (res1.out_dir / "graph.json").is_file()
    assert (res1.out_dir / "GRAPH_REPORT.md").is_file()
    assert "compute" in (res1.out_dir / "GRAPH_REPORT.md").read_text(encoding="utf-8")

    with factory() as session:
        rows = list(session.scalars(select(CodeMapState).where(CodeMapState.project_id == PID)))
        assert any(r.status == "OK" and r.provider == "builtin" for r in rows)
        assert not any(r.status == "FAILED" for r in rows)

    # Case 2: Primary succeeds but omits graph.json -> auto-falls back to builtin
    sha2 = "1" * 40
    reg_missing = ProviderRegistry(
        {"graphify": _BrokenPrimaryProvider("graphify", mode="missing_file"), "builtin": builtin},
        preferred="graphify",
        fallback="builtin",
    )
    mgr_missing = MapManager(registry=reg_missing, dirs=data_dirs, session_factory=factory)
    res2 = await mgr_missing.build_trusted(PID, repo, sha2)
    assert res2.ok is True
    assert res2.provider == "builtin"
    assert res2.out_dir is not None
    assert (res2.out_dir / "graph.json").is_file()

    # Case 3: Primary writes into out_dir/graphify-out/ -> relocated directly into out_dir
    sha3 = "2" * 40
    reg_nested = ProviderRegistry(
        {"graphify": _BrokenPrimaryProvider("graphify", mode="nested"), "builtin": builtin},
        preferred="graphify",
        fallback="builtin",
    )
    mgr_nested = MapManager(registry=reg_nested, dirs=data_dirs, session_factory=factory)
    res3 = await mgr_nested.build_trusted(PID, repo, sha3)
    assert res3.ok is True
    assert res3.provider == "graphify"
    assert res3.out_dir is not None
    assert (res3.out_dir / "graph.json").is_file()
    assert (res3.out_dir / "GRAPH_REPORT.md").is_file()


def test_on_demand_graph_html_and_report_non_git_repo_when_empty_or_failed(tmp_path: Path) -> None:
    """On a non-git repo with empty or FAILED CodeMapState, GET /graph.html & /report self-heal on demand."""
    from app.codemap.builtin_python import BuiltinAstProvider

    data_dirs = ensure_data_dirs(tmp_path / "data")
    run_migrations(data_dirs.db_path)
    engine = make_engine(data_dirs.db_path)
    factory = make_session_factory(engine)

    # Non-git directory with Python source
    repo_dir = tmp_path / "non_git_repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "core.py").write_text(
        "class Worker:\n    def run(self) -> int:\n        return 42\n",
        encoding="utf-8",
    )

    with factory() as session:
        session.add(
            models_core.Project(
                id=PID,
                name="Non-Git Project",
                target_repo_path=str(repo_dir),
            )
        )
        # Seed a FAILED state to simulate a prior primary failure
        session.add(
            CodeMapState(
                project_id=PID,
                commit_sha="0" * 40,
                provider="graphify",
                provider_version=None,
                schema_version=None,
                status="FAILED",
                stats_json={"error": "graphify unavailable"},
                built_at=datetime.now(UTC),
            )
        )
        session.commit()

    auth = TokenAuth()
    headers = {"Authorization": f"Bearer {auth.token}"}
    builtin = BuiltinAstProvider()
    registry = ProviderRegistry(
        {"graphify": _BrokenPrimaryProvider("graphify", mode="raise"), "builtin": builtin},
        preferred="graphify",
        fallback="builtin",
    )
    map_mgr = MapManager(registry=registry, dirs=data_dirs, session_factory=factory)
    service = CodeMapService(
        map_manager=map_mgr,
        registry=registry,
        limiter=RateLimiter(rate_per_s=50.0, burst=100),
    )
    router = build_codemap_router(
        token_auth=auth,
        service=service,
        map_manager=map_mgr,
        session_factory=factory,
    )
    app = create_app(settings=Settings(), token_auth=auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # 1. GET /graph.html is permanently removed (404)
    res_html = client.get(f"/api/projects/{PID}/codemap/graph.html", headers=headers)
    assert res_html.status_code == 404

    # 2. GET /report builds on demand using snapshot SHA ("0" * 40) and returns 200
    res_rep = client.get(f"/api/projects/{PID}/codemap/report", headers=headers)
    assert res_rep.status_code == 200
    assert "Code Map Report" in res_rep.text
    assert "Worker" in res_rep.text

    # 3. Delete GRAPH_REPORT.md on disk -> GET /report synthesizes it from graph.json and caches it
    trusted_dir = trusted_map_dir(data_dirs, PID, "0" * 40)
    report_path = trusted_dir / "GRAPH_REPORT.md"
    report_path.unlink()
    assert not report_path.exists()

    res_rep2 = client.get(f"/api/projects/{PID}/codemap/report", headers=headers)
    assert res_rep2.status_code == 200
    assert "Worker" in res_rep2.text
    assert report_path.is_file()

    # 4. Status reflects healed builtin map with snapshot SHA and has_report=True
    res_st = client.get(f"/api/projects/{PID}/codemap/status", headers=headers)
    assert res_st.status_code == 200
    st = res_st.json()
    assert st["provider"] == "builtin"
    assert st["commit"] == "0" * 40
    assert st["has_report"] is True
    assert st["node_count"] >= 2

    # 5. POST /refresh awaits completion and keeps map ready
    res_ref = client.post(f"/api/projects/{PID}/codemap/refresh", headers=headers)
    assert res_ref.status_code == 202
    assert map_mgr.latest_ok(PID) is not None


@pytest.mark.asyncio
async def test_deep_analyzer_self_heal_persists_state_and_fast_start_builds_map(tmp_path: Path) -> None:
    """DeepAnalyzer._run_codemap_with_self_heal persists OK state and fast_start_analyze builds map."""
    from app.codemap.builtin_python import BuiltinAstProvider
    from app.core.deep_analyzer import DeepAnalyzer
    from app.memory.brain_store import BrainStore

    data_dirs = ensure_data_dirs(tmp_path / "data")
    run_migrations(data_dirs.db_path)
    engine = make_engine(data_dirs.db_path)
    factory = make_session_factory(engine)

    repo = tmp_path / "fast_repo"
    repo.mkdir()
    (repo / "main.py").write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")

    with factory() as session:
        session.add(models_core.Project(id=PID, name="FastStart Project", target_repo_path=str(repo)))
        session.commit()

    builtin = BuiltinAstProvider()
    registry = ProviderRegistry(
        {"graphify": _BrokenPrimaryProvider("graphify", mode="raise"), "builtin": builtin},
        preferred="graphify",
        fallback="builtin",
    )
    map_mgr = MapManager(registry=registry, dirs=data_dirs, session_factory=factory)
    brain = BrainStore(tmp_path / "brain")
    analyzer = DeepAnalyzer(
        map_manager=map_mgr,
        brain_for=lambda _pid: brain,
        codemap_registry=registry,
    )

    report = await analyzer.fast_start_analyze(
        project_id=PID,
        repo=repo,
        commit_sha="0" * 40,
    )
    assert report.ready_for_coding is True
    latest = map_mgr.latest_ok(PID)
    assert latest is not None
    assert latest.status == "OK"
    assert latest.provider == "builtin"
    trusted_dir = trusted_map_dir(data_dirs, PID, "0" * 40)
    assert (trusted_dir / "graph.json").is_file()
    assert (trusted_dir / "GRAPH_REPORT.md").is_file()
