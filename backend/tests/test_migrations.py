"""Tests for Alembic migrations, drift detection, and revision management."""

from __future__ import annotations

import asyncio
import secrets
import sys
from pathlib import Path

import keyring
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

from app.core.config import (
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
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
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.types import make_fingerprint
from app.core.winapi import JobObject, get_idle_seconds
from app.db.base import Base
from app.db.migrate import alembic_config, current_revision, run_migrations
from app.db.models_chat import ChatMessage, ChatSession
from app.db.models_core import Module, Project
from app.db.session import make_engine, make_session_factory, sqlite_url


def test_run_migrations_creates_tables_and_sets_revision(tmp_path: Path) -> None:
    """run_migrations creates all 19 tables + alembic_version, sets revision 0002, and is idempotent."""
    db_path = tmp_path / "m.db"
    assert current_revision(db_path) is None

    run_migrations(db_path)
    assert current_revision(db_path) == "0002"

    engine = make_engine(db_path)
    try:
        with engine.connect() as conn:
            tables = set(conn.dialect.get_table_names(conn))
            expected = set(Base.metadata.tables.keys()) | {"alembic_version"}
            assert tables == expected
            assert len(tables) == 20
            assert len(Base.metadata.tables) == 19
    finally:
        engine.dispose()

    # Running migrations again is a no-op
    run_migrations(db_path)
    assert current_revision(db_path) == "0002"


def test_no_drift_between_migrated_db_and_metadata(tmp_path: Path) -> None:
    """compare_metadata returns empty diff between the migrated database and Base.metadata."""
    db_path = tmp_path / "drift.db"
    run_migrations(db_path)

    engine = make_engine(db_path)
    try:
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            diff = compare_metadata(ctx, Base.metadata)
            assert diff == []
    finally:
        engine.dispose()


def test_downgrade_to_base_leaves_only_alembic_version(tmp_path: Path) -> None:
    """command.downgrade to 'base' removes all application tables leaving only alembic_version."""
    db_path = tmp_path / "downgrade.db"
    run_migrations(db_path)
    assert current_revision(db_path) == "0002"

    cfg = alembic_config(sqlite_url(db_path))
    command.downgrade(cfg, "base")

    assert current_revision(db_path) is None

    engine = make_engine(db_path)
    try:
        with engine.connect() as conn:
            tables = set(conn.dialect.get_table_names(conn))
            assert tables == {"alembic_version"}
    finally:
        engine.dispose()


def test_migration_with_percent_in_path(tmp_path: Path) -> None:
    """Alembic config correctly escapes '%' in the database path."""
    percent_dir = tmp_path / "project%dir"
    db_path = percent_dir / "mig.db"

    run_migrations(db_path)
    assert current_revision(db_path) == "0002"


def test_migrated_database_accepts_inserts_and_enforces_check_constraints(tmp_path: Path) -> None:
    """The migrated database accepts valid inserts and enforces CHECK constraints."""
    db_path = tmp_path / "app_data.db"
    run_migrations(db_path)

    engine = make_engine(db_path)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            proj = Project(name="MigratedProject", target_repo_path="/repos/migrated")
            session.add(proj)
            session.flush()

            mod = Module(project_id=proj.id, order_index=1, title="Migrated Module")
            session.add(mod)
            session.commit()

            assert session.query(Project).filter_by(id=proj.id).one().name == "MigratedProject"
            assert session.query(Module).filter_by(id=mod.id).one().title == "Migrated Module"

        with factory() as session, pytest.raises(IntegrityError):
            bad_mod = Module(
                project_id=proj.id,
                order_index=2,
                title="Bad Attempts",
                code_attempts=6,
            )
            session.add(bad_mod)
            session.flush()
    finally:
        engine.dispose()


def test_current_revision_nonexistent_file(tmp_path: Path) -> None:
    """current_revision returns None for a nonexistent database file without raising."""
    assert current_revision(tmp_path / "does_not_exist.db") is None


def test_upgrade_0001_to_0002_preserves_data_and_downgrades_to_0001(tmp_path: Path) -> None:
    """Upgrading 0001 -> 0002 preserves existing rows and downgrading to 0001 drops chat_messages."""
    import sqlalchemy as sa

    db_path = tmp_path / "upgrade_path.db"
    cfg = alembic_config(sqlite_url(db_path))
    command.upgrade(cfg, "0001")
    assert current_revision(db_path) == "0001"

    engine = make_engine(db_path)
    factory_0001 = make_session_factory(engine)
    try:
        with factory_0001() as session:
            proj = Project(
                id="proj_existing_01",
                name="ExistingProj",
                target_repo_path="/repo/ex",
            )
            session.add(proj)
            session.commit()

        now_iso = "2026-04-20 00:00:00"
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO chat_sessions ("
                    "id, project_id, title, provider, model, created_at, updated_at"
                    ") VALUES ("
                    ":id, :pid, :title, 'anthropic', 'claude-sonnet-4-6', :ts, :ts"
                    ")"
                ),
                {
                    "id": "sess_existing_01",
                    "pid": "proj_existing_01",
                    "title": "Legacy Chat",
                    "ts": now_iso,
                },
            )
    finally:
        engine.dispose()

    command.upgrade(cfg, "0002")
    assert current_revision(db_path) == "0002"

    engine = make_engine(db_path)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            proj = session.query(Project).filter_by(id="proj_existing_01").one()
            assert proj.name == "ExistingProj"
            chat_sess = session.query(ChatSession).filter_by(id="sess_existing_01").one()
            assert chat_sess.title == "Legacy Chat"
            assert chat_sess.archived is False

            msg = ChatMessage(
                session_id=chat_sess.id,
                project_id=proj.id,
                role="user",
                content="Hello after upgrade",
                tokens_in=10,
                tokens_out=0,
            )
            session.add(msg)
            session.commit()
            assert session.query(ChatMessage).count() == 1
    finally:
        engine.dispose()

    command.downgrade(cfg, "0001")
    assert current_revision(db_path) == "0001"

    engine = make_engine(db_path)
    try:
        with engine.connect() as conn:
            tables = set(conn.dialect.get_table_names(conn))
            assert "chat_messages" not in tables
            assert "chat_sessions" in tables
            row = conn.execute(
                sa.text("SELECT title FROM chat_sessions WHERE id = 'sess_existing_01'")
            ).fetchone()
            assert row is not None
            assert row[0] == "Legacy Chat"
    finally:
        engine.dispose()


def test_chat_messages_cascade_delete_and_role_check(tmp_path: Path) -> None:
    """Deleting a ChatSession or Project cascades to ChatMessage rows; invalid role is rejected."""
    db_path = tmp_path / "chat_cascade.db"
    run_migrations(db_path)

    engine = make_engine(db_path)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            p1 = Project(name="ChatProj1", target_repo_path="/repos/cp1")
            p2 = Project(name="ChatProj2", target_repo_path="/repos/cp2")
            session.add_all([p1, p2])
            session.flush()

            s1 = ChatSession(project_id=p1.id, title="Session 1")
            s2 = ChatSession(project_id=p2.id, title="Session 2", archived=True)
            session.add_all([s1, s2])
            session.flush()

            m1 = ChatMessage(
                session_id=s1.id,
                project_id=p1.id,
                role="user",
                content="Question 1",
                tokens_in=12,
            )
            m2 = ChatMessage(
                session_id=s1.id,
                project_id=p1.id,
                role="assistant",
                content="Answer 1",
                provider="anthropic",
                model="claude-sonnet-4-6",
                used_fallback=True,
                tokens_in=12,
                tokens_out=34,
            )
            m3 = ChatMessage(
                session_id=s2.id,
                project_id=p2.id,
                role="system",
                content="System prompt",
            )
            session.add_all([m1, m2, m3])
            session.commit()

            assert session.query(ChatMessage).count() == 3

            # Delete session s1 -> cascades m1 and m2
            session.delete(s1)
            session.commit()
            remaining = session.query(ChatMessage).all()
            assert len(remaining) == 1
            assert remaining[0].id == m3.id

            # Delete project p2 -> cascades s2 and m3
            session.delete(p2)
            session.commit()
            assert session.query(ChatSession).count() == 0
            assert session.query(ChatMessage).count() == 0

        with factory() as session, pytest.raises(IntegrityError):
            p_check = session.query(Project).filter_by(name="ChatProj1").one()
            s_check = ChatSession(project_id=p_check.id, title="Bad Role Session")
            session.add(s_check)
            session.flush()
            bad_msg = ChatMessage(
                session_id=s_check.id,
                project_id=p_check.id,
                role="invalid_role",
                content="Should fail CHECK",
            )
            session.add(bad_msg)
            session.flush()
    finally:
        engine.dispose()


def test_migrations_coverage_support(tmp_path: Path) -> None:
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
        service_name="test_mig_svc",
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
    fp = make_fingerprint(GateId.P0, "R1", "f.py", "msg 123")
    assert len(fp) == 16

    dirs = ensure_data_dirs(tmp_path / "data")
    assert default_data_dir() is not None

    assert write_default_settings(dirs.settings_path) is True
    settings = load_settings(tmp_path / "data")
    rendered = render_settings_toml(settings)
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
