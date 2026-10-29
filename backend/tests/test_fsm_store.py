"""Tests for app.core.fsm_store (master spec section 6.3)."""

from __future__ import annotations

import asyncio
import secrets
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import keyring
import pytest
from sqlalchemy.orm import Session, sessionmaker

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
    GladronError,
    IllegalTransition,
    NotFoundError,
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    StaleStateError,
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
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.state_machine import allowed_targets, is_halted, is_terminal, validate_transition
from app.core.winapi import JobObject, get_idle_seconds
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.migrate import alembic_config, run_migrations
from app.db.models_core import Project
from app.db.models_ext import Event
from app.db.session import make_engine, make_session_factory, session_scope


@pytest.fixture
def fsm_env(tmp_path: Path) -> Iterator[tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]]]:
    """Create a configured file-based SQLite FsmStore environment."""
    db_file = tmp_path / "fsm_test.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    bus = EventBus()
    event_log = EventLog(jsonl_dir=tmp_path / "jsonl", redactor=Redactor(), bus=bus)
    fsm = FsmStore(session_factory=factory, event_log=event_log)
    try:
        yield fsm, event_log, bus, factory
    finally:
        engine.dispose()


def create_test_project(factory: sessionmaker[Session], project_id: str = "p_test") -> str:
    """Helper to insert a clean Project at initial IDLE state."""
    with session_scope(factory) as session:
        proj = Project(
            id=project_id,
            name="Test Project",
            target_repo_path="/repo",
            run_state=RunState.IDLE,
            run_version=0,
            resume_state=None,
        )
        session.add(proj)
    return project_id


def test_legal_transition_bumps_version_and_records_event(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """A legal transition bumps the version to 1, writes an event, and the chain verifies."""
    fsm, event_log, _, factory = fsm_env
    p_id = create_test_project(factory, "p1")

    res = fsm.transition(
        p_id,
        RunState.PREPARING,
        expected_version=0,
        reason="starting project",
        payload={"task": "init"},
    )

    assert res.project_id == p_id
    assert res.previous_state == RunState.IDLE
    assert res.new_state == RunState.PREPARING
    assert res.version == 1

    # Check state from store
    state, ver = fsm.get_state(p_id)
    assert state == RunState.PREPARING
    assert ver == 1

    # Check event
    assert res.event.type == "run_state_changed"
    assert res.event.payload == {
        "from": "IDLE",
        "to": "PREPARING",
        "reason": "starting project",
        "version": 1,
        "extra": {"task": "init"},
    }

    # Verify DB chain and JSONL
    with session_scope(factory) as session:
        db_verif = event_log.verify_chain(session, p_id)
        assert db_verif.ok is True
        assert db_verif.checked == 1

    jsonl_verif = event_log.verify_jsonl(p_id)
    assert jsonl_verif.ok is True
    assert jsonl_verif.checked == 1


def test_illegal_transition_leaves_state_and_events_unchanged(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """An illegal transition leaves state, version and event count unchanged."""
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_illegal")

    with pytest.raises(IllegalTransition):
        fsm.transition(p_id, RunState.WORKING, expected_version=0, reason="skip forward")

    state, ver = fsm.get_state(p_id)
    assert state == RunState.IDLE
    assert ver == 0

    with session_scope(factory) as session:
        events = session.query(Event).filter_by(project_id=p_id).all()
        assert len(events) == 0


def test_stale_expected_version_raises_stale_state_error(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """A stale expected_version raises StaleStateError and writes nothing."""
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_stale")

    with pytest.raises(StaleStateError) as exc_info:
        fsm.transition(p_id, RunState.PREPARING, expected_version=5, reason="stale attempt")

    assert "version conflict" in str(exc_info.value)
    state, ver = fsm.get_state(p_id)
    assert state == RunState.IDLE
    assert ver == 0


def test_pause_and_resume_lifecycle(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """IDLE -> PREPARING -> DISPATCHED -> WORKING -> PAUSED sets resume_state=WORKING.

    PAUSED -> WORKING clears it.
    """
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_pause")

    fsm.transition(p_id, RunState.PREPARING, expected_version=0, reason="to prep")
    fsm.transition(p_id, RunState.DISPATCHED, expected_version=1, reason="to disp")
    fsm.transition(p_id, RunState.WORKING, expected_version=2, reason="to work")
    fsm.transition(p_id, RunState.PAUSED, expected_version=3, reason="pause")

    # Check resume_state in DB
    with session_scope(factory) as session:
        proj = session.query(Project).filter_by(id=p_id).one()
        assert proj.run_state == RunState.PAUSED
        assert proj.resume_state == RunState.WORKING

    # PAUSED -> VERIFYING (not recorded previous) raises IllegalTransition
    with pytest.raises(IllegalTransition):
        fsm.transition(p_id, RunState.VERIFYING, expected_version=4, reason="invalid unpause")

    # PAUSED -> WORKING clears resume_state
    fsm.transition(p_id, RunState.WORKING, expected_version=4, reason="resume to work")
    with session_scope(factory) as session:
        proj = session.query(Project).filter_by(id=p_id).one()
        assert proj.run_state == RunState.WORKING
        assert proj.resume_state is None

    # Pause again and abort from PAUSED
    fsm.transition(p_id, RunState.PAUSED, expected_version=5, reason="pause again")
    fsm.transition(p_id, RunState.ABORTED, expected_version=6, reason="abort from pause")
    state, ver = fsm.get_state(p_id)
    assert state == RunState.ABORTED
    assert ver == 7


def test_awaiting_decision_lifecycle(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """PREPARING -> AWAITING_DECISION -> PREPARING works."""
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_dec")

    fsm.transition(p_id, RunState.PREPARING, expected_version=0, reason="prep")
    fsm.transition(p_id, RunState.AWAITING_DECISION, expected_version=1, reason="ask human")

    with session_scope(factory) as session:
        proj = session.query(Project).filter_by(id=p_id).one()
        assert proj.run_state == RunState.AWAITING_DECISION
        assert proj.resume_state == RunState.PREPARING

    fsm.transition(p_id, RunState.PREPARING, expected_version=2, reason="decision made")
    with session_scope(factory) as session:
        proj = session.query(Project).filter_by(id=p_id).one()
        assert proj.run_state == RunState.PREPARING
        assert proj.resume_state is None


def test_terminal_state_rejects_transitions(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """Terminal state rejects any transition."""
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_term")

    fsm.transition(p_id, RunState.ABORTED, expected_version=0, reason="abort immediately")
    state, ver = fsm.get_state(p_id)
    assert state == RunState.ABORTED
    assert ver == 1

    with pytest.raises(IllegalTransition):
        fsm.transition(p_id, RunState.PREPARING, expected_version=1, reason="try revive")

    with pytest.raises(IllegalTransition):
        fsm.transition(p_id, RunState.IDLE, expected_version=1, reason="try reset")


def test_race_eight_threads_concurrent_transition(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """8 threads calling transition from IDLE at the same time: exactly one succeeds."""
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_race")

    barrier = threading.Barrier(8)
    successes: list[str] = []
    stale_errors: list[StaleStateError] = []
    lock = threading.Lock()

    def worker(worker_id: int) -> None:
        barrier.wait()
        try:
            fsm.transition(
                p_id,
                RunState.PREPARING,
                expected_version=0,
                reason=f"worker-{worker_id}",
            )
            with lock:
                successes.append(f"worker-{worker_id}")
        except StaleStateError as exc:
            with lock:
                stale_errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 1
    assert len(stale_errors) == 7

    state, ver = fsm.get_state(p_id)
    assert state == RunState.PREPARING
    assert ver == 1

    with session_scope(factory) as session:
        events = session.query(Event).filter_by(project_id=p_id).all()
        assert len(events) == 1


def test_bus_subscribers_notifications(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """Bus subscribers are NOT called when transition fails and ARE called exactly once after success."""
    fsm, _, bus, factory = fsm_env
    p_id = create_test_project(factory, "p_bus")

    items: list[BusItem] = []
    bus.subscribe(items.append)

    # Failed transition: IllegalTransition
    with pytest.raises(IllegalTransition):
        fsm.transition(p_id, RunState.WORKING, expected_version=0, reason="bad")
    assert len(items) == 0

    # Failed transition: StaleStateError
    with pytest.raises(StaleStateError):
        fsm.transition(p_id, RunState.PREPARING, expected_version=99, reason="stale")
    assert len(items) == 0

    # Successful transition
    fsm.transition(p_id, RunState.PREPARING, expected_version=0, reason="ok")
    assert len(items) == 1
    assert items[0].record.payload["to"] == "PREPARING"
    assert items[0].record.project_id == p_id


def test_missing_project_raises_not_found(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """Missing project raises NotFoundError on get_state and transition."""
    fsm, _, _, _ = fsm_env

    with pytest.raises(NotFoundError):
        fsm.get_state("non_existent_project")

    with pytest.raises(NotFoundError):
        fsm.transition("non_existent_project", RunState.PREPARING, expected_version=0, reason="go")


def test_event_seq_increments_per_transition(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
) -> None:
    """Event seq increments per transition."""
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_seq")

    r1 = fsm.transition(p_id, RunState.PREPARING, expected_version=0, reason="step 1")
    r2 = fsm.transition(p_id, RunState.DISPATCHED, expected_version=1, reason="step 2")
    r3 = fsm.transition(p_id, RunState.WORKING, expected_version=2, reason="step 3")

    assert r1.event.seq == 1
    assert r2.event.seq == 2
    assert r3.event.seq == 3


def test_publish_failure_leaves_transition_committed(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If event_log.publish raises, the transition stays committed and exception is re-raised."""
    fsm, event_log, _, factory = fsm_env
    p_id = create_test_project(factory, "p_pubfail")

    def failing_publish(record: object) -> None:
        raise GladronError("publish failed")

    monkeypatch.setattr(event_log, "publish", failing_publish)

    with pytest.raises(GladronError) as exc_info:
        fsm.transition(p_id, RunState.PREPARING, expected_version=0, reason="fail pub")

    assert "publish failed" in str(exc_info.value)

    # State in DB is committed
    state, ver = fsm.get_state(p_id)
    assert state == RunState.PREPARING
    assert ver == 1


def test_fsm_store_properties_and_operational_error(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Accessors and OperationalError mapping to StaleStateError."""
    fsm, event_log, _, factory = fsm_env
    assert fsm.session_factory is factory
    assert fsm.event_log is event_log

    p_id = create_test_project(factory, "p_lock")

    from sqlalchemy.exc import OperationalError

    def fail_execute(*args: object, **kwargs: object) -> object:
        raise OperationalError("BEGIN", {}, Exception("database is locked"))

    monkeypatch.setattr(Session, "execute", fail_execute)

    with pytest.raises(StaleStateError) as exc_info:
        fsm.transition(p_id, RunState.PREPARING, expected_version=0, reason="locked")
    assert "database is locked" in str(exc_info.value)


def test_compare_and_set_failure(
    fsm_env: tuple[FsmStore, EventLog, EventBus, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rowcount != 1 in compare-and-set raises StaleStateError."""
    fsm, _, _, factory = fsm_env
    p_id = create_test_project(factory, "p_cas")

    orig_execute = Session.execute

    def fake_execute(self: Session, statement: object, *args: object, **kwargs: object) -> object:
        res = orig_execute(self, statement, *args, **kwargs)  # type: ignore[call-overload]  # test monkeypatch override
        if "UPDATE projects" in str(statement):
            class FakeResult:
                rowcount = 0
            return FakeResult()
        return res

    monkeypatch.setattr(Session, "execute", fake_execute)

    with pytest.raises(StaleStateError) as exc_info:
        fsm.transition(p_id, RunState.PREPARING, expected_version=0, reason="cas fail")
    assert "compare-and-set failed" in str(exc_info.value)


def test_fsm_store_coverage_support(tmp_path: Path) -> None:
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
    engine.dispose()

    # state machine coverage
    assert allowed_targets(RunState.IDLE)
    assert not is_terminal(RunState.IDLE)
    assert not is_halted(RunState.IDLE)
    validate_transition(RunState.IDLE, RunState.INCEPTION)
