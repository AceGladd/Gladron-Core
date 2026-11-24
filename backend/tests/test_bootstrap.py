"""Comprehensive tests for M12.4 composition root, runtime lifespan, and static router."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.__main__ import assert_loopback, main
from app.api.static import UI_CSP
from app.bootstrap import (
    Runtime,
    RuntimeOverrides,
    build_runtime,
    create_production_app,
    runtime_lifespan,
)
from app.core.config import Settings, ensure_data_dirs
from app.core.enums import GateId, GateStatus, RunState
from app.core.errors import ConfigError, GladronError
from app.db.models_core import Project
from app.db.models_ext import Event
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    ProviderClient,
    Usage,
)
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.report import GateOutcome
from app.workers.generic_cli import CliManifest, GenericCliAdapter


class FakeProvider(ProviderClient):
    """Deterministic in-memory provider client for tests."""

    def __init__(self, name: str = "fake") -> None:
        self.name = name

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id="fake-model",
                provider=self.name,
                context_window=8192,
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
            )
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="fake response",
            usage=Usage(tokens_in=10, tokens_out=10),
            model=request.model,
            provider=self.name,
        )


class FakeGate(Gate):
    """Fast no-op gate for overrides."""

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
            data={},
        )


def _make_test_overrides(tmp_path: Path) -> RuntimeOverrides:
    fake_worker_path = Path(__file__).resolve().parent / "support" / "fake_worker.py"
    manifest = CliManifest(
        name="generic_cli",
        command=(sys.executable, str(fake_worker_path), "--task", "{prompt_file}"),
        prompt_via="arg",
        cwd_mode="process_cwd",
        quota_patterns=("quota", "429"),
        auth_patterns=("unauthorized", "auth"),
        version_args=("--version",),
        timeout_s=30.0,
    )
    adapter = GenericCliAdapter(manifest)

    gate_overrides = {gid: FakeGate(gid) for gid in GateId}

    return RuntimeOverrides(
        provider_clients={"test-provider": FakeProvider()},
        adapters={"generic_cli": adapter},
        gate_overrides=gate_overrides,
        token="test-secret-token-32-chars-long!",
    )


def test_build_runtime_constructs_everything_without_network(tmp_path: Path) -> None:
    """build_runtime wires all 13 systems with test overrides in local directory."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    settings = Settings(allowed_project_roots=[str(tmp_path)])

    rt = build_runtime(settings, dirs, overrides=overrides)

    assert isinstance(rt, Runtime)
    assert rt.app is not None
    assert rt.token_auth.token == "test-secret-token-32-chars-long!"
    assert rt.services is not None
    assert rt.orchestrator is not None
    assert rt.session_factory is not None
    assert rt.dirs == dirs
    assert rt.settings == settings
    assert callable(rt.doctor_runner)


def test_openapi_paths_match_docs_and_no_missing(tmp_path: Path) -> None:
    """Every router path from catalog appears in app.openapi() and matches docs/openapi.json."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    app_schema = rt.app.openapi()
    openapi_file = Path(__file__).resolve().parents[2] / "docs" / "openapi.json"
    docs_schema = json.loads(openapi_file.read_text(encoding="utf-8"))

    app_paths = set(app_schema.get("paths", {}).keys())
    docs_paths = set(docs_schema.get("paths", {}).keys())

    # Assert no path in docs/openapi.json is missing from runtime app
    missing_paths = docs_paths - app_paths
    assert not missing_paths, f"Runtime app is missing paths from docs/openapi.json: {missing_paths}"

    # Assert doctor endpoints are included
    assert "/api/doctor" in app_paths
    assert "/api/doctor/table" in app_paths

    # Assert complete equality between exported openapi.json and app.openapi()
    assert app_schema == docs_schema


def test_non_public_routes_require_authentication(tmp_path: Path) -> None:
    """Every non-public HTTP endpoint returns 401 Unauthorized when request lacks token."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    client = TestClient(rt.app, base_url="http://127.0.0.1:8420", raise_server_exceptions=False)

    exempt_paths = {"/api/health", "/", "/mini"}
    checked = 0

    openapi_paths = rt.app.openapi().get("paths", {})
    for path, path_item in openapi_paths.items():
        if path in exempt_paths:
            continue

        # Replace path parameters with dummy valid IDs
        concrete_path = re.sub(r"\{[a-zA-Z_]+\}", "0123456789abcdef0123456789abcdef", path)
        for method_name in path_item:
            if method_name.upper() not in {"GET", "POST", "PUT", "DELETE", "PATCH"}:
                continue

            res = client.request(method_name.upper(), concrete_path)
            assert res.status_code == 401, (
                f"Expected 401 for unauthenticated {method_name.upper()} {path}, got {res.status_code}"
            )
            checked += 1

    assert checked > 40, f"Expected >40 authenticated routes, checked {checked}"


@pytest.mark.asyncio
async def test_lifespan_startup_reconciliation_and_runner_start(tmp_path: Path) -> None:
    """Startup verifies chain, reconciles project in WORKING, and starts runner."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    pid = "0123456789abcdef0123456789abcdef"
    with rt.session_factory() as session:
        proj = Project(
            id=pid,
            name="test-working-proj",
            target_repo_path=str(tmp_path / "repo"),
            base_branch="main",
            run_state=RunState.WORKING,
            run_version=1,
        )
        session.add(proj)
        session.commit()
        rt.services.event_log.append(
            session,
            project_id=pid,
            type="project_created",
            payload={"name": "test"},
        )
        session.commit()

    async with runtime_lifespan(rt):
        with rt.session_factory() as session:
            p = session.get(Project, pid)
            assert p is not None
            # Project state was reconciled away from unconfirmed WORKING
            assert p.run_state != RunState.WORKING


@pytest.mark.asyncio
async def test_lifespan_broken_event_chain_pauses_project_and_alerts(tmp_path: Path) -> None:
    """Broken event chain pauses only the affected project and logs integrity_alert."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    good_pid = "0123456789abcdef0123456789abcdef"
    bad_pid = "fedcba9876543210fedcba9876543210"

    with rt.session_factory() as session:
        # Good project
        session.add(
            Project(
                id=good_pid,
                name="good-proj",
                target_repo_path=str(tmp_path / "repo1"),
                base_branch="main",
                run_state=RunState.IDLE,
                run_version=1,
            )
        )
        rt.services.event_log.append(session, project_id=good_pid, type="init", payload={})

        # Bad project
        session.add(
            Project(
                id=bad_pid,
                name="bad-proj",
                target_repo_path=str(tmp_path / "repo2"),
                base_branch="main",
                run_state=RunState.IDLE,
                run_version=1,
            )
        )
        # Add corrupt event with bad hash
        session.add(
            Event(
                project_id=bad_pid,
                seq=1,
                type="broken",
                hash="invalid_hash_checksum",
                prev_hash="0" * 64,
                payload_json={},
            )
        )
        session.commit()

    async with runtime_lifespan(rt):
        with rt.session_factory() as session:
            p_bad = session.get(Project, bad_pid)
            assert p_bad is not None
            assert p_bad.run_state == RunState.PAUSED

            alerts = (
                session.query(Event)
                .filter(Event.project_id == bad_pid, Event.type == "integrity_alert")
                .all()
            )
            assert len(alerts) >= 1

            p_good = session.get(Project, good_pid)
            assert p_good is not None
            assert p_good.run_state != RunState.PAUSED


@pytest.mark.asyncio
async def test_lifespan_shutdown_guarded_and_flushes_log(tmp_path: Path) -> None:
    """Shutdown guards against individual failures and ensures log flush."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    flush_called = False

    def _mock_flush() -> None:
        nonlocal flush_called
        flush_called = True

    object.__setattr__(rt.services.event_log, "flush", _mock_flush)

    async def _failing_stop_all() -> None:
        raise GladronError("stop_all simulated error")

    object.__setattr__(rt.orchestrator, "stop_all", _failing_stop_all)

    async with runtime_lifespan(rt):
        pass

    assert flush_called, "event_log.flush was not called after failing stop_all"


@pytest.mark.asyncio
async def test_lifespan_can_run_twice_without_task_leaks(tmp_path: Path) -> None:
    """Running startup and shutdown twice in same process does not leak background tasks."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    baseline_tasks = asyncio.all_tasks()

    async with runtime_lifespan(rt):
        pass

    async with runtime_lifespan(rt):
        pass

    after_tasks = asyncio.all_tasks()
    assert after_tasks == baseline_tasks


def test_static_router_endpoints_and_security(tmp_path: Path) -> None:
    """Static router correctly serves index, mini, assets, and rejects path traversal."""
    dist = tmp_path / "dist"
    assets_dir = dist / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    index_html = "<!DOCTYPE html><html><body>Gladron App</body></html>"
    (dist / "index.html").write_text(index_html, encoding="utf-8")
    (assets_dir / "app.css").write_text("body { margin: 0; }", encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('hi');", encoding="utf-8")
    (assets_dir / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    zed_dir = assets_dir / "zed"
    zed_dir.mkdir(parents=True, exist_ok=True)
    (zed_dir / "font.ttf").write_bytes(b"\x00\x01\x00\x00font")
    (zed_dir / "font.woff").write_bytes(b"wOFFfont")
    (zed_dir / "agent_done.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVE")
    (zed_dir / "manifest.json").write_text('{"ok": true}', encoding="utf-8")

    # Hidden file
    (assets_dir / ".secret").write_text("hidden", encoding="utf-8")
    # Subdirectory
    (assets_dir / "subdir").mkdir(exist_ok=True)
    # Unknown file
    (assets_dir / "script.bin").write_bytes(b"\x00\x01\x02")

    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = RuntimeOverrides(frontend_dist=dist)
    rt = build_runtime(Settings(), dirs, overrides=overrides)
    client = TestClient(rt.app, base_url="http://127.0.0.1:8420", raise_server_exceptions=False)

    # 1. Index and /mini
    res_index = client.get("/")
    assert res_index.status_code == 200
    assert "Gladron App" in res_index.text
    assert res_index.headers.get("Content-Security-Policy") == UI_CSP

    res_mini = client.get("/mini")
    assert res_mini.status_code == 200
    assert "Gladron App" in res_mini.text
    assert res_mini.headers.get("Content-Security-Policy") == UI_CSP

    # 2. Assets happy path
    res_css = client.get("/assets/app.css")
    assert res_css.status_code == 200
    assert "margin: 0" in res_css.text

    res_js = client.get("/assets/app.js")
    assert res_js.status_code == 200

    # Zed multimedia / font / manifest extensions use proper MIME types (not octet-stream)
    res_ttf = client.get("/assets/zed/font.ttf")
    assert res_ttf.status_code == 200
    assert res_ttf.headers["content-type"].startswith("font/ttf")

    res_woff = client.get("/assets/zed/font.woff")
    assert res_woff.status_code == 200
    assert res_woff.headers["content-type"].startswith("font/woff")

    res_wav = client.get("/assets/zed/agent_done.wav")
    assert res_wav.status_code == 200
    assert res_wav.headers["content-type"].startswith("audio/wav")

    res_json = client.get("/assets/zed/manifest.json")
    assert res_json.status_code == 200
    assert res_json.headers["content-type"].startswith("application/json")

    # 3. Traversal attempts -> 404
    assert client.get("/assets/../index.html").status_code == 404
    assert client.get("/assets/%2e%2e/index.html").status_code == 404
    assert client.get("/assets/%2e%2e%2findex.html").status_code == 404
    assert client.get("/assets//etc/passwd").status_code == 404
    assert client.get("/assets/sub\\file").status_code == 404

    # 4. Dotfiles, directories, unknown extensions -> 404
    assert client.get("/assets/.secret").status_code == 404
    assert client.get("/assets/subdir").status_code == 404
    assert client.get("/assets/script.bin").status_code == 404


def test_static_router_missing_dist_returns_503(tmp_path: Path) -> None:
    """Missing frontend dist directory returns plain-text 503."""
    dirs = ensure_data_dirs(tmp_path / "data")
    non_existent = tmp_path / "non_existent_dist"
    overrides = RuntimeOverrides(frontend_dist=non_existent)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    client = TestClient(rt.app, base_url="http://127.0.0.1:8420", raise_server_exceptions=False)
    res = client.get("/")
    assert res.status_code == 503
    assert "frontend not built: run npm run build" in res.text


def test_main_cli_production_flag_help_exits_zero() -> None:
    """main(['--production', '--help']) prints help and exits 0."""
    with pytest.raises(SystemExit) as exc:
        main(["--production", "--help"])
    assert exc.value.code == 0


def test_create_production_app_does_not_bind_socket(tmp_path: Path) -> None:
    """create_production_app configures runtime without opening listening socket."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    settings = Settings(api_port=9999)

    runtime, app = create_production_app(settings, dirs, overrides=overrides)
    assert app is not None
    assert runtime is not None

    # Verify port 9999 is not bound/listening
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        res = s.connect_ex(("127.0.0.1", 9999))
        assert res != 0, "Expected port 9999 to not be actively listening"


def test_assert_loopback_validations() -> None:
    """assert_loopback permits 127.0.0.1, ::1, localhost and rejects others."""
    assert_loopback("127.0.0.1")
    assert_loopback("::1")
    assert_loopback("localhost")

    with pytest.raises(ConfigError):
        assert_loopback("192.168.1.100")

    with pytest.raises(ConfigError):
        assert_loopback("0" + ".0.0.0")

    with pytest.raises(ConfigError):
        assert_loopback("example.com")


def test_bootstrap_wires_resolved_graphify_prefix_and_syncs_repo_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_runtime uses resolve_graphify_command_prefix and syncs repo Rules.md on read."""
    from app.codemap import graphify_provider as gp
    from app.core.ids import new_id

    captured_calls: list[tuple[Path | None, Path | None]] = []

    def _fake_resolve(
        *,
        tools_dir: Path | None = None,
        repo_root: Path | None = None,
        verify: bool = True,
    ) -> tuple[str, ...]:
        captured_calls.append((tools_dir, repo_root))
        return (sys.executable, "-m", "graphify")

    monkeypatch.setattr(gp, "resolve_graphify_command_prefix", _fake_resolve)

    dirs = ensure_data_dirs(tmp_path / "data")
    repo = tmp_path / "my_repo"
    (repo / ".gladron_brain").mkdir(parents=True)
    (repo / ".gladron_brain" / "Rules.md").write_text(
        "# Rules\n\n"
        "- [R-001] **Rule:** Keep answers concise **Reason:** user preference "
        "**Scope:** all **Source:** user **Added:** 2026-11-19\n",
        encoding="utf-8",
    )

    overrides = _make_test_overrides(tmp_path)
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    rt = build_runtime(settings, dirs, overrides=overrides)
    assert len(captured_calls) >= 1
    assert captured_calls[0][0] == dirs.tools

    pid = new_id()
    with rt.session_factory() as session:
        session.add(
            Project(
                id=pid,
                name="SyncRepo",
                target_repo_path=str(repo),
                base_branch="main",
            )
        )
        session.commit()

    headers = {"Authorization": f"Bearer {rt.token_auth.token}"}
    with TestClient(rt.app, base_url="http://127.0.0.1:8420") as client:
        rules_resp = client.get(f"/api/projects/{pid}/brain/rules", headers=headers)
        assert rules_resp.status_code == 200
        rules_data = rules_resp.json()["rules"]
        assert len(rules_data) == 1
        assert rules_data[0]["rule_id"] == "R-001"
        assert rules_data[0]["text"] == "Keep answers concise"

        file_resp = client.get(
            f"/api/projects/{pid}/brain/file",
            params={"path": "Rules.md"},
            headers=headers,
        )
        assert file_resp.status_code == 200
        assert "Keep answers concise" in file_resp.json()["content"]


@pytest.mark.asyncio
async def test_lifespan_suppresses_benign_proactor_winerror_10054_and_delegates_other_errors(
    tmp_path: Path,
) -> None:
    """runtime_lifespan ignores Proactor WinError 10054 callbacks and delegates all other errors."""
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = _make_test_overrides(tmp_path)
    rt = build_runtime(Settings(), dirs, overrides=overrides)

    delegated: list[dict[str, object]] = []
    loop = asyncio.get_running_loop()
    orig_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: delegated.append(dict(ctx)))

    try:
        async with runtime_lifespan(rt):
            benign_exc = ConnectionResetError(10054, "An existing connection was forcibly closed")
            benign_exc.winerror = 10054
            loop.call_exception_handler(
                {
                    "message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost()",
                    "exception": benign_exc,
                }
            )
            assert delegated == []

            other_exc = RuntimeError("unexpected loop failure")
            loop.call_exception_handler(
                {
                    "message": "Task exception was never retrieved",
                    "exception": other_exc,
                }
            )
            assert len(delegated) == 1
            assert delegated[0]["exception"] is other_exc
    finally:
        loop.set_exception_handler(orig_handler)
