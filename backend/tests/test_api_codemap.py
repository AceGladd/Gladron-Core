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
    assert client.get(f"/api/projects/{PID}/codemap/graph.html").status_code == 401
    assert client.post(f"/api/projects/{PID}/codemap/refresh").status_code == 401


def test_status_query_path_explain(env: ApiEnv) -> None:
    client = env.client
    headers = env.headers

    # 1. Status before map exists
    res_status0 = client.get(f"/api/projects/{PID}/codemap/status", headers=headers)
    assert res_status0.status_code == 200
    stat0 = res_status0.json()
    assert stat0["provider"] is None
    assert stat0["node_count"] == 0

    # Insert CodeMapState row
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


def test_graph_html_sandboxed_and_csp(env: ApiEnv) -> None:
    client = env.client
    headers = env.headers

    # 404 when absent
    res_404 = client.get(f"/api/projects/{PID}/codemap/graph.html", headers=headers)
    assert res_404.status_code == 404

    dirs = getattr(env.map_mgr, "dirs", getattr(env.map_mgr, "_dirs", None))
    assert dirs is not None
    trusted_dir = trusted_map_dir(dirs, PID, COMMIT_SHA)
    trusted_dir.mkdir(parents=True, exist_ok=True)
    html_content = "<!DOCTYPE html><html><body><h1>Graphify Map</h1></body></html>"
    (trusted_dir / "graph.html").write_text(html_content, encoding="utf-8")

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

    res = client.get(f"/api/projects/{PID}/codemap/graph.html", headers=headers)
    assert res.status_code == 200
    assert res.text == html_content

    csp = res.headers.get("Content-Security-Policy", "")
    assert "sandbox;" in csp
    assert "default-src 'none';" in csp
    assert "style-src 'unsafe-inline';" in csp
    assert "script-src 'unsafe-inline';" in csp
    assert "img-src data:" in csp
    assert res.headers.get("X-Content-Type-Options") == "nosniff"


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
    assert secret not in res.text
    assert "[REDACTED]" in res.text
    # Capped at 200 KB
    assert len(res.text) <= 200 * 1024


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
