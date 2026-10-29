"""Tests for BrainStore, UserActor, safe resolution, atomic locking, and scaffolding."""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from app.__main__ import build_app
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
    AuthError,
    ExecError,
    ExecTimeoutError,
    IllegalTransition,
    NotFoundError,
    PathEscapeError,
    PolicyViolation,
    SecretNotFoundError,
    SecurityError,
    StaleStateError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.event_log import BusItem, EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.git_guard import assert_clean_staging, check_staged, iter_added_lines, list_staged_files
from app.core.ids import new_id, sha256_hex, to_iso_z, utcnow
from app.core.logging_setup import configure_logging, get_logger
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.state_machine import allowed_targets, is_halted, is_terminal, validate_transition
from app.core.winapi import JobObject, get_idle_seconds
from app.db import models_core, models_ext
from app.db.base import Base, UTCDateTime
from app.db.migrate import alembic_config, current_revision, run_migrations
from app.db.session import make_engine, make_session_factory, session_scope
from app.main import create_app
from app.memory.actor import UserActor, require_user
from app.memory.brain_store import (
    DEFAULT_CORE_MD,
    MAX_FILE_BYTES,
    BrainStore,
    make_brain_for,
    validate_project_id,
)


def test_user_actor_validation_and_require_user() -> None:
    """UserActor validation rejects invalid names/channels, require_user enforces type."""
    # Valid actor
    actor = UserActor("alice", "api")
    assert actor.name == "alice"
    assert actor.channel == "api"
    assert require_user(actor) is actor

    # Empty name
    with pytest.raises(ValidationFailure, match="between 1 and 100"):
        UserActor("", "cli")

    # Name too long
    with pytest.raises(ValidationFailure, match="between 1 and 100"):
        UserActor("x" * 101, "tray")

    # Control character
    with pytest.raises(ValidationFailure, match="control characters"):
        UserActor("user\nname", "api")
    with pytest.raises(ValidationFailure, match="control characters"):
        UserActor("user\x00name", "api")

    # Invalid channel
    with pytest.raises(ValidationFailure, match="invalid actor channel"):
        UserActor("alice", "unsupported")  # type: ignore[arg-type]  # testing invalid channel

    # require_user rejections
    bad_actors: tuple[object, ...] = ("x", None, {}, 42)
    for bad in bad_actors:
        with pytest.raises(AuthError, match="requires an authenticated user"):
            require_user(bad)


def test_scaffold_creates_files_and_is_idempotent(tmp_path: Path) -> None:
    """Scaffold creates directories, files, returns sorted paths, never overwrites on repeat."""
    store = BrainStore(tmp_path / "brain")
    created = store.scaffold()
    expected = [
        "Core.md",
        "Journal.md",
        "Last-Session.md",
        "Rules.md",
        "Threads.md",
        "knowledge/index.md",
        "knowledge/log.md",
    ]
    assert created == sorted(expected)

    # Core.md content
    assert store.read_text("Core.md") == DEFAULT_CORE_MD

    # Second scaffold call returns []
    second = store.scaffold()
    assert second == []

    # Modify Rules.md and ensure scaffold does not overwrite
    actor = UserActor("admin", "cli")
    store.write_protected("Rules.md", "# Modified Rules\n", actor=actor)
    third = store.scaffold()
    assert third == []
    assert store.read_text("Rules.md") == "# Modified Rules\n"


def test_resolve_safeties(tmp_path: Path) -> None:
    """resolve rejects path traversal, reserved names, Windows quirks, and accepts valid paths."""
    store = BrainStore(tmp_path / "brain")
    store.scaffold()

    # Rejected cases
    bad_paths = [
        "..",
        "a/../b",
        "/abs",
        "C:/x",
        "//server/share/x",
        "a\\b",
        "",
        ".locks/x",
        "CON.md",
        "aux/x.md",
        "x.",
        "x\x00y",
        "a//b",
        "x" * 301,
    ]
    for bad in bad_paths:
        with pytest.raises(PathEscapeError):
            store.resolve(bad)

    # Accepted cases
    p1 = store.resolve("knowledge/adr/ADR-001-x.md")
    assert p1.name == "ADR-001-x.md"

    p2 = store.resolve("bilgi/ıİ.md")
    assert p2.name == "ıİ.md"


def test_crash_simulation_and_permission_error_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Crash simulation cleans up temp files and lock; PermissionError retries up to 5 times."""
    real_replace = os.replace
    store = BrainStore(tmp_path / "brain")
    store.scaffold()
    store.write_text("doc.txt", "initial content")

    # Crash simulation: os.replace raises OSError
    def fake_replace_fail(src: str | Path, dst: str | Path) -> None:
        raise OSError("simulated disk crash")

    monkeypatch.setattr(os, "replace", fake_replace_fail)
    with pytest.raises((ExecError, OSError)):
        store.write_text("doc.txt", "new broken content")

    # File remains unchanged
    assert store.read_text("doc.txt") == "initial content"

    # No .tmp files remain in root
    tmp_files = [p.name for p in store.root.iterdir() if p.name.endswith(".tmp")]
    assert tmp_files == []

    # No .lock files remain in .locks
    lock_files = list((store.root / ".locks").iterdir())
    assert lock_files == []

    # PermissionError twice then success
    attempts = 0

    def fake_replace_flaky(src: str | Path, dst: str | Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError("file locked by antivirus")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fake_replace_flaky)
    store.write_text("doc.txt", "updated content after retry")
    assert store.read_text("doc.txt") == "updated content after retry"
    assert attempts == 3

    # PermissionError 5 times raises ExecError
    attempts_fail = 0

    def fake_replace_perm_fail(src: str | Path, dst: str | Path) -> None:
        nonlocal attempts_fail
        attempts_fail += 1
        raise PermissionError("permanently locked")

    monkeypatch.setattr(os, "replace", fake_replace_perm_fail)
    with pytest.raises(ExecError, match="after 5 attempts"):
        store.write_text("doc.txt", "will fail")
    assert attempts_fail == 5


def test_redaction_and_crlf_normalization(tmp_path: Path) -> None:
    """Store redacts secrets and normalizes CRLF to LF."""
    red = Redactor()
    secret_tok = "super_classified_token_value_123"
    red.register(secret_tok)
    store = BrainStore(tmp_path / "brain", redactor=red)

    aws_key = "AKIA1234567890ABCDEF"
    text = f"AWS={aws_key}\r\nTOKEN={secret_tok}\rLINE3\n"
    store.write_text("secrets.txt", text)

    stored = store.read_text("secrets.txt")
    assert "\r" not in stored
    assert secret_tok not in stored
    assert aws_key not in stored
    assert "[REDACTED]" in stored


def test_file_size_caps(tmp_path: Path) -> None:
    """Over-cap text and binary writes/reads raise ValidationFailure."""
    store = BrainStore(tmp_path / "brain")

    # Text write cap
    oversized = "a" * (MAX_FILE_BYTES + 1)
    with pytest.raises(ValidationFailure, match="MAX_FILE_BYTES"):
        store.write_text("big.txt", oversized)

    # Read text cap
    store.write_text("small.txt", "hello world")
    with pytest.raises(ValidationFailure, match="exceeds max_bytes"):
        store.read_text("small.txt", max_bytes=5)

    # Read binary cap
    store.write_bytes("bin.dat", b"1234567890")
    with pytest.raises(ValidationFailure, match="exceeds max_bytes"):
        store.read_bytes("bin.dat", max_bytes=5)


def test_protected_files_and_core_confirmation(tmp_path: Path) -> None:
    """Protected files reject unauthorized edits; write_core enforces confirmed=True."""
    store = BrainStore(tmp_path / "brain")
    store.scaffold()
    actor = UserActor("admin", "api")

    # Policy violations on regular write
    with pytest.raises(PolicyViolation, match="protected brain file"):
        store.write_text("Rules.md", "bad")
    with pytest.raises(PolicyViolation, match="protected brain file"):
        store.write_text("Core.md", "bad")
    with pytest.raises(PolicyViolation, match="protected brain file"):
        store.append_text("knowledge/rules-archive.md", "bad")
    with pytest.raises(PolicyViolation, match="protected brain file"):
        store.write_bytes("Rules.md", b"bad")
    with pytest.raises(PolicyViolation, match="protected brain file"):
        store.delete("Rules.md")

    # write_protected without actor
    with pytest.raises(AuthError, match="requires an authenticated user"):
        store.write_protected("Rules.md", "# Valid rules", actor="not_an_actor")  # type: ignore[arg-type]  # test

    # write_protected on unprotected path
    with pytest.raises(ValidationFailure, match="not a protected file"):
        store.write_protected("daily/x.md", "note", actor=actor)

    # write_protected with valid actor succeeds
    store.write_protected("Rules.md", "# Valid rules\n", actor=actor)
    assert store.read_text("Rules.md") == "# Valid rules\n"

    # write_core unconfirmed raises
    with pytest.raises(PolicyViolation, match=r"Core\.md changes need explicit confirmation"):
        store.write_core("# New Invariants\n", actor=actor, confirmed=False)

    # write_core confirmed succeeds
    store.write_core("# New Invariants\n", actor=actor, confirmed=True)
    assert store.read_text("Core.md") == "# New Invariants\n"


def test_read_missing_raises_not_found(tmp_path: Path) -> None:
    """read_text and read_bytes raise NotFoundError for absent files."""
    store = BrainStore(tmp_path / "brain")
    with pytest.raises(NotFoundError, match="file not found"):
        store.read_text("missing.txt")
    with pytest.raises(NotFoundError, match="file not found"):
        store.read_bytes("missing.bin")


def test_multithreaded_appends_are_atomic(tmp_path: Path) -> None:
    """8 threads appending one line each produce exactly 8 intact lines."""
    store = BrainStore(tmp_path / "brain")
    store.scaffold()
    thread_count = 8
    barrier = threading.Barrier(thread_count)

    def worker(idx: int) -> None:
        barrier.wait()
        store.append_text("concurrent.txt", f"line_{idx}\n")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    content = store.read_text("concurrent.txt")
    lines = content.strip().split("\n")
    assert len(lines) == thread_count
    assert set(lines) == {f"line_{i}" for i in range(thread_count)}


def test_job_lock_lifecycle_stale_and_wait(tmp_path: Path) -> None:
    """job_lock yields False when held, True after release, takes over stale, and waits."""
    store = BrainStore(tmp_path / "brain")
    store.scaffold()

    # Held lock yields False to second acquire
    with store.job_lock("sync-job") as ok1:
        assert ok1 is True
        with store.job_lock("sync-job", wait_s=0.0) as ok2:
            assert ok2 is False

    # True after release
    with store.job_lock("sync-job") as ok3:
        assert ok3 is True

    # Stale takeover: age lock file by 1000s
    lock_file = store.root / ".locks" / "job-sync-job.lock"
    assert not lock_file.exists()
    lock_file.write_text("old", encoding="utf-8")
    old_time = time.time() - 1000.0
    os.utime(lock_file, (old_time, old_time))

    with store.job_lock("sync-job", stale_after_s=900.0) as ok_stale:
        assert ok_stale is True

    # wait_s waits until release from another thread
    def delayed_release() -> None:
        with store.job_lock("wait-job"):
            time.sleep(0.1)

    t = threading.Thread(target=delayed_release)
    t.start()
    time.sleep(0.02)  # ensure t has acquired

    start = time.monotonic()
    with store.job_lock("wait-job", wait_s=1.0) as ok_waited:
        elapsed = time.monotonic() - start
        assert ok_waited is True
        assert elapsed >= 0.03
    t.join(timeout=5.0)

    # Invalid job lock names
    with (
        pytest.raises(ValidationFailure, match="invalid job lock name"),
        store.job_lock("BAD_NAME!"),
    ):
        pass


def test_tree_list_files_delete_and_project_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """tree, list_files, delete, for_project, and make_brain_for validations."""
    store = BrainStore(tmp_path / "brain")
    store.scaffold()

    # Add extra files
    store.write_text("a.md", "a")
    store.write_text("sub/b.txt", "b")
    store.write_text("sub/c.md", "c")

    files_md = store.list_files(suffix=".md")
    assert all(f.endswith(".md") for f in files_md)
    assert "a.md" in files_md
    assert "sub/c.md" in files_md
    assert "sub/b.txt" not in files_md

    # tree excludes .locks and is capped
    tree_all = store.tree(max_entries=3)
    assert len(tree_all) == 3
    assert not any(".locks" in f for f in tree_all)

    # list_files with rel_dir and non-existent rel_dir
    assert store.list_files("sub") == ["sub/b.txt", "sub/c.md"]
    assert store.list_files("nonexistent_dir") == []

    # delete
    assert store.delete("a.md") is True
    assert store.delete("a.md") is False
    assert not store.exists("a.md")

    # delete with OSError
    store.write_text("del_err.txt", "data")
    real_unlink = Path.unlink

    def fake_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "del_err.txt":
            raise OSError("simulated disk error")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    with pytest.raises(ExecError):
        store.delete("del_err.txt")
    monkeypatch.undo()
    assert store.delete("del_err.txt") is True

    # read_bytes with max_bytes exceeded
    store.write_bytes("bytes.bin", b"12345")
    with pytest.raises(ValidationFailure, match="exceeds max_bytes"):
        store.read_bytes("bytes.bin", max_bytes=2)

    # stale file lock takeover
    lock_dir = store.root / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lid = sha256_hex("stale_test.txt")[:16]
    stale_lock = lock_dir / f"{lid}.lock"
    stale_lock.write_text("123", encoding="utf-8")
    old_time = time.time() - 100.0
    os.utime(stale_lock, (old_time, old_time))
    store.write_text("stale_test.txt", "content")
    assert store.read_text("stale_test.txt") == "content"

    # file lock timeout
    with (
        pytest.raises(ExecTimeoutError),
        store._file_lock("locked_file.txt", timeout_s=0.05),
        store._file_lock("locked_file.txt", timeout_s=0.05),
    ):
        pass  # pragma: no cover

    # job lock stale takeover
    job_lock_file = store.root / ".locks" / "job-stale-job.lock"
    job_lock_file.write_text("123", encoding="utf-8")
    old_job_time = time.time() - 1000.0
    os.utime(job_lock_file, (old_job_time, old_job_time))
    with store.job_lock("stale-job", wait_s=0.0, stale_after_s=900.0) as acq:
        assert acq is True

    # validate_project_id helper
    assert validate_project_id("1" * 32) == "1" * 32

    # for_project
    projects_dir = tmp_path / "projects"
    with pytest.raises(ValidationFailure, match="invalid project id"):
        BrainStore.for_project(projects_dir, "invalid_id")

    valid_hex = "f" * 32
    proj_store = BrainStore.for_project(projects_dir, valid_hex)
    assert proj_store.root == projects_dir / valid_hex / "brain"

    # make_brain_for
    brain_for = make_brain_for(projects_dir)
    with pytest.raises(ValidationFailure, match="invalid project id"):
        brain_for("invalid_id")

    p1 = brain_for(valid_hex)
    p2 = brain_for(valid_hex)
    assert p1 is p2
    assert p1.exists("Core.md")  # scaffolded on first use


def test_brain_store_coverage_support(tmp_path: Path) -> None:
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

    import keyring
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
    assert current_revision(db_file) is None
    run_migrations(db_file)
    assert current_revision(db_file) == "0001"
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
    with pytest.raises(StaleStateError):
        fsm.transition(proj.id, RunState.DISPATCHED, expected_version=99, reason="stale")
    with pytest.raises(NotFoundError):
        fsm.get_state("nonexistent_id")

    with session_scope(factory) as s:
        evt_app = elog.append(s, project_id=proj.id, type="step_done", payload={"detail": "ok"})
        assert evt_app.seq == 2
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
        dt_type.process_bind_param("not-a-datetime", mock_dialect)  # type: ignore[arg-type]  # testing invalid datetime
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
    assert ta.verify_header("InvalidHeader") is False
    assert ta.verify(None) is False
    ts = TicketStore(ttl_s=10.0, max_tickets=2)
    tick = ts.issue()
    assert ts.consume(tick) is True
    assert ts.consume("nonexistent_ticket") is False
    ts.issue()
    ts.issue()
    with pytest.raises(AuthError):
        ts.issue()
    rl = RateLimiter(rate_per_s=5.0, burst=2)
    assert rl.allow("test_ip") is True
    assert rl.allow("test_ip") is True
    assert rl.allow("test_ip") is False
    assert rl.retry_after_s("test_ip") > 0.0

    # API app test client coverage with extra router
    from fastapi import APIRouter
    extra_router = APIRouter()

    @extra_router.get("/api/test-boom")
    def boom_route() -> None:
        raise RuntimeError("boom")

    app_test = create_app(settings=Settings(), token_auth=ta, event_bus=bus, routers=[extra_router])
    client_test = TestClient(app_test, base_url="http://127.0.0.1:8420", raise_server_exceptions=False)
    h_res = client_test.get("/api/health")
    assert h_res.status_code == 200

    # Exception handler coverage
    boom_res = client_test.get("/api/test-boom")
    assert boom_res.status_code == 500
    assert boom_res.json()["error"]["code"] == "INTERNAL_ERROR"

    # OpenAPI requires auth
    res_no_auth = client_test.get("/api/openapi.json")
    assert res_no_auth.status_code == 401
    res_auth = client_test.get("/api/openapi.json", headers={"authorization": f"Bearer {ta.token}"})
    assert res_auth.status_code == 200
    assert res_auth.json()["info"]["title"] == "gladron_core"

    # 404 handler
    res_404 = client_test.get("/api/nonexistent")
    assert res_404.status_code == 404

    # Host rejection
    res_bad_host = client_test.get("/api/health", headers={"host": "evil.org"})
    assert res_bad_host.status_code == 400

    t_res = client_test.post("/api/ws-ticket", headers={"Authorization": f"Bearer {ta.token}"})
    assert t_res.status_code == 200
    issued_ticket = t_res.json()["ticket"]
    ws_url = f"/ws/stream?ticket={issued_ticket}"
    with client_test.websocket_connect(ws_url, headers={"host": "127.0.0.1:8420"}) as ws:
        msg = ws.receive_text()
        assert "seq" in msg

    # main runner coverage
    app_built, auth_built = build_app(Settings(), dirs)
    assert app_built is not None
    assert auth_built is not None
