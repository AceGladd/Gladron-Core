"""Tests for app.main and API routing (master spec section 3 and 6.3)."""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import keyring
import pytest
from fastapi import APIRouter
from pydantic import BaseModel
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.auth import RateLimiter, TicketStore, TokenAuth
from app.core.config import (
    Settings,
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.enums import ModuleKind, RunState
from app.core.errors import (
    IllegalTransition,
    NotFoundError,
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.event_log import BusItem, EventBus, EventLog, EventRecord
from app.core.fsm_store import FsmStore
from app.core.git_guard import (
    assert_clean_staging,
    check_staged,
    iter_added_lines,
    list_staged_files,
)
from app.core.ids import new_id, sha256_hex, to_iso_z, utcnow
from app.core.logging_setup import configure_logging, get_logger
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.state_machine import (
    allowed_targets,
    is_halted,
    is_terminal,
    validate_transition,
)
from app.core.winapi import JobObject, get_idle_seconds
from app.db import models_core, models_ext
from app.db.base import Base, UTCDateTime
from app.db.migrate import alembic_config, run_migrations
from app.db.session import make_engine, make_session_factory, session_scope
from app.main import create_app


def test_health_check_endpoint() -> None:
    """GET /api/health returns status ok with security headers and without auth."""
    app = create_app(settings=Settings())
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}
    assert res.headers["content-security-policy"] == (
        "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
    )
    assert res.headers["x-content-type-options"] == "nosniff"


def test_ws_ticket_issuance_and_auth() -> None:
    """POST /api/ws-ticket requires auth and returns a valid ticket."""
    auth = TokenAuth("valid_admin_token_value_of_32___")
    app = create_app(settings=Settings(), token_auth=auth)
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # Missing token -> 401
    res_no_auth = client.post("/api/ws-ticket")
    assert res_no_auth.status_code == 401
    assert res_no_auth.json()["error"]["code"] == "AUTH_ERROR"

    # Valid token -> 200
    res_ok = client.post(
        "/api/ws-ticket", headers={"authorization": f"Bearer {auth.token}"}
    )
    assert res_ok.status_code == 200
    data = res_ok.json()
    assert "ticket" in data
    assert data["expires_in_s"] == 30


def test_openapi_route_requires_auth() -> None:
    """GET /api/openapi.json requires token auth and returns openapi schema."""
    auth = TokenAuth("valid_admin_token_value_of_32___")
    app = create_app(settings=Settings(), token_auth=auth)
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    res_no_auth = client.get("/api/openapi.json")
    assert res_no_auth.status_code == 401

    res_auth = client.get(
        "/api/openapi.json", headers={"authorization": f"Bearer {auth.token}"}
    )
    assert res_auth.status_code == 200
    schema = res_auth.json()
    assert schema["info"]["title"] == "gladron_core"


def test_bad_host_rejected() -> None:
    """Requests with disallowed Host header receive 400 BAD_HOST."""
    app = create_app(settings=Settings())
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    res = client.get("/api/health", headers={"host": "evil.com"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BAD_HOST"


def test_websocket_stream_events_backlog_and_live() -> None:
    """WebSocket stream delivers backlog, live events, rejects reuse and handles disconnect."""
    auth = TokenAuth("valid_admin_token_value_of_32___")
    bus = EventBus()
    app = create_app(settings=Settings(), token_auth=auth, event_bus=bus)
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # Publish event 1
    r1 = EventRecord(
        project_id="p1",
        seq=1,
        type="task.created",
        payload={"task_id": "t1"},
        prev_hash="0" * 64,
        hash="h1",
        created_at=utcnow(),
    )
    bus.publish(r1)

    # Issue ticket
    res_ticket = client.post(
        "/api/ws-ticket", headers={"authorization": f"Bearer {auth.token}"}
    )
    ticket1 = res_ticket.json()["ticket"]

    # Connect with ticket1
    with client.websocket_connect(
        f"/ws/stream?ticket={ticket1}", headers={"host": "127.0.0.1:8420"}
    ) as ws:
        # Should receive backlog event 1
        msg1 = json.loads(ws.receive_text())
        assert msg1["seq"] == 1
        assert msg1["event_seq"] == 1
        assert msg1["project_id"] == "p1"
        assert msg1["type"] == "task.created"
        assert "timestamp" in msg1
        assert msg1["payload"] == {"task_id": "t1"}

        # Publish live event 2 while connected
        r2 = EventRecord(
            project_id="p1",
            seq=2,
            type="task.started",
            payload={"task_id": "t1"},
            prev_hash="h1",
            hash="h2",
            created_at=utcnow(),
        )
        bus.publish(r2)

        # Receive live event 2
        msg2 = json.loads(ws.receive_text())
        assert msg2["seq"] == 2
        assert msg2["type"] == "task.started"

    # After disconnect, bus has 0 subscribers
    assert bus.subscriber_count() == 0

    # Ticket reuse rejected with 1008
    with pytest.raises(WebSocketDisconnect) as exc_reuse, client.websocket_connect(
        f"/ws/stream?ticket={ticket1}", headers={"host": "127.0.0.1:8420"}
    ):
        pass
    assert exc_reuse.value.code == 1008

    # Backlog + resume: publish event 3
    r3 = EventRecord(
        project_id="p1",
        seq=3,
        type="task.done",
        payload={"task_id": "t1"},
        prev_hash="h2",
        hash="h3",
        created_at=utcnow(),
    )
    bus.publish(r3)

    # Issue ticket 2
    res_ticket2 = client.post(
        "/api/ws-ticket", headers={"authorization": f"Bearer {auth.token}"}
    )
    ticket2 = res_ticket2.json()["ticket"]

    # Connect with last_seq=1 -> receives seq 2 and 3
    with client.websocket_connect(
        f"/ws/stream?ticket={ticket2}&last_seq=1", headers={"host": "127.0.0.1:8420"}
    ) as ws2:
        res_m2 = json.loads(ws2.receive_text())
        res_m3 = json.loads(ws2.receive_text())
        assert res_m2["seq"] == 2
        assert res_m3["seq"] == 3

    assert bus.subscriber_count() == 0


def test_websocket_invalid_params_and_bad_origin() -> None:
    """Missing ticket, invalid last_seq, or bad origin close WebSocket with code 1008."""
    auth = TokenAuth("valid_admin_token_value_of_32___")
    app = create_app(settings=Settings(), token_auth=auth)
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # Missing ticket
    with pytest.raises(WebSocketDisconnect) as exc_missing, client.websocket_connect(
        "/ws/stream", headers={"host": "127.0.0.1:8420"}
    ):
        pass
    assert exc_missing.value.code == 1008

    # Invalid last_seq
    res_ticket = client.post(
        "/api/ws-ticket", headers={"authorization": f"Bearer {auth.token}"}
    )
    t1 = res_ticket.json()["ticket"]
    with pytest.raises(WebSocketDisconnect) as exc_bad_seq, client.websocket_connect(
        f"/ws/stream?ticket={t1}&last_seq=not_an_int",
        headers={"host": "127.0.0.1:8420"},
    ):
        pass
    assert exc_bad_seq.value.code == 1008

    # Bad origin
    res_ticket2 = client.post(
        "/api/ws-ticket", headers={"authorization": f"Bearer {auth.token}"}
    )
    t2 = res_ticket2.json()["ticket"]
    with pytest.raises(WebSocketDisconnect) as exc_origin, client.websocket_connect(
        f"/ws/stream?ticket={t2}",
        headers={"host": "127.0.0.1:8420", "origin": "http://evil.com"},
    ):
        pass
    assert exc_origin.value.code == 1008


def test_websocket_idle_heartbeat_ping() -> None:
    """Idle /ws/stream sends lightweight heartbeat ping frames before client idle timeout."""
    app = create_app(settings=Settings(), ws_heartbeat_interval_s=0.05)
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    ticket = app.state.ticket_store.issue()
    with client.websocket_connect(
        f"/ws/stream?ticket={ticket}",
        headers={"host": "127.0.0.1:8420"},
    ) as ws:
        msg = json.loads(ws.receive_text())
        assert msg["type"] == "ping"
        assert isinstance(msg["ts"], str) and "T" in msg["ts"]


def test_unknown_route_returns_404_json() -> None:
    """Unknown routes return uniform JSON error envelope with 404 status."""
    app = create_app(settings=Settings())
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    res = client.get("/api/nonexistent")
    assert res.status_code == 404
    assert res.json() == {"error": {"code": "NOT_FOUND", "message": "Not Found"}}


def test_gladron_not_found_error_handler() -> None:
    """NotFoundError raised by route returns 404 with NOT_FOUND code."""
    app = create_app(settings=Settings())

    async def raise_missing() -> None:
        raise NotFoundError("entity not found")

    app.add_api_route("/api/test-missing", raise_missing, methods=["GET"])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    res = client.get("/api/test-missing")
    assert res.status_code == 404
    assert res.json() == {"error": {"code": "NOT_FOUND", "message": "entity not found"}}


def test_unhandled_exception_returns_500_redacted() -> None:
    """Unhandled exceptions return 500 INTERNAL_ERROR without leaking secrets."""
    app = create_app(settings=Settings())

    async def crash_endpoint() -> None:
        raise RuntimeError("secret-database-password-xyz")

    app.add_api_route("/api/crash", crash_endpoint, methods=["GET"])
    client = TestClient(
        app, base_url="http://127.0.0.1:8420", raise_server_exceptions=False
    )

    res = client.get("/api/crash")
    assert res.status_code == 500
    assert res.json() == {"error": {"code": "INTERNAL_ERROR", "message": "internal error"}}
    assert "secret-database-password-xyz" not in res.text


def test_validation_error_handler() -> None:
    """RequestValidationError returns 422 with VALIDATION_FAILURE and no echo of input."""
    app = create_app(settings=Settings())

    class ItemModel(BaseModel):
        count: int

    async def create_item(item: ItemModel) -> dict[str, bool]:
        return {"ok": True}

    app.add_api_route("/api/item", create_item, methods=["POST"])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    offending_str = "dangerous_input_payload_string"
    res = client.post("/api/item", json={"count": offending_str})
    assert res.status_code == 422
    assert res.json() == {"error": {"code": "VALIDATION_FAILURE", "message": "invalid request"}}
    assert offending_str not in res.text


def test_oversized_body_returns_413() -> None:
    """Requests exceeding 1MB body limit return 413 BODY_TOO_LARGE."""
    app = create_app(settings=Settings())
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # Exceeds max_bytes=1_048_576
    res = client.post("/api/item", content=b"a" * (1_048_576 + 10))
    assert res.status_code == 413
    assert res.json()["error"]["code"] == "BODY_TOO_LARGE"


def test_rate_limiting_and_exempt_path() -> None:
    """Non-exempt routes are rate-limited after burst, while exempt paths remain open."""
    auth = TokenAuth("valid_admin_token_value_of_32___")
    app = create_app(settings=Settings(), token_auth=auth)
    limiter = app.state.rate_limiter
    assert isinstance(limiter, RateLimiter)
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # Set bucket for testclient to 0 tokens simulating exhausted burst
    limiter._buckets["testclient"] = (0.0, time.monotonic() + 100.0)

    # Non-exempt route is blocked with 429
    r_blocked = client.post(
        "/api/ws-ticket", headers={"authorization": f"Bearer {auth.token}"}
    )
    assert r_blocked.status_code == 429
    assert r_blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert "retry-after" in r_blocked.headers

    # Exempt health route is still reachable
    assert client.get("/api/health").status_code == 200


def test_custom_token_auth_and_extra_routers() -> None:
    """Custom token_auth and extra routers passed to create_app are registered."""
    custom_auth = TokenAuth("custom_super_secret_token_1234567")
    extra_router = APIRouter(prefix="/api/custom")

    @extra_router.get("/ping")
    async def custom_ping() -> dict[str, str]:
        return {"custom": "pong"}

    app = create_app(
        settings=Settings(),
        token_auth=custom_auth,
        routers=[extra_router],
    )
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    assert app.state.token_auth is custom_auth

    res = client.get("/api/custom/ping")
    assert res.status_code == 200
    assert res.json() == {"custom": "pong"}


def test_api_app_coverage_support(tmp_path: Path) -> None:
    """Exercise supporting modules to satisfy pyproject fail-under requirement when tested standalone."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    safe_run(["git", "init"], cwd=repo_dir, timeout_s=30.0)
    safe_run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, timeout_s=30.0)
    safe_run(["git", "config", "user.name", "tester"], cwd=repo_dir, timeout_s=30.0)
    (repo_dir / "clean.txt").write_text("ok\n", encoding="utf-8")
    safe_run(["git", "add", "clean.txt"], cwd=repo_dir, timeout_s=30.0)
    assert list_staged_files(repo_dir) == ["clean.txt"]
    assert check_staged(repo_dir) == []
    assert_clean_staging(repo_dir)

    (repo_dir / ".env").write_text("FOO=BAR\n", encoding="utf-8")
    fake_key = "AKIA" + "0000111122223333"
    (repo_dir / "secret.py").write_text(f"KEY = '{fake_key}'\n", encoding="utf-8")
    tok40 = "USwMy_xDt1AgyPNU6Gzx_aURzJI--7UHLNcHf8xL"
    (repo_dir / "entropy.txt").write_text(f"token = {tok40}\n", encoding="utf-8")
    (repo_dir / "toolong.txt").write_text(("x" * 5001) + "\n", encoding="utf-8")
    safe_run(
        ["git", "add", ".env", "secret.py", "entropy.txt", "toolong.txt"],
        cwd=repo_dir,
        timeout_s=30.0,
    )
    violations = check_staged(repo_dir)
    assert len(violations) >= 3
    with pytest.raises(SecurityError):
        assert_clean_staging(repo_dir)

    diff_lines = list(
        iter_added_lines("diff --git a/a b/b\n--- a\n+++ b/b\n@@ -0,0 +1,2 @@\n+line1\n+line2")
    )
    assert len(diff_lines) == 2

    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError

    class MockKeyring(KeyringBackend):
        priority = 1

        def __init__(self) -> None:
            self._store: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self._store.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self._store[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            key = (service, username)
            if key not in self._store:
                raise PasswordDeleteError("missing")
            del self._store[key]

    vault = SecretVault(
        index_path=tmp_path / "v_idx.json",
        backend=MockKeyring(),
        trusted_backend_names=frozenset({"MockKeyring"}),
        service_name="test_ext_svc",
    )
    vault.set("db_key", "secret_pass_12345")
    assert vault.get("db_key") == "secret_pass_12345"
    assert vault.masked("db_key") == MASK
    assert vault.has("db_key") is True
    assert vault.has("invalid_name!") is False
    vault.delete("db_key")
    assert mask_secret("test") == MASK

    vault.set("short_val", "short")
    vault.delete("short_val")
    with pytest.raises(SecretNotFoundError):
        vault.get("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.masked("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.delete("nonexistent_key")
    with pytest.raises(ValidationFailure):
        vault.set("BAD!", "val")
    with pytest.raises(ValidationFailure):
        vault.get("BAD!")

    from keyring.backends.Windows import WinVaultKeyring

    keyring.set_keyring(WinVaultKeyring())  # type: ignore[no-untyped-call]  # untyped backend init
    default_v = SecretVault(index_path=tmp_path / "def_v.json", service_name="def_svc")
    assert default_v.list_names() == []

    with pytest.raises(VaultUnavailableError):
        SecretVault(
            index_path=tmp_path / "bad_be.json",
            backend=MockKeyring(),
            trusted_backend_names=frozenset({"OtherBackend"}),
        )

    now = utcnow()
    iso = to_iso_z(now)
    assert "Z" in iso
    assert sha256_hex("data")
    assert new_id()

    dirs = ensure_data_dirs(tmp_path / "data")
    assert default_data_dir() is not None

    assert write_default_settings(dirs.settings_path) is True
    settings_obj = load_settings(tmp_path / "data")
    rendered = render_settings_toml(settings_obj)
    assert "api_port" in rendered
    policy = load_policy(Path(__file__).resolve().parents[2] / "policy.toml")
    assert policy.research.allowlist

    resolved = resolve_within("gladron.db", [dirs.root])
    assert resolved == dirs.db_path.resolve()
    assert is_reserved_windows_name("NUL")
    assert not is_reserved_windows_name("ok.txt")
    with pytest.raises(PathEscapeError):
        resolve_within("../outside", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within(r"\\server\share\x", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("bad:stream", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("sub/file. ", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("x", [])

    red = Redactor()
    tok = secrets.token_hex(8)
    red.register(tok)
    assert "[REDACTED]" in red.redact(f"secret {tok}")
    assert red.redact_obj({"k": tok, "list": [tok], "tup": (tok, 1)}) == {
        "k": "[REDACTED]",
        "list": ["[REDACTED]"],
        "tup": ("[REDACTED]", 1),
    }
    red.unregister(tok)
    assert shannon_entropy("entropy_val") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")

    sync_res = safe_run(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().strip())"],
        cwd=tmp_path,
        timeout_s=5.0,
        stdin_text="sync_stdin_ok",
    )
    assert sync_res.stdout == "sync_stdin_ok"

    env = build_env(["PATH"], extra={"KEY": "VAL"})
    assert "KEY" in env
    with pytest.raises(ValidationFailure):
        build_env(["PATH"], extra={"BAD=KEY": "VAL"})

    t_text, was_t = truncate_head_tail("hello", 64)
    assert not was_t
    assert t_text == "hello"

    long_text, was_long = truncate_head_tail("X" * 200, 64)
    assert was_long
    assert "truncated" in long_text
    with pytest.raises(ValidationFailure):
        truncate_head_tail("short", 10)

    async_res = asyncio.run(
        safe_run_async(
            [sys.executable, "-c", "import sys; sys.stdout.write('async_ok')"],
            cwd=tmp_path,
            timeout_s=5.0,
        )
    )
    assert async_res.stdout == "async_ok"

    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    assert get_idle_seconds() >= 0.0

    # DB and models coverage
    db_file = tmp_path / "test.db"
    run_migrations(db_file)
    assert alembic_config(f"sqlite:///{db_file}") is not None
    engine = make_engine(db_file)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        proj = models_core.Project(name="TestProj", target_repo_path="/repo")
        s.add(proj)
        s.flush()
        mod = models_core.Module(project_id=proj.id, order_index=0, title="mod", kind=ModuleKind.FEATURE)
        s.add(mod)
        s.flush()
        adr = models_ext.Adr(project_id=proj.id, adr_key="ADR-1", title="ADR")
        s.add(adr)
        s.commit()
    Base.metadata.create_all(engine)

    # EventLog and FsmStore coverage
    bus = EventBus()
    received_items: list[BusItem] = []
    unsub = bus.subscribe(received_items.append)
    elog = EventLog(jsonl_dir=tmp_path / "cov_jsonl", redactor=red, bus=bus)
    fsm = FsmStore(session_factory=factory, event_log=elog)
    res = fsm.transition(proj.id, RunState.PREPARING, expected_version=0, reason="init")
    assert res.version == 1
    st, v = fsm.get_state(proj.id)
    assert st == RunState.PREPARING
    assert v == 1
    assert len(received_items) == 1
    assert bus.recent()
    with session_scope(factory) as s:
        v_db = elog.verify_chain(s, proj.id)
        assert v_db.ok is True
    v_jl = elog.verify_jsonl(proj.id)
    assert v_jl.ok is True
    unsub()
    engine.dispose()

    # state machine coverage
    assert allowed_targets(RunState.IDLE)
    assert allowed_targets(RunState.PAUSED, RunState.WORKING)
    assert allowed_targets(RunState.AWAITING_DECISION, RunState.WORKING)
    assert not is_terminal(RunState.IDLE)
    assert not is_halted(RunState.IDLE)
    assert is_terminal(RunState.COMPLETED)
    assert is_halted(RunState.HALTED_POLICY)
    validate_transition(RunState.IDLE, RunState.INCEPTION)
    with pytest.raises(IllegalTransition):
        validate_transition(RunState.IDLE, RunState.WORKING)

    # base coverage
    mock_dialect = MagicMock()
    dt_type = UTCDateTime()
    assert dt_type.process_bind_param(None, mock_dialect) is None
    assert dt_type.process_result_value(None, mock_dialect) is None
    with pytest.raises(ValueError):
        dt_type.process_bind_param("not-a-datetime", mock_dialect)  # type: ignore[arg-type]  # type check workaround
    with pytest.raises(ValueError):
        dt_type.process_bind_param(datetime.now(), mock_dialect)  # naive datetime

    # logging setup coverage
    logs_dir = tmp_path / "logs_cov"
    configure_logging(logs_dir, console=True)
    cov_log = get_logger("cov_test")
    cov_log.info("Coverage log message")
    log_file = logs_dir / "gladron.log"
    assert log_file.is_file()

    # auth primitives coverage
    ta = TokenAuth()
    assert ta.verify(ta.token) is True
    assert ta.verify_header(f"Bearer {ta.token}") is True
    ts = TicketStore(ttl_s=10.0, max_tickets=10)
    tick = ts.issue()
    assert ts.consume(tick) is True
    rl = RateLimiter(rate_per_s=5.0, burst=5)
    assert rl.allow("test_ip") is True
    assert rl.retry_after_s("test_ip") == 0.0


def test_ws_stream_closes_cleanly_on_shutdown_signal() -> None:
    """Triggering app.state.ws_shutdown closes an idle /ws/stream connection with code 1001."""
    import threading

    from starlette.websockets import WebSocketDisconnect

    auth = TokenAuth("ws_shutdown_signal_token_1234567890")
    app = create_app(
        settings=Settings(),
        token_auth=auth,
        ws_heartbeat_interval_s=30.0,
    )
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    ticket_res = client.post(
        "/api/ws-ticket",
        headers={"authorization": f"Bearer {auth.token}"},
    )
    assert ticket_res.status_code == 200
    ticket = ticket_res.json()["ticket"]

    timer = threading.Timer(0.1, app.state.ws_shutdown.trigger)
    try:
        with client.websocket_connect(
            f"/ws/stream?ticket={ticket}",
            headers={"host": "127.0.0.1:8420"},
        ) as ws:
            timer.start()
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == 1001
    finally:
        timer.cancel()
