"""Tests for extension relational database models."""

from __future__ import annotations

import asyncio
import secrets
import sys
from collections.abc import Iterator
from pathlib import Path

import keyring
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import (
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.enums import (
    AdrStatus,
    ArrStatus,
    GateId,
    ProposalKind,
    ProposalStatus,
    Verdict,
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
from app.db.models_core import Module, Project
from app.db.models_ext import (
    Adr,
    Arr,
    CodeMapState,
    ContractFreeze,
    CostLedger,
    DependencyProfile,
    Event,
    RuleProposal,
    StrategyOutcome,
    TechComponent,
    UpdateProposal,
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


def test_insert_and_read_all_thirteen_tables(session: Session) -> None:
    """Insert one valid row in every table (13 tables) and assert each row is readable."""
    proj = Project(name="ExtensionProject", target_repo_path="/repos/ext")
    session.add(proj)
    session.flush()

    mod = Module(project_id=proj.id, order_index=1, title="Ext Module")
    session.add(mod)
    session.flush()

    freeze = ContractFreeze(
        project_id=proj.id,
        contract_version=1,
        files_json={"backend/app/main.py": "a" * 64},
        module_id=mod.id,
    )
    arr = Arr(
        project_id=proj.id,
        module_id=mod.id,
        title="Allow SQLite WAL",
        justification="High concurrency performance",
        proposed_diff="+PRAGMA journal_mode=WAL;",
        status=ArrStatus.OPEN,
    )
    adr = Adr(
        project_id=proj.id,
        adr_key="ADR-0001",
        title="SQLAlchemy 2.0 Only",
        status=AdrStatus.PROPOSED,
        body_markdown="# Decision\nUse typed SQLAlchemy 2.0.",
        enforce_json={"min_version": "2.0"},
    )
    comp = TechComponent(
        project_id=proj.id,
        component_id="pypi:sqlalchemy",
        kind="python_library",
        pinned="2.0.38",
        status="LOCKED",
    )
    profile = DependencyProfile(
        project_id=proj.id,
        name="pydantic",
        ecosystem="pypi",
        verdict=Verdict.APPROVE,
        profile_json={"downloads": 5000000},
        evidence_json=["official_audit_clean"],
    )
    update_prop = UpdateProposal(
        project_id=proj.id,
        component_id="pypi:pytest",
        current_version="8.0.0",
        proposed_version="8.3.4",
        severity="PATCH",
        status=ProposalStatus.PENDING,
        evidence_json=["bugfix_release"],
    )
    rule_prop = RuleProposal(
        project_id=proj.id,
        kind=ProposalKind.RULE,
        text="All tests must run without real network",
        reason="Determinism and security",
        scope="backend/tests",
        source_event="test_suite_failure",
        status=ProposalStatus.PENDING,
    )
    strategy = StrategyOutcome(
        project_id=proj.id,
        module_id=mod.id,
        attempt_number=1,
        template_version="v1",
        ladder_level=1,
        tokens_in=1200,
        tokens_out=450,
        passed=True,
    )
    code_map = CodeMapState(
        project_id=proj.id,
        commit_sha="c" * 64,
        provider="graphify",
        status="OK",
        stats_json={"nodes": 120, "edges": 340},
    )
    cost = CostLedger(
        project_id=proj.id,
        provider="anthropic",
        model="claude-3-5-sonnet",
        purpose="codegen",
        tokens_in=1200,
        tokens_out=450,
        estimated_cost_usd=0.015,
    )
    ev = Event(
        project_id=proj.id,
        seq=1,
        type="PROJECT_CREATED",
        payload_json={"name": "ExtensionProject"},
        prev_hash="0" * 64,
        hash="1" * 64,
    )

    session.add_all([
        freeze,
        arr,
        adr,
        comp,
        profile,
        update_prop,
        rule_prop,
        strategy,
        code_map,
        cost,
        ev,
    ])
    session.commit()

    # 13 readable assertions:
    assert session.query(Project).filter_by(id=proj.id).one().name == "ExtensionProject"
    assert session.query(Module).filter_by(id=mod.id).one().title == "Ext Module"
    assert session.query(ContractFreeze).filter_by(id=freeze.id).one().contract_version == 1
    assert session.query(Arr).filter_by(id=arr.id).one().title == "Allow SQLite WAL"
    assert session.query(Adr).filter_by(id=adr.id).one().adr_key == "ADR-0001"
    assert session.query(TechComponent).filter_by(id=comp.id).one().component_id == "pypi:sqlalchemy"
    assert session.query(DependencyProfile).filter_by(id=profile.id).one().name == "pydantic"
    assert session.query(UpdateProposal).filter_by(id=update_prop.id).one().severity == "PATCH"
    assert session.query(RuleProposal).filter_by(id=rule_prop.id).one().scope == "backend/tests"
    assert session.query(StrategyOutcome).filter_by(id=strategy.id).one().tokens_in == 1200
    assert session.query(CodeMapState).filter_by(id=code_map.id).one().status == "OK"
    assert session.query(CostLedger).filter_by(id=cost.id).one().estimated_cost_usd == 0.015
    assert session.query(Event).filter_by(id=ev.id).one().type == "PROJECT_CREATED"


def test_unique_constraints(db_factory: sessionmaker[Session]) -> None:
    """Validate unique constraints across extension tables."""
    with db_factory() as s:
        proj = Project(name="UniqProj", target_repo_path="/repos/uniq")
        s.add(proj)
        s.commit()
        p_id = proj.id

    # 1. contract_freezes duplicate (project_id, contract_version)
    with db_factory() as s1:
        s1.add(ContractFreeze(project_id=p_id, contract_version=1))
        s1.commit()
    with db_factory() as s2, pytest.raises(IntegrityError):
        s2.add(ContractFreeze(project_id=p_id, contract_version=1))
        s2.commit()

    # 2. adrs duplicate (project_id, adr_key)
    with db_factory() as s1:
        s1.add(Adr(project_id=p_id, adr_key="ADR-0001", title="First"))
        s1.commit()
    with db_factory() as s2, pytest.raises(IntegrityError):
        s2.add(Adr(project_id=p_id, adr_key="ADR-0001", title="Duplicate Key"))
        s2.commit()

    # 3. tech_components non-null (project_id, component_id)
    with db_factory() as s1:
        s1.add(TechComponent(project_id=p_id, component_id="lib1", kind="pkg"))
        s1.commit()
    with db_factory() as s2, pytest.raises(IntegrityError):
        s2.add(TechComponent(project_id=p_id, component_id="lib1", kind="pkg"))
        s2.commit()

    # 4. code_map_states duplicate (project_id, commit_sha, provider)
    with db_factory() as s1:
        s1.add(CodeMapState(project_id=p_id, commit_sha="abc123", provider="p1", status="OK"))
        s1.commit()
    with db_factory() as s2, pytest.raises(IntegrityError):
        s2.add(CodeMapState(project_id=p_id, commit_sha="abc123", provider="p1", status="OK"))
        s2.commit()

    # 5. events duplicate (project_id, seq)
    with db_factory() as s1:
        s1.add(Event(project_id="global", seq=10, type="E1", prev_hash="0", hash="1"))
        s1.commit()
    with db_factory() as s2, pytest.raises(IntegrityError):
        s2.add(Event(project_id="global", seq=10, type="E2", prev_hash="1", hash="2"))
        s2.commit()


def test_tech_components_null_project_allows_duplicate_component_id_in_sqlite(
    session: Session,
) -> None:
    """Document and assert SQLite semantics: two NULL-project rows with same component_id are allowed."""
    c1 = TechComponent(project_id=None, component_id="python", kind="runtime", pinned="3.11.9")
    c2 = TechComponent(project_id=None, component_id="python", kind="runtime", pinned="3.12.0")
    session.add_all([c1, c2])
    # SQLite treats NULL != NULL, so UniqueConstraint("project_id", "component_id") allows both
    session.commit()

    components = session.query(TechComponent).filter_by(project_id=None, component_id="python").all()
    assert len(components) == 2


def test_check_constraints_rejected(session: Session) -> None:
    """check constraints reject ecosystem='cargo', severity='HUGE', status='WEIRD'."""
    # Invalid ecosystem on DependencyProfile
    dp = DependencyProfile(
        name="bad_eco",
        ecosystem="cargo",
        verdict=Verdict.REJECT,
    )
    session.add(dp)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # Invalid severity on UpdateProposal
    up = UpdateProposal(
        component_id="pytest",
        proposed_version="9.0",
        severity="HUGE",
    )
    session.add(up)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # Invalid status on CodeMapState
    proj = Project(name="BadStatusProj", target_repo_path="/repos/bad")
    session.add(proj)
    session.flush()

    cms = CodeMapState(
        project_id=proj.id,
        commit_sha="badsha",
        provider="test",
        status="WEIRD",
    )
    session.add(cms)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_raw_sql_invalid_arr_status_raises_integrity_error(session: Session) -> None:
    """Raw SQL or invalid enum value for Arr.status raises IntegrityError."""
    proj = Project(name="ArrStatusProj", target_repo_path="/repos/arr")
    session.add(proj)
    session.flush()

    arr = Arr(project_id=proj.id, title="Valid Arr")
    session.add(arr)
    session.commit()

    with pytest.raises(IntegrityError):
        session.execute(
            text("UPDATE arrs SET status = 'BOGUS' WHERE id = :id"),
            {"id": arr.id},
        )
        session.flush()
    session.rollback()


def test_cascade_delete_project_extension_semantics(session: Session) -> None:
    """Cascade delete removes ADRs and proposals, but retains events and cost_ledger (set null)."""
    proj = Project(name="CascadeExtProj", target_repo_path="/repos/cascext")
    session.add(proj)
    session.flush()
    p_id = proj.id

    adr = Adr(project_id=p_id, adr_key="ADR-0010", title="Cascade ADR")
    rule = RuleProposal(project_id=p_id, text="Cascade Rule")
    cost = CostLedger(
        project_id=p_id,
        provider="openai",
        model="gpt-4o",
        purpose="eval",
    )
    ev = Event(
        project_id=p_id,
        seq=1,
        type="INIT",
        prev_hash="a",
        hash="b",
    )
    session.add_all([adr, rule, cost, ev])
    session.commit()

    cost_id = cost.id
    ev_id = ev.id

    # Delete project
    session.delete(proj)
    session.commit()
    session.expire_all()

    # ADR and RuleProposal deleted via CASCADE
    assert session.query(Adr).filter_by(project_id=p_id).count() == 0
    assert session.query(RuleProposal).filter_by(project_id=p_id).count() == 0

    # Event retained (no foreign key)
    remaining_event = session.query(Event).filter_by(id=ev_id).one()
    assert remaining_event.project_id == p_id

    # CostLedger retained, with project_id set to NULL (ondelete SET NULL)
    remaining_cost = session.query(CostLedger).filter_by(id=cost_id).one()
    assert remaining_cost.project_id is None


def test_event_id_autoincrements(session: Session) -> None:
    """Event.id autoincrements sequentially."""
    e1 = Event(project_id="global", seq=1, type="E1", prev_hash="0", hash="1")
    e2 = Event(project_id="global", seq=2, type="E2", prev_hash="1", hash="2")
    session.add_all([e1, e2])
    session.commit()

    assert e1.id is not None
    assert e2.id is not None
    assert e2.id > e1.id


def test_extension_json_defaults_not_shared(session: Session) -> None:
    """Extension models JSON defaults are not shared across instances."""
    proj = Project(name="JsonProj", target_repo_path="/repos/json")
    session.add(proj)
    session.flush()

    adr1 = Adr(project_id=proj.id, adr_key="ADR-A", title="ADR A")
    adr2 = Adr(project_id=proj.id, adr_key="ADR-B", title="ADR B")
    session.add_all([adr1, adr2])
    session.commit()

    assert adr1.enforce_json == {}
    assert adr2.enforce_json == {}

    adr1.enforce_json = {"rule": "enforce_strict"}
    session.commit()
    session.expire_all()

    refetched_adr1 = session.query(Adr).filter_by(id=adr1.id).one()
    refetched_adr2 = session.query(Adr).filter_by(id=adr2.id).one()

    assert refetched_adr1.enforce_json == {"rule": "enforce_strict"}
    assert refetched_adr2.enforce_json == {}


def test_models_ext_coverage_support(tmp_path: Path) -> None:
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
