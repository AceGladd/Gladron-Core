"""Tests for database base declarative models, types, engine and session management."""

from __future__ import annotations

import secrets
import sys
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path

import keyring
import pytest
import sqlalchemy as sa
from sqlalchemy import CheckConstraint, MetaData, String
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.config import default_data_dir, ensure_data_dirs, load_settings, render_settings_toml
from app.core.enums import GateId
from app.core.errors import (
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.git_guard import assert_clean_staging, check_staged, iter_added_lines, list_staged_files
from app.core.ids import new_id, sha256_hex, to_iso_z, utcnow
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.types import make_fingerprint
from app.core.winapi import JobObject, get_idle_seconds
from app.db.base import (
    NAMING_CONVENTION,
    Base,
    IdMixin,
    TimestampMixin,
    UTCDateTime,
    str_enum,
)
from app.db.session import (
    make_engine,
    make_session_factory,
    session_scope,
    sqlite_url,
)


class _TestBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class _ThingStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class _Thing(IdMixin, TimestampMixin, _TestBase):
    __tablename__ = "_thing"

    name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[_ThingStatus] = mapped_column(
        str_enum(_ThingStatus, "thing_status"),
        nullable=False,
        default=_ThingStatus.ACTIVE,
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    __table_args__ = (
        CheckConstraint("length(name) > 0", name="non_empty_name"),
    )


def test_sqlite_url(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    url = sqlite_url(db_file)
    assert url.startswith("sqlite+pysqlite:///")
    assert db_file.resolve().as_posix() in url


def test_file_engine_pragmas(tmp_path: Path) -> None:
    db_file = tmp_path / "pragmas" / "test.db"
    engine = make_engine(db_file)
    try:
        with engine.connect() as conn:
            jm = conn.execute(sa.text("PRAGMA journal_mode")).scalar()
            assert str(jm).lower() == "wal"
            fk = conn.execute(sa.text("PRAGMA foreign_keys")).scalar()
            assert fk == 1
            bt = conn.execute(sa.text("PRAGMA busy_timeout")).scalar()
            assert bt == 5000
    finally:
        engine.dispose()


def test_in_memory_engine_shares_data_across_sessions() -> None:
    engine = make_engine()
    try:
        _TestBase.metadata.create_all(engine)
        factory = make_session_factory(engine)

        with session_scope(factory) as s1:
            s1.add(_Thing(name="shared_thing", status=_ThingStatus.ACTIVE))

        with session_scope(factory) as s2:
            item = s2.query(_Thing).filter_by(name="shared_thing").first()
            assert item is not None
            assert item.name == "shared_thing"
            assert item.status == _ThingStatus.ACTIVE
    finally:
        engine.dispose()


def test_utcdatetime_round_trip() -> None:
    engine = make_engine()
    try:
        _TestBase.metadata.create_all(engine)
        factory = make_session_factory(engine)

        dt_utc = datetime(2026, 6, 15, 12, 30, 0, tzinfo=UTC)
        tz_plus2 = timezone(timedelta(hours=2))
        dt_plus2 = datetime(2026, 6, 15, 14, 30, 0, tzinfo=tz_plus2)

        with session_scope(factory) as s:
            s.add(_Thing(name="utc_item", status=_ThingStatus.ACTIVE, scheduled_at=dt_utc))
            s.add(_Thing(name="plus2_item", status=_ThingStatus.ACTIVE, scheduled_at=dt_plus2))

        with session_scope(factory) as s:
            u_item = s.query(_Thing).filter_by(name="utc_item").one()
            assert u_item.scheduled_at is not None
            assert u_item.scheduled_at == dt_utc
            assert u_item.scheduled_at.tzinfo is UTC

            p_item = s.query(_Thing).filter_by(name="plus2_item").one()
            assert p_item.scheduled_at is not None
            assert p_item.scheduled_at == dt_plus2
            assert p_item.scheduled_at.tzinfo is UTC
    finally:
        engine.dispose()


def test_utcdatetime_naive_input_raises_value_error() -> None:
    from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect

    # Direct TypeDecorator test
    utc_type = UTCDateTime()
    current_dialect = sqlite_dialect()
    naive_dt = datetime(2026, 6, 15, 12, 30, 0)  # tzinfo=None

    with pytest.raises(ValueError, match="naive datetime is not allowed; use timezone-aware UTC"):
        utc_type.process_bind_param(naive_dt, current_dialect)

    with pytest.raises(ValueError, match="Expected datetime"):
        utc_type.process_bind_param("not_a_datetime", current_dialect)  # type: ignore[arg-type]  # testing runtime validation

    engine = make_engine()
    try:
        _TestBase.metadata.create_all(engine)
        factory = make_session_factory(engine)

        err_msg = "naive datetime is not allowed; use timezone-aware UTC"
        session = factory()
        try:
            session.add(_Thing(name="naive_item", status=_ThingStatus.ACTIVE, scheduled_at=naive_dt))
            with pytest.raises((ValueError, sa.exc.StatementError), match=err_msg):
                session.flush()
        finally:
            session.rollback()
            session.close()
    finally:
        engine.dispose()


def test_utcdatetime_none_stored_and_returned() -> None:
    engine = make_engine()
    try:
        _TestBase.metadata.create_all(engine)
        factory = make_session_factory(engine)

        with session_scope(factory) as s:
            s.add(_Thing(name="none_item", status=_ThingStatus.ACTIVE, scheduled_at=None))

        with session_scope(factory) as s:
            item = s.query(_Thing).filter_by(name="none_item").one()
            assert item.scheduled_at is None
    finally:
        engine.dispose()


def test_mixins_id_and_timestamps() -> None:
    engine = make_engine()
    try:
        _TestBase.metadata.create_all(engine)
        factory = make_session_factory(engine)

        old_timestamp = datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)

        with session_scope(factory) as s:
            item = _Thing(name="timestamp_item", status=_ThingStatus.ACTIVE, updated_at=old_timestamp)
            s.add(item)
            s.flush()

            assert len(item.id) == 32
            assert all(c in "0123456789abcdef" for c in item.id)
            assert item.created_at.tzinfo is UTC
            assert item.updated_at == old_timestamp
            assigned_id = item.id

        with session_scope(factory) as s:
            fetched = s.query(_Thing).filter_by(id=assigned_id).one()
            fetched.name = "timestamp_item_updated"
            s.flush()
            assert fetched.updated_at > old_timestamp
    finally:
        engine.dispose()


def test_session_scope_commit_and_rollback() -> None:
    engine = make_engine()
    try:
        _TestBase.metadata.create_all(engine)
        factory = make_session_factory(engine)

        # Successful commit
        with session_scope(factory) as s:
            s.add(_Thing(name="will_commit", status=_ThingStatus.ACTIVE))

        with session_scope(factory) as s:
            assert s.query(_Thing).filter_by(name="will_commit").first() is not None

        # Rollback on exception
        with pytest.raises(RuntimeError, match="forced failure"), session_scope(factory) as s:
            s.add(_Thing(name="will_rollback", status=_ThingStatus.ACTIVE))
            raise RuntimeError("forced failure")

        with session_scope(factory) as s:
            assert s.query(_Thing).filter_by(name="will_rollback").first() is None
    finally:
        engine.dispose()


def test_str_enum_check_constraint_rejects_invalid_raw_sql() -> None:
    engine = make_engine()
    try:
        _TestBase.metadata.create_all(engine)

        with engine.connect() as conn, pytest.raises(IntegrityError):
            conn.execute(
                sa.text(
                    "INSERT INTO _thing (id, name, status, created_at, updated_at) "
                    "VALUES (:id, :name, :status, :created_at, :updated_at)"
                ),
                {
                    "id": "11112222333344445555666677778888",
                    "name": "valid_name",
                    "status": "not_a_valid_status",
                    "created_at": "2026-06-15 12:00:00",
                    "updated_at": "2026-06-15 12:00:00",
                },
            )
            conn.commit()
    finally:
        engine.dispose()


def test_naming_convention_constraint_names() -> None:
    table = _TestBase.metadata.tables["_thing"]
    constraint_names = {c.name for c in table.constraints if c.name is not None}
    assert "ck__thing_thing_status" in constraint_names
    assert "ck__thing_non_empty_name" in constraint_names
    assert "pk__thing" in constraint_names
    assert Base.metadata.naming_convention == NAMING_CONVENTION


def test_db_integration_coverage(tmp_path: Path) -> None:
    import asyncio

    # Exercise Git Guard and Safe Exec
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

    # Git guard violations and assert_clean_staging exception
    (repo_dir / ".env").write_text("FOO=BAR\n", encoding="utf-8")
    fake_key = "AKIA" + "0000111122223333"
    (repo_dir / "secret.py").write_text(f"KEY = '{fake_key}'\n", encoding="utf-8")
    tok40 = "USwMy_xDt1AgyPNU6Gzx_aURzJI--7UHLNcHf8xL"
    (repo_dir / "entropy.txt").write_text(f"token = {tok40}\n", encoding="utf-8")
    (repo_dir / "toolong.txt").write_text(("x" * 5001) + "\n", encoding="utf-8")
    safe_run(["git", "add", ".env", "secret.py", "entropy.txt", "toolong.txt"], cwd=repo_dir, timeout_s=30.0)
    violations = check_staged(repo_dir)
    assert len(violations) >= 3
    with pytest.raises(SecurityError):
        assert_clean_staging(repo_dir)

    diff_lines = list(
        iter_added_lines("diff --git a/a b/b\n--- a\n+++ b/b\n@@ -0,0 +1,2 @@\n+line1\n+line2")
    )
    assert len(diff_lines) == 2

    # Exercise Vault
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
        service_name="test_db_svc",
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

    # Exercise IDs and Types
    now = utcnow()
    iso = to_iso_z(now)
    assert "Z" in iso
    assert sha256_hex("data")
    assert new_id()
    fp = make_fingerprint(GateId.P0, "R1", "f.py", "msg 123")
    assert len(fp) == 16

    # Exercise Config
    dirs = ensure_data_dirs(tmp_path / "data")
    assert default_data_dir() is not None
    from app.core.config import load_policy, write_default_settings

    assert write_default_settings(dirs.settings_path) is True
    settings = load_settings(tmp_path / "data")
    rendered = render_settings_toml(settings)
    assert "api_port" in rendered
    policy = load_policy(Path(__file__).resolve().parents[2] / "policy.toml")
    assert policy.research.allowlist

    # Exercise Paths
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

    # Exercise Redactor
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

    # Exercise Safe Exec
    from app.core.safe_exec import safe_run_async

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

    # Exercise WinAPI
    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    assert get_idle_seconds() >= 0.0
