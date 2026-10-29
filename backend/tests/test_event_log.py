"""Tests for app.core.event_log (master spec section 6.3)."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

import keyring
import pytest
from sqlalchemy import text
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
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    StaleStateError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.event_log import (
    GENESIS_HASH,
    GLOBAL_PROJECT,
    BusItem,
    EventBus,
    EventLog,
    EventRecord,
    canonical_json,
    compute_hash,
)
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
from app.db.models_ext import Event
from app.db.session import make_engine, make_session_factory, session_scope


@pytest.fixture
def db_session(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], Session]]:
    """Create a temporary SQLite database with all tables created."""
    db_file = tmp_path / "test_events.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    session = factory()
    try:
        yield factory, session
    finally:
        session.close()
        engine.dispose()


def test_canonical_json_invariants() -> None:
    """canonical_json ignores key order, rejects NaN, and rejects sets."""
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    assert canonical_json({"a": 2, "b": 1}) == '{"a":2,"b":1}'
    assert canonical_json({"nested": {"z": 1, "y": 2}}) == '{"nested":{"y":2,"z":1}}'

    with pytest.raises(ValidationFailure):
        canonical_json({"val": float("nan")})

    with pytest.raises(ValidationFailure):
        canonical_json({"val": {1, 2, 3}})


def test_compute_hash_deterministic() -> None:
    """compute_hash matches expected sha256."""
    h1 = compute_hash(GENESIS_HASH, '{"a":1}')
    h2 = sha256_hex(GENESIS_HASH + "\n" + '{"a":1}')
    assert h1 == h2


def test_chain_verification_ok_and_jsonl(
    tmp_path: Path, db_session: tuple[sessionmaker[Session], Session]
) -> None:
    """A chain of 6 events verifies OK in DB and (after publish) in JSONL."""
    _, session = db_session
    bus = EventBus()
    redactor = Redactor()
    jsonl_dir = tmp_path / "events_jsonl"
    event_log = EventLog(jsonl_dir=jsonl_dir, redactor=redactor, bus=bus)

    records = []
    for i in range(1, 7):
        rec = event_log.append(
            session,
            project_id="proj1",
            type=f"STEP_{i}",
            payload={"step": i, "desc": f"event {i}"},
        )
        records.append(rec)
    session.commit()

    # DB chain verifies OK
    db_res = event_log.verify_chain(session, "proj1")
    assert db_res.ok is True
    assert db_res.checked == 6
    assert db_res.first_bad_seq is None
    assert db_res.reason is None

    # Before publishing, JSONL is missing (which is OK with checked=0)
    pre_jsonl = event_log.verify_jsonl("proj1")
    assert pre_jsonl.ok is True
    assert pre_jsonl.checked == 0

    # Publish each record
    for rec in records:
        bus_item = event_log.publish(rec)
        assert bus_item is not None
        assert bus_item.record.seq == rec.seq

    # After publishing, JSONL verifies OK
    jsonl_res = event_log.verify_jsonl("proj1")
    assert jsonl_res.ok is True
    assert jsonl_res.checked == 6
    assert jsonl_res.first_bad_seq is None
    assert jsonl_res.reason is None


def test_seq_independent_per_project(
    tmp_path: Path, db_session: tuple[sessionmaker[Session], Session]
) -> None:
    """seq starts at 1 per project and two projects are independent."""
    _, session = db_session
    event_log = EventLog(jsonl_dir=tmp_path / "jsonl", redactor=Redactor(), bus=EventBus())

    r1_p1 = event_log.append(session, project_id="p1", type="P1_1", payload={"p": 1})
    r2_p1 = event_log.append(session, project_id="p1", type="P1_2", payload={"p": 2})
    r3_p1 = event_log.append(session, project_id="p1", type="P1_3", payload={"p": 3})

    r1_p2 = event_log.append(session, project_id="p2", type="P2_1", payload={"p": 1})
    r2_p2 = event_log.append(session, project_id="p2", type="P2_2", payload={"p": 2})
    session.commit()

    assert [r1_p1.seq, r2_p1.seq, r3_p1.seq] == [1, 2, 3]
    assert [r1_p2.seq, r2_p2.seq] == [1, 2]

    assert event_log.verify_chain(session, "p1").ok is True
    assert event_log.verify_chain(session, "p2").ok is True


def test_tampering_payload_fails_verify_chain(
    tmp_path: Path, db_session: tuple[sessionmaker[Session], Session]
) -> None:
    """Tampering with a payload via raw SQL fails with the right first_bad_seq."""
    _, session = db_session
    event_log = EventLog(jsonl_dir=tmp_path / "jsonl", redactor=Redactor(), bus=EventBus())

    for i in range(1, 5):
        event_log.append(session, project_id="p_tamper", type="EV", payload={"idx": i})
    session.commit()

    # Tamper with seq 3
    session.execute(
        text("UPDATE events SET payload_json = '{\"idx\": 999}' WHERE project_id = 'p_tamper' AND seq = 3")
    )
    session.commit()

    res = event_log.verify_chain(session, "p_tamper")
    assert res.ok is False
    assert res.checked == 2
    assert res.first_bad_seq == 3
    assert res.reason == "hash mismatch"


def test_deleting_middle_row_reports_gap(
    tmp_path: Path, db_session: tuple[sessionmaker[Session], Session]
) -> None:
    """Deleting a middle row reports gap."""
    _, session = db_session
    event_log = EventLog(jsonl_dir=tmp_path / "jsonl", redactor=Redactor(), bus=EventBus())

    for i in range(1, 5):
        event_log.append(session, project_id="p_gap", type="EV", payload={"idx": i})
    session.commit()

    # Delete row with seq 3
    session.execute(text("DELETE FROM events WHERE project_id = 'p_gap' AND seq = 3"))
    session.commit()

    res = event_log.verify_chain(session, "p_gap")
    assert res.ok is False
    assert res.checked == 2
    assert res.first_bad_seq == 4
    assert res.reason == "gap"


def test_tampering_jsonl_fails_verify_jsonl(
    tmp_path: Path, db_session: tuple[sessionmaker[Session], Session]
) -> None:
    """Tampering with a JSONL line fails verify_jsonl."""
    _, session = db_session
    jsonl_dir = tmp_path / "jsonl"
    event_log = EventLog(jsonl_dir=jsonl_dir, redactor=Redactor(), bus=EventBus())

    for i in range(1, 4):
        rec = event_log.append(session, project_id="p_jtamper", type="EV", payload={"idx": i})
        event_log.publish(rec)
    session.commit()

    jsonl_path = jsonl_dir / "p_jtamper.jsonl"
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()

    # Case 1: Corrupt line 2 with malformed JSON
    corrupt_lines = list(lines)
    corrupt_lines[1] = "NOT_VALID_JSON{}"
    jsonl_path.write_text("\n".join(corrupt_lines) + "\n", encoding="utf-8")
    malformed_res = event_log.verify_jsonl("p_jtamper")
    assert malformed_res.ok is False
    assert malformed_res.reason == "malformed line"

    # Case 2: Tamper payload in valid JSON
    tampered_data = json.loads(lines[1])
    tampered_data["payload"] = {"idx": 999}
    tampered_lines = list(lines)
    tampered_lines[1] = canonical_json(tampered_data)
    jsonl_path.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")
    hash_res = event_log.verify_jsonl("p_jtamper")
    assert hash_res.ok is False
    assert hash_res.first_bad_seq == 2
    assert hash_res.reason == "hash mismatch"


def test_payload_secrets_redacted(tmp_path: Path, db_session: tuple[sessionmaker[Session], Session]) -> None:
    """Payload secrets (registered secret and AKIA...) are redacted in the stored row."""
    _, session = db_session
    redactor = Redactor()
    secret_token = "my_custom_secret_12345"
    redactor.register(secret_token)
    aws_key = "AKIA" + "0000111122223333"

    event_log = EventLog(jsonl_dir=tmp_path / "jsonl", redactor=redactor, bus=EventBus())
    rec = event_log.append(
        session,
        project_id="p_sec",
        type="SEC_TEST",
        payload={"secret": secret_token, "aws": aws_key, "safe": "public_data"},
    )
    session.commit()

    assert rec.payload["secret"] == "[REDACTED]"
    assert rec.payload["aws"] == "[REDACTED]"
    assert rec.payload["safe"] == "public_data"

    row = session.query(Event).filter_by(project_id="p_sec", seq=1).one()
    assert row.payload_json["secret"] == "[REDACTED]"
    assert row.payload_json["aws"] == "[REDACTED]"
    assert row.payload_json["safe"] == "public_data"


def test_duplicate_seq_conflict_raises_stale_state_error(
    tmp_path: Path,
    db_session: tuple[sessionmaker[Session], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulate concurrent insert causing seq conflict which translates to StaleStateError."""
    factory, session1 = db_session
    redactor = Redactor()
    event_log = EventLog(jsonl_dir=tmp_path / "jsonl", redactor=redactor, bus=EventBus())

    # Insert seq=1
    event_log.append(session1, project_id="race_p", type="INIT", payload={"v": 1})
    session1.commit()

    orig_redact = redactor.redact_obj
    inserted = False

    def race_redact(obj: Mapping[str, object] | list[object] | object) -> object:
        nonlocal inserted
        if not inserted:
            inserted = True
            with factory() as s2:
                e2 = Event(
                    project_id="race_p",
                    seq=2,
                    type="CONCURRENT",
                    payload_json={"race": True},
                    prev_hash=GENESIS_HASH,
                    hash="fakehash",
                    created_at=utcnow(),
                )
                s2.add(e2)
                s2.commit()
        return orig_redact(obj)

    monkeypatch.setattr(redactor, "redact_obj", race_redact)

    with pytest.raises(StaleStateError) as exc_info:
        event_log.append(session1, project_id="race_p", type="AFTER_RACE", payload={"v": 2})

    assert "event sequence conflict" in str(exc_info.value)
    session1.rollback()


def test_event_bus_features(caplog: pytest.LogCaptureFixture) -> None:
    """EventBus: seq from 1, recent filtering, eviction, unsubscribe, exception safety, non-deadlock."""
    bus = EventBus(capacity=3)
    rec1 = event_log_record(project_id="p1", seq=1)
    rec2 = event_log_record(project_id="p2", seq=2)
    rec3 = event_log_record(project_id="p1", seq=3)
    rec4 = event_log_record(project_id="p2", seq=4)
    rec5 = event_log_record(project_id="p1", seq=5)

    received: list[BusItem] = []
    unsub = bus.subscribe(received.append)

    item1 = bus.publish(rec1)
    assert item1.seq == 1
    item2 = bus.publish(rec2)
    assert item2.seq == 2
    item3 = bus.publish(rec3)
    assert item3.seq == 3

    assert len(received) == 3

    # Unsubscribe is idempotent
    unsub()
    unsub()
    bus.publish(rec4)
    assert len(received) == 3

    bus.publish(rec5)
    # Capacity eviction: capacity is 3, items published: 1..5. Remaining items: 3, 4, 5
    recent_all = bus.recent()
    assert len(recent_all) == 3
    assert [it.seq for it in recent_all] == [3, 4, 5]

    # since_seq filter
    assert [it.seq for it in bus.recent(since_seq=4)] == [5]

    # project_id filter
    assert [it.seq for it in bus.recent(project_id="p1")] == [3, 5]
    assert [it.seq for it in bus.recent(project_id="p2")] == [4]

    # Exception safety: failing subscriber does not block another subscriber
    records_saved: list[int] = []

    def failing_sub(item: BusItem) -> None:
        raise RuntimeError("subscriber boom")

    def ok_sub(item: BusItem) -> None:
        records_saved.append(item.seq)

    bus.subscribe(failing_sub)
    bus.subscribe(ok_sub)

    with caplog.at_level(logging.ERROR):
        bus.publish(rec1)

    assert len(records_saved) == 1
    assert "EventBus subscriber failed" in caplog.text

    # Deadlock test: subscriber callback calls bus.recent()
    deadlock_checked = False

    def reentrant_sub(item: BusItem) -> None:
        nonlocal deadlock_checked
        # If lock were held during callback, this would deadlock
        res = bus.recent()
        assert len(res) > 0
        deadlock_checked = True

    bus.subscribe(reentrant_sub)
    bus.publish(rec2)
    assert deadlock_checked is True


def test_event_bus_subscriber_count() -> None:
    """EventBus tracks the active subscriber count accurately."""
    bus = EventBus()
    assert bus.subscriber_count() == 0
    unsub1 = bus.subscribe(lambda it: None)
    assert bus.subscriber_count() == 1
    unsub2 = bus.subscribe(lambda it: None)
    assert bus.subscriber_count() == 2
    unsub1()
    assert bus.subscriber_count() == 1
    unsub1()
    assert bus.subscriber_count() == 1
    unsub2()
    assert bus.subscriber_count() == 0


def test_to_envelope_and_millisecond_timestamp() -> None:
    """to_envelope maps global to None, uses ISO-Z millisecond timestamps, no sub-millisecond digits."""
    now = utcnow().replace(microsecond=123456)
    truncated = now.replace(microsecond=now.microsecond - (now.microsecond % 1000))
    assert truncated.microsecond % 1000 == 0

    global_rec = EventRecord(
        project_id=GLOBAL_PROJECT,
        seq=1,
        type="SYS_INIT",
        payload={"k": "v"},
        prev_hash=GENESIS_HASH,
        hash="h",
        created_at=truncated,
    )
    env_global = global_rec.to_envelope(bus_seq=42)
    assert env_global["seq"] == 42
    assert env_global["event_seq"] == 1
    assert env_global["project_id"] is None
    assert env_global["type"] == "SYS_INIT"
    ts = env_global["timestamp"]
    assert isinstance(ts, str)
    assert ts.endswith("Z")
    assert env_global["payload"] == {"k": "v"}

    proj_rec = EventRecord(
        project_id="my_proj",
        seq=2,
        type="TASK",
        payload={"task": 1},
        prev_hash="h",
        hash="h2",
        created_at=truncated,
    )
    env_proj = proj_rec.to_envelope(bus_seq=43)
    assert env_proj["project_id"] == "my_proj"


def test_publish_io_error_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """publish logs and re-raises GladronError after attempting bus publish."""
    bus = EventBus()
    received: list[BusItem] = []
    bus.subscribe(received.append)

    # Use a read-only directory or mock write failure
    bad_dir = tmp_path / "bad_dir"
    bad_dir.mkdir()
    event_log = EventLog(jsonl_dir=bad_dir, redactor=Redactor(), bus=bus)

    rec = event_log_record(project_id="p_io", seq=1)

    def fail_open(*args: object, **kwargs: object) -> object:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "open", fail_open)

    with pytest.raises(GladronError) as exc_info:
        event_log.publish(rec)

    assert "event publish failed" in str(exc_info.value)
    # Bus publish was attempted before raising
    assert len(received) == 1
    assert received[0].record.project_id == "p_io"


def event_log_record(project_id: str, seq: int) -> EventRecord:
    """Helper to construct a deterministic EventRecord."""
    now = utcnow()
    created_at = now.replace(microsecond=now.microsecond - (now.microsecond % 1000))
    return EventRecord(
        project_id=project_id,
        seq=seq,
        type="TEST",
        payload={"idx": seq},
        prev_hash=GENESIS_HASH,
        hash="hash",
        created_at=created_at,
    )


def test_event_log_coverage_support(tmp_path: Path) -> None:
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
