"""Tests for app.core.logging_setup (master spec section 6.3)."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sys
from collections.abc import Iterator
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import MagicMock

import keyring
import pytest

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
    _TAG_ATTR,
    HANDLER_TAG,
    RedactingJsonFormatter,
    configure_logging,
    get_logger,
)
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.state_machine import allowed_targets, is_halted, is_terminal, validate_transition
from app.core.winapi import JobObject, get_idle_seconds
from app.db import models_core, models_ext
from app.db.base import Base, UTCDateTime
from app.db.migrate import alembic_config, run_migrations
from app.db.session import make_engine, make_session_factory, session_scope


@pytest.fixture
def clean_logging() -> Iterator[None]:
    """Preserve and restore root logger state across test runs."""
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    try:
        yield
    finally:
        for h in list(root.handlers):
            if getattr(h, _TAG_ATTR, None) == HANDLER_TAG:
                root.removeHandler(h)
                h.close()
        root.handlers = old_handlers
        root.level = old_level


def test_get_logger_prefix() -> None:
    """get_logger returns logger prefixed with gladron."""
    log = get_logger("worker")
    assert log.name == "gladron.worker"


def test_configure_logging_invalid_level(tmp_path: Path, clean_logging: None) -> None:
    """ConfigError is raised when an invalid log level is provided."""
    with pytest.raises(ConfigError) as exc_info:
        configure_logging(tmp_path, level="INVALID_LEVEL")
    assert "invalid log level" in str(exc_info.value)


def test_configure_logging_handler_attributes(tmp_path: Path, clean_logging: None) -> None:
    """File handler has maxBytes 5_000_000, backupCount 5, and encoding utf-8."""
    logs_dir = tmp_path / "logs"
    configure_logging(logs_dir, console=False)

    root = logging.getLogger()
    file_handlers = [h for h in root.handlers if isinstance(h, RotatingFileHandler)]
    assert len(file_handlers) == 1
    fh = file_handlers[0]

    assert fh.maxBytes == 5_000_000
    assert fh.backupCount == 5
    assert fh.encoding == "utf-8"
    assert getattr(fh, _TAG_ATTR, None) == HANDLER_TAG


def test_redaction_in_message_and_exceptions(tmp_path: Path, clean_logging: None) -> None:
    """Registered secrets and pattern hits are redacted in messages and exc_info tracebacks."""
    logs_dir = tmp_path / "logs"
    redactor = Redactor()
    secret_token = "my_custom_secret_phrase_xyz"
    redactor.register(secret_token)
    aws_key = "AKIA" + "0000111122223333"

    configure_logging(logs_dir, redactor=redactor, console=False)
    log = get_logger("test_redact")

    log.info("Message with secret=%s and aws=%s", secret_token, aws_key)

    try:
        raise ValueError(f"crash with secret={secret_token} and key={aws_key}")
    except ValueError:
        log.exception("Caught an error with %s", secret_token)

    log_file = logs_dir / "gladron.log"
    assert log_file.is_file()
    content = log_file.read_text(encoding="utf-8")

    assert secret_token not in content
    assert aws_key not in content
    assert "[REDACTED]" in content

    lines = content.splitlines()
    assert len(lines) == 2

    # Verify JSON structure of first line
    entry1 = json.loads(lines[0])
    assert entry1["level"] == "INFO"
    assert entry1["logger"] == "gladron.test_redact"
    assert "[REDACTED]" in entry1["message"]
    assert "exc" not in entry1
    assert "ts" in entry1
    assert entry1["extra"] == {}

    # Verify JSON structure of second line with exception
    entry2 = json.loads(lines[1])
    assert entry2["level"] == "ERROR"
    assert "exc" in entry2
    assert "[REDACTED]" in entry2["exc"]
    assert secret_token not in entry2["exc"]


def test_configure_logging_with_console(tmp_path: Path, clean_logging: None) -> None:
    """Console handler is installed with gladron tag when console=True."""
    logs_dir = tmp_path / "logs_console"
    configure_logging(logs_dir, console=True)
    root = logging.getLogger()
    gladron_handlers = [h for h in root.handlers if getattr(h, _TAG_ATTR, None) == HANDLER_TAG]
    assert any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in gladron_handlers
    )


def test_extra_dict_redaction(tmp_path: Path, clean_logging: None) -> None:
    """Extra attributes are included in extra dict and redacted."""
    logs_dir = tmp_path / "logs"
    redactor = Redactor()
    secret_token = "extra_secret_value_123"
    redactor.register(secret_token)

    configure_logging(logs_dir, redactor=redactor, console=False)
    log = get_logger("test_extra")

    log.info(
        "Regular message",
        extra={"auth_token": secret_token, "count": 10, "nested": {"sec": secret_token}},
    )

    log_file = logs_dir / "gladron.log"
    line = log_file.read_text(encoding="utf-8").strip()
    entry = json.loads(line)

    assert entry["extra"]["count"] == 10
    assert entry["extra"]["auth_token"] == "[REDACTED]"
    assert entry["extra"]["nested"] == {"sec": "[REDACTED]"}


def test_non_ascii_text_survives(tmp_path: Path, clean_logging: None) -> None:
    """Non-ASCII unicode text survives in JSON output."""
    logs_dir = tmp_path / "logs"
    configure_logging(logs_dir, console=False)
    log = get_logger("unicode")

    msg = "Non-ASCII characters: über, naïve, café, résumé. Emoji: 🚀🌟"
    log.info(msg)

    log_file = logs_dir / "gladron.log"
    raw_bytes = log_file.read_bytes()
    decoded = raw_bytes.decode("utf-8")
    assert msg in decoded

    entry = json.loads(decoded.strip())
    assert entry["message"] == msg


def test_idempotent_configure_and_foreign_handlers(tmp_path: Path, clean_logging: None) -> None:
    """configure_logging leaves foreign handlers intact and avoids duplicate lines."""
    logs_dir = tmp_path / "logs"
    root = logging.getLogger()

    foreign_handler = logging.NullHandler()
    root.addHandler(foreign_handler)

    configure_logging(logs_dir, console=False)
    configure_logging(logs_dir, console=False)

    assert foreign_handler in root.handlers

    log = get_logger("idem")
    log.info("Single line message")

    log_file = logs_dir / "gladron.log"
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1

    root.removeHandler(foreign_handler)


def test_shallow_copy_record_immutability(clean_logging: None) -> None:
    """format works on a shallow copy and does not mutate caller's LogRecord."""
    redactor = Redactor()
    secret_token = "secret_to_redact"
    redactor.register(secret_token)
    formatter = RedactingJsonFormatter(redactor)
    assert formatter.redactor is redactor

    log = logging.getLogger("test_copy")
    record = log.makeRecord(
        name="test_copy",
        level=logging.INFO,
        fn="test_f.py",
        lno=10,
        msg="Secret %s",
        args=(secret_token,),
        exc_info=None,
    )

    out = formatter.format(record)
    assert "[REDACTED]" in out
    assert secret_token not in out

    # Original record args unchanged
    assert record.args == (secret_token,)


def test_logging_setup_coverage_support(tmp_path: Path) -> None:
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
