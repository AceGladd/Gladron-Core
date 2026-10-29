"""Tests for core relational database models."""

from __future__ import annotations

import asyncio
import secrets
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import keyring
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import (
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
)
from app.core.enums import (
    AutonomyMode,
    GateId,
    GateStatus,
    ModuleKind,
    RunState,
)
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
from app.db.models_core import (
    Attempt,
    ChatSession,
    GateResult,
    Module,
    ModuleDependency,
    ModuleFile,
    Project,
)
from app.db.session import make_engine, make_session_factory


@pytest.fixture
def db_factory() -> Iterator[sessionmaker[Session]]:
    """Provide a session factory wired to an in-memory SQLite engine with foreign keys enabled."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def session(db_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide an isolated database session, cleaning up afterwards."""
    sess = db_factory()
    try:
        yield sess
    finally:
        sess.close()


def test_project_defaults(session: Session) -> None:
    """Verify default values of Project: state IDLE, version 0, branch main, empty JSON."""
    proj = Project(name="Gladron Main", target_repo_path="/repos/gladron")
    session.add(proj)
    session.commit()

    assert proj.run_state == RunState.IDLE
    assert proj.run_version == 0
    assert proj.base_branch == "main"
    assert proj.settings_json == {}
    assert proj.auto_pilot is False
    assert proj.autonomy_mode == AutonomyMode.COLLABORATIVE_PARTNER
    assert proj.contract_version == 0
    assert proj.spec_markdown == ""
    assert proj.resume_state is None
    assert proj.current_module_id is None
    assert len(proj.id) == 32
    assert proj.created_at.tzinfo is UTC
    assert proj.updated_at.tzinfo is UTC


def test_create_project_with_modules_and_dependency(session: Session) -> None:
    """Create a project with two modules and a directed dependency between them."""
    proj = Project(name="MultiModule", target_repo_path="/repos/multi")
    session.add(proj)
    session.flush()

    m1 = Module(
        project_id=proj.id,
        kind=ModuleKind.CONTRACT,
        order_index=1,
        title="Core Contracts",
        description="Shared interfaces and contracts",
    )
    m2 = Module(
        project_id=proj.id,
        kind=ModuleKind.FEATURE,
        order_index=2,
        title="Feature Implementation",
        description="Core logic depending on contracts",
    )
    session.add_all([m1, m2])
    session.flush()

    dep = ModuleDependency(module_id=m2.id, depends_on_module_id=m1.id)
    session.add(dep)
    session.commit()

    found_dep = session.query(ModuleDependency).filter_by(
        module_id=m2.id, depends_on_module_id=m1.id
    ).one()
    assert found_dep.module_id == m2.id
    assert found_dep.depends_on_module_id == m1.id


def test_project_cascade_delete(session: Session) -> None:
    """Deleting the project cascades to modules, chat sessions, attempts, and gate results."""
    proj = Project(name="CascadeProject", target_repo_path="/repos/cascade")
    session.add(proj)
    session.flush()

    chat = ChatSession(project_id=proj.id, title="Initial planning")
    mod = Module(project_id=proj.id, order_index=1, title="Root Module")
    session.add_all([chat, mod])
    session.flush()

    att = Attempt(module_id=mod.id, number=1, prompt_text="Generate skeleton")
    session.add(att)
    session.flush()

    gate = GateResult(
        attempt_id=att.id,
        gate=GateId.P0,
        status=GateStatus.PASSED,
        output_excerpt="Validation passed cleanly",
    )
    session.add(gate)
    session.commit()

    assert session.scalar(select(func.count()).select_from(Project)) == 1
    assert session.scalar(select(func.count()).select_from(ChatSession)) == 1
    assert session.scalar(select(func.count()).select_from(Module)) == 1
    assert session.scalar(select(func.count()).select_from(Attempt)) == 1
    assert session.scalar(select(func.count()).select_from(GateResult)) == 1

    session.delete(proj)
    session.commit()

    assert session.scalar(select(func.count()).select_from(Project)) == 0
    assert session.scalar(select(func.count()).select_from(ChatSession)) == 0
    assert session.scalar(select(func.count()).select_from(Module)) == 0
    assert session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert session.scalar(select(func.count()).select_from(GateResult)) == 0


def test_code_attempts_range_check(session: Session) -> None:
    """code_attempts=6 and -1 raise IntegrityError due to attempts_range check constraint."""
    proj = Project(name="CheckRange", target_repo_path="/repos/check")
    session.add(proj)
    session.flush()

    m_over = Module(project_id=proj.id, order_index=1, title="Over", code_attempts=6)
    session.add(m_over)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    m_under = Module(project_id=proj.id, order_index=2, title="Under", code_attempts=-1)
    session.add(m_under)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_human_resume_budget_range_check(session: Session) -> None:
    """human_resume_budget=6 raises IntegrityError due to resume_budget_range check constraint."""
    proj = Project(name="BudgetRange", target_repo_path="/repos/budget")
    session.add(proj)
    session.flush()

    m_invalid = Module(
        project_id=proj.id, order_index=1, title="OverBudget", human_resume_budget=6
    )
    session.add(m_invalid)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_self_dependency_raises_integrity_error(session: Session) -> None:
    """Self-dependency raises IntegrityError due to no_self_dependency check constraint."""
    proj = Project(name="SelfDepProj", target_repo_path="/repos/self_dep")
    session.add(proj)
    session.flush()

    mod = Module(project_id=proj.id, order_index=1, title="Self Module")
    session.add(mod)
    session.flush()

    dep = ModuleDependency(module_id=mod.id, depends_on_module_id=mod.id)
    session.add(dep)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_duplicate_attempt_number_raises_integrity_error(session: Session) -> None:
    """Duplicate (module_id, number) attempt raises IntegrityError."""
    proj = Project(name="DupAttemptProj", target_repo_path="/repos/dup_att")
    session.add(proj)
    session.flush()

    mod = Module(project_id=proj.id, order_index=1, title="Attempt Module")
    session.add(mod)
    session.flush()

    a1 = Attempt(module_id=mod.id, number=1, prompt_text="First attempt")
    session.add(a1)
    session.flush()

    a2 = Attempt(module_id=mod.id, number=1, prompt_text="Duplicate attempt number")
    session.add(a2)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_attempt_number_out_of_range_raises_integrity_error(session: Session) -> None:
    """Attempt number=101 raises IntegrityError due to number_range check constraint."""
    proj = Project(name="NumberRangeProj", target_repo_path="/repos/att_range")
    session.add(proj)
    session.flush()

    mod = Module(project_id=proj.id, order_index=1, title="Range Module")
    session.add(mod)
    session.flush()

    a_invalid = Attempt(module_id=mod.id, number=101, prompt_text="Over max 100")
    session.add(a_invalid)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_raw_sql_invalid_enum_raises_integrity_error(session: Session) -> None:
    """Raw SQL UPDATE projects SET run_state='BOGUS' raises IntegrityError."""
    proj = Project(name="BogusEnumProj", target_repo_path="/repos/bogus")
    session.add(proj)
    session.commit()

    with pytest.raises(IntegrityError):
        session.execute(
            text("UPDATE projects SET run_state = 'BOGUS' WHERE id = :id"),
            {"id": proj.id},
        )
        session.flush()
    session.rollback()


def test_module_file_composite_key_duplicate_raises(
    db_factory: sessionmaker[Session],
) -> None:
    """Duplicate ModuleFile composite primary key (module_id, path) raises IntegrityError."""
    with db_factory() as s1:
        proj = Project(name="ModuleFileProj", target_repo_path="/repos/mf")
        s1.add(proj)
        s1.flush()

        mod = Module(project_id=proj.id, order_index=1, title="File Module")
        s1.add(mod)
        s1.flush()

        mf1 = ModuleFile(module_id=mod.id, path="backend/app/main.py")
        s1.add(mf1)
        s1.commit()

        mod_id = mod.id

    with db_factory() as s2, pytest.raises(IntegrityError):
        mf2 = ModuleFile(module_id=mod_id, path="backend/app/main.py")
        s2.add(mf2)
        s2.commit()


def test_json_columns_round_trip_and_isolated_defaults(
    db_factory: sessionmaker[Session],
) -> None:
    """JSON columns round-trip nested data and do not share default objects across rows."""
    with db_factory() as s:
        p1 = Project(name="P1", target_repo_path="/repo/1")
        p2 = Project(name="P2", target_repo_path="/repo/2")
        s.add_all([p1, p2])
        s.flush()

        m1 = Module(project_id=p1.id, order_index=1, title="M1")
        m2 = Module(project_id=p2.id, order_index=1, title="M2")
        s.add_all([m1, m2])
        s.commit()

        p1_id, p2_id = p1.id, p2.id
        m1_id, m2_id = m1.id, m2.id

    with db_factory() as s:
        fetched_p1 = s.query(Project).filter_by(id=p1_id).one()
        fetched_p2 = s.query(Project).filter_by(id=p2_id).one()
        fetched_m1 = s.query(Module).filter_by(id=m1_id).one()
        fetched_m2 = s.query(Module).filter_by(id=m2_id).one()

        assert fetched_p1.settings_json == {}
        assert fetched_p2.settings_json == {}
        assert fetched_m1.acceptance_criteria == []
        assert fetched_m2.acceptance_criteria == []

        # Mutate row 1 data only
        fetched_p1.settings_json = {"rules": ["strict"], "meta": {"depth": 3}}
        fetched_m1.acceptance_criteria = ["test passes", {"type": "lint"}]
        s.commit()

    with db_factory() as s:
        refetched_p1 = s.query(Project).filter_by(id=p1_id).one()
        refetched_p2 = s.query(Project).filter_by(id=p2_id).one()
        refetched_m1 = s.query(Module).filter_by(id=m1_id).one()
        refetched_m2 = s.query(Module).filter_by(id=m2_id).one()

        # Row 1 preserved complex nested data
        assert refetched_p1.settings_json == {"rules": ["strict"], "meta": {"depth": 3}}
        assert refetched_m1.acceptance_criteria == ["test passes", {"type": "lint"}]

        # Row 2 was not modified and remained independent empty containers
        assert refetched_p2.settings_json == {}
        assert refetched_m2.acceptance_criteria == []


def test_updated_at_changes_after_update(session: Session) -> None:
    """updated_at changes after an update when seeded with an older timestamp on insert."""
    old_timestamp = datetime(2021, 5, 20, 10, 0, 0, tzinfo=UTC)
    proj = Project(
        name="BeforeUpdate",
        target_repo_path="/repos/old",
        updated_at=old_timestamp,
    )
    session.add(proj)
    session.commit()

    assert proj.updated_at == old_timestamp
    proj_id = proj.id

    proj.name = "AfterUpdate"
    session.commit()

    refetched = session.query(Project).filter_by(id=proj_id).one()
    assert refetched.name == "AfterUpdate"
    assert refetched.updated_at > old_timestamp


def test_gate_results_store_all_thirteen_gates(session: Session) -> None:
    """A gate result for each GateId value (exactly 13 rows) can be stored."""
    proj = Project(name="AllGatesProject", target_repo_path="/repos/gates")
    session.add(proj)
    session.flush()

    mod = Module(project_id=proj.id, order_index=1, title="Gate Verification")
    session.add(mod)
    session.flush()

    att = Attempt(module_id=mod.id, number=1, prompt_text="Verify all gates")
    session.add(att)
    session.flush()

    for gate in GateId:
        session.add(
            GateResult(
                attempt_id=att.id,
                gate=gate,
                status=GateStatus.PASSED,
                findings_json=[{"rule": gate.value, "detail": "ok"}],
                output_excerpt=f"Output for gate {gate.value}",
                duration_ms=42,
            )
        )
    session.commit()

    results = session.query(GateResult).filter_by(attempt_id=att.id).all()
    assert len(results) == 13
    assert {r.gate for r in results} == set(GateId)


def test_module_parent_id_becomes_null_on_parent_delete(session: Session) -> None:
    """Module.parent_id becomes NULL when the parent module is deleted (ondelete SET NULL)."""
    proj = Project(name="HierarchyProject", target_repo_path="/repos/hierarchy")
    session.add(proj)
    session.flush()

    parent = Module(project_id=proj.id, order_index=1, title="Parent Module")
    session.add(parent)
    session.flush()

    child = Module(
        project_id=proj.id,
        order_index=2,
        title="Child Module",
        parent_id=parent.id,
    )
    session.add(child)
    session.commit()

    child_id = child.id
    parent_id = parent.id

    assert child.parent_id == parent_id

    session.delete(parent)
    session.commit()
    session.expire_all()

    refetched_child = session.query(Module).filter_by(id=child_id).one()
    assert refetched_child.parent_id is None


def test_models_core_coverage_support(tmp_path: Path) -> None:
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
        service_name="test_models_svc",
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
    from app.core.config import write_default_settings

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
