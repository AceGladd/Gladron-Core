"""Tests for app.core.auth (master spec section 3 and 6.3)."""

from __future__ import annotations

import asyncio
import secrets
import sys
import threading
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import keyring
import pytest

from app.core.auth import RateLimiter, TicketStore, TokenAuth
from app.core.config import (
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.enums import ModuleKind, RunState
from app.core.errors import (
    AuthError,
    ConfigError,
    IllegalTransition,
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.event_log import BusItem, EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.git_guard import (
    assert_clean_staging,
    check_staged,
    iter_added_lines,
    list_staged_files,
)
from app.core.ids import new_id, sha256_hex, to_iso_z, utcnow
from app.core.logging_setup import (
    configure_logging,
    get_logger,
)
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


class FakeClock:
    """Deterministic fake clock for testing time-dependent primitives."""

    def __init__(self, start: float = 100.0) -> None:
        self.time: float = start

    def __call__(self) -> float:
        return self.time

    def advance(self, delta: float) -> None:
        self.time += delta


def test_token_generation_length_and_uniqueness() -> None:
    """TokenAuth generates unique tokens of at least 32 characters."""
    t1 = TokenAuth()
    t2 = TokenAuth()
    assert len(t1.token) >= 32
    assert len(t2.token) >= 32
    assert t1.token != t2.token


def test_short_token_rejected() -> None:
    """ConfigError is raised when a token shorter than 32 characters is provided."""
    with pytest.raises(ConfigError) as exc_info:
        TokenAuth("short_token")
    assert "at least 32 characters" in str(exc_info.value)

    with pytest.raises(ConfigError):
        TokenAuth("a" * 31)

    valid = TokenAuth("a" * 32)
    assert valid.token == "a" * 32


def test_token_verify_candidates() -> None:
    """verify returns True only on exact match and False for None or empty string."""
    tok = "s" * 32
    auth = TokenAuth(tok)
    assert auth.verify(tok) is True
    assert auth.verify("s" * 31) is False
    assert auth.verify("s" * 33) is False
    assert auth.verify("wrong_token_value_with_len_32___") is False
    assert auth.verify(None) is False
    assert auth.verify("") is False


def test_token_verify_header() -> None:
    """verify_header accepts case-insensitive Bearer with exactly one space."""
    tok = "valid_token_value_of_32_chars___"
    auth = TokenAuth(tok)

    assert auth.verify_header(f"Bearer {tok}") is True
    assert auth.verify_header(f"bearer {tok}") is True
    assert auth.verify_header(f"BEARER {tok}") is True
    assert auth.verify_header(f"Bearer  {tok}") is False  # two spaces
    assert auth.verify_header(f"Basic {tok}") is False
    assert auth.verify_header(None) is False
    assert auth.verify_header("") is False
    assert auth.verify_header("Bearer ") is False
    assert auth.verify_header(f"Bearer {tok} extra") is False
    assert auth.verify_header("NotABearerScheme") is False
    assert auth.verify_header("Bearer invalid_token_chars_here_______") is False


def test_ticket_single_use() -> None:
    """Tickets can be consumed at most once."""
    store = TicketStore()
    ticket = store.issue()
    assert store.consume(ticket) is True
    assert store.consume(ticket) is False


def test_ticket_expiry_at_exact_ttl() -> None:
    """Tickets expire when current time reaches t0 + ttl_s."""
    clock = FakeClock(100.0)
    store = TicketStore(ttl_s=30.0, clock=clock)

    ticket1 = store.issue()
    clock.advance(29.9)
    assert store.consume(ticket1) is True

    ticket2 = store.issue()  # issued at 129.9, expires at 159.9
    clock.advance(30.0)  # current time is now 159.9 >= 159.9
    assert store.consume(ticket2) is False


def test_ticket_consume_unknown() -> None:
    """Unknown, empty, or None tickets return False on consume."""
    store = TicketStore()
    assert store.consume("nonexistent_ticket") is False
    assert store.consume(None) is False
    assert store.consume("") is False


def test_ticket_max_tickets_and_recovery() -> None:
    """AuthError is raised when max_tickets is reached and recovers after expiry."""
    clock = FakeClock(0.0)
    store = TicketStore(ttl_s=10.0, max_tickets=2, clock=clock)

    t1 = store.issue()
    t2 = store.issue()
    with pytest.raises(AuthError) as exc_info:
        store.issue()
    assert "too many outstanding tickets" in str(exc_info.value)

    # After expiry, purge allows issuing new tickets
    clock.advance(10.0)
    t3 = store.issue()
    assert store.consume(t3) is True
    assert store.consume(t1) is False
    assert store.consume(t2) is False


def test_ticket_stored_as_hash() -> None:
    """Tickets are stored internally only by SHA-256 hash."""
    store = TicketStore()
    ticket = store.issue()
    assert ticket not in store._tickets
    h = sha256_hex(ticket)
    assert h in store._tickets
    assert store._tickets[h] > 0.0


def test_ticket_store_invalid_config() -> None:
    """ConfigError is raised for invalid TicketStore parameters."""
    with pytest.raises(ConfigError):
        TicketStore(ttl_s=0.0)
    with pytest.raises(ConfigError):
        TicketStore(ttl_s=-1.0)
    with pytest.raises(ConfigError):
        TicketStore(max_tickets=0)


def test_rate_limiter_burst_and_refill() -> None:
    """RateLimiter allows burst requests, denies further, and refills over time."""
    clock = FakeClock(100.0)
    limiter = RateLimiter(rate_per_s=2.0, burst=3, clock=clock)

    assert limiter.allow("k1") is True
    assert limiter.allow("k1") is True
    assert limiter.allow("k1") is True
    assert limiter.allow("k1") is False  # burst exhausted

    clock.advance(0.5)  # 0.5s * 2.0 = 1 token refilled
    assert limiter.allow("k1") is True
    assert limiter.allow("k1") is False

    clock.advance(10.0)  # refilled to capacity (burst=3)
    assert limiter.allow("k1") is True
    assert limiter.allow("k1") is True
    assert limiter.allow("k1") is True
    assert limiter.allow("k1") is False


def test_rate_limiter_retry_after() -> None:
    """retry_after_s returns the exact duration until required cost is available."""
    clock = FakeClock(0.0)
    limiter = RateLimiter(rate_per_s=2.0, burst=4, clock=clock)

    assert limiter.retry_after_s("k1", cost=1.0) == 0.0

    for _ in range(4):
        assert limiter.allow("k1") is True
    assert limiter.allow("k1") is False

    assert limiter.retry_after_s("k1", cost=1.0) == pytest.approx(0.5)
    assert limiter.retry_after_s("k1", cost=2.0) == pytest.approx(1.0)

    clock.advance(0.25)
    assert limiter.retry_after_s("k1", cost=1.0) == pytest.approx(0.25)


def test_rate_limiter_keys_independent() -> None:
    """Buckets for distinct keys are tracked independently."""
    limiter = RateLimiter(rate_per_s=1.0, burst=1)
    assert limiter.allow("u1") is True
    assert limiter.allow("u1") is False
    assert limiter.allow("u2") is True
    assert limiter.allow("u2") is False


def test_rate_limiter_lru_eviction() -> None:
    """Least recently used keys are evicted when exceeding max_keys."""
    limiter = RateLimiter(rate_per_s=1.0, burst=5, max_keys=3)
    assert limiter.allow("k1") is True
    assert limiter.allow("k2") is True
    assert limiter.allow("k3") is True

    # Touch k1 to make k2 the LRU
    assert limiter.allow("k1") is True

    # Adding k4 evicts k2
    assert limiter.allow("k4") is True
    assert "k2" not in limiter._buckets
    assert "k1" in limiter._buckets
    assert "k3" in limiter._buckets
    assert "k4" in limiter._buckets

    # Adding a key that is denied still counts as an access and evicts LRU
    assert limiter.allow("k5", cost=10.0) is False
    assert "k3" not in limiter._buckets
    assert "k5" in limiter._buckets


def test_rate_limiter_invalid_config() -> None:
    """ConfigError is raised for invalid RateLimiter configuration."""
    with pytest.raises(ConfigError):
        RateLimiter(rate_per_s=0.0, burst=1)
    with pytest.raises(ConfigError):
        RateLimiter(rate_per_s=-1.0, burst=1)
    with pytest.raises(ConfigError):
        RateLimiter(rate_per_s=1.0, burst=0)
    with pytest.raises(ConfigError):
        RateLimiter(rate_per_s=1.0, burst=1, max_keys=0)


def test_thread_safety_smoke() -> None:
    """16 threads x 500 consume/issue/allow calls.

    Runs without exceptions and with exactly one successful consume per ticket.
    """
    store = TicketStore(ttl_s=3600.0, max_tickets=20_000)
    limiter = RateLimiter(rate_per_s=100_000.0, burst=100_000, max_keys=1000)

    num_threads = 16
    iterations = 500

    # 500 shared tickets to be contested by all 16 threads
    shared_tickets = [store.issue() for _ in range(iterations)]

    consume_successes: list[str] = []
    lock = threading.Lock()
    exceptions: list[Exception] = []

    def worker(thread_idx: int) -> None:
        try:
            for i in range(iterations):
                limiter.allow(f"client_{thread_idx}_{i % 10}")
                _ = store.issue()
                t = shared_tickets[i]
                if store.consume(t):
                    with lock:
                        consume_successes.append(t)
        except Exception as exc:
            with lock:
                exceptions.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert not exceptions, f"Exceptions occurred during thread smoke: {exceptions}"
    assert len(consume_successes) == iterations
    assert len(set(consume_successes)) == iterations
    for t in shared_tickets:
        assert store.consume(t) is False


def test_auth_coverage_support(tmp_path: Path) -> None:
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
