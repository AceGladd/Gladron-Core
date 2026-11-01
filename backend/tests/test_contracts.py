"""Unit tests for contract freeze, verification, and Architecture Revision Request (ARR) workflow."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import AdrStatus, ArrStatus
from app.core.errors import AuthError, NotFoundError, ValidationFailure
from app.core.ids import new_id
from app.core.redactor import get_redactor
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import Adr, ContractFreeze
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.contracts import (
    FROZEN_MESSAGE,
    ArrService,
    ArrView,
    ContractFreezeView,
    FrozenViolation,
    check_frozen,
    current_freeze,
    freeze_contract,
    hash_file,
)
from app.memory.actor import UserActor
from app.memory.adr import AdrDoc, AdrService
from app.memory.brain_store import make_brain_for


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """Yield a fresh SQLite database sessionmaker."""
    db_file = tmp_path / "contracts_test.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def contracts_env(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> tuple[ArrService, str, Path, UserActor, sessionmaker[Session]]:
    """Provide ArrService, project_id, repo directory, UserActor, and sessionmaker."""
    project_id = new_id()
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)

    projects_dir = tmp_path / "brains"
    projects_dir.mkdir(parents=True, exist_ok=True)
    brain_factory = make_brain_for(projects_dir)
    adrs = AdrService(db_session_factory, brain_for=brain_factory)

    with session_scope(db_session_factory) as session:
        proj = Project(
            id=project_id,
            name="Contract Test Project",
            target_repo_path=str(repo_dir),
            contract_version=0,
        )
        session.add(proj)

    actor = UserActor("alice", "api")
    service = ArrService(db_session_factory, adrs)
    return service, project_id, repo_dir, actor, db_session_factory


# ---------------------------------------------------------------------------
# hash_file and Exact String Tests
# ---------------------------------------------------------------------------


def test_frozen_message_exact_wording() -> None:
    """FROZEN_MESSAGE must match the exact string required by the architecture contract."""
    assert (
        FROZEN_MESSAGE
        == "The contract is frozen. Open an Architecture Revision Request (gladron_request_contract_change)."
    )


def test_hash_file_sha256_bytes_and_crlf_sensitivity(tmp_path: Path) -> None:
    """hash_file computes raw SHA-256 and detects differences between LF and CRLF."""
    file_lf = tmp_path / "contract_lf.py"
    file_lf.write_bytes(b"class Contract:\n    pass\n")

    file_crlf = tmp_path / "contract_crlf.py"
    file_crlf.write_bytes(b"class Contract:\r\n    pass\r\n")

    sha_lf = hash_file(file_lf)
    sha_crlf = hash_file(file_crlf)

    assert len(sha_lf) == 64
    assert len(sha_crlf) == 64
    assert sha_lf != sha_crlf  # CRLF and LF must yield distinct hashes


# ---------------------------------------------------------------------------
# freeze_contract and current_freeze Tests
# ---------------------------------------------------------------------------


def test_freeze_contract_hashes_files_and_bumps_version(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """freeze_contract collects and hashes files matching patterns and bumps project contract version."""
    _, project_id, repo_dir, _, factory = contracts_env

    # Populate files in repo
    core_dir = repo_dir / "backend" / "app" / "core"
    core_dir.mkdir(parents=True, exist_ok=True)
    f1 = core_dir / "types.py"
    f1.write_text("class CoreType:\n    pass\n", encoding="utf-8")
    f2 = core_dir / "interfaces.py"
    f2.write_text("class CoreInterface:\n    pass\n", encoding="utf-8")

    # Initial freeze
    freeze_view = freeze_contract(
        factory,
        project_id,
        module_id="mod-0",
        repo=repo_dir,
        patterns=["backend/app/core/*"],
    )

    assert isinstance(freeze_view, ContractFreezeView)
    assert freeze_view.contract_version == 1
    assert "backend/app/core/types.py" in freeze_view.files
    assert "backend/app/core/interfaces.py" in freeze_view.files
    assert freeze_view.files["backend/app/core/types.py"] == hash_file(f1)

    # Verify project in DB was bumped
    with factory() as session:
        proj = session.get(Project, project_id)
        assert proj is not None
        assert proj.contract_version == 1

        row = session.scalars(select(ContractFreeze).where(ContractFreeze.project_id == project_id)).first()
        assert row is not None
        assert row.contract_version == 1
        assert row.module_id == "mod-0"

    # Verify current_freeze returns the recorded view
    cur = current_freeze(factory, project_id)
    assert cur is not None
    assert cur.contract_version == 1
    assert cur.files == freeze_view.files


def test_freeze_contract_no_matching_files_raises_validation_failure(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """freeze_contract raises ValidationFailure if no files match the provided patterns."""
    _, project_id, repo_dir, _, factory = contracts_env

    with pytest.raises(ValidationFailure, match="contract module produced no files"):
        freeze_contract(
            factory,
            project_id,
            module_id="mod-0",
            repo=repo_dir,
            patterns=["backend/app/nonexistent/*"],
        )


def test_freeze_contract_skips_ignored_directories(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """freeze_contract ignores .git, node_modules, .venv, graphify-out, and .gladron."""
    _, project_id, repo_dir, _, factory = contracts_env

    git_file = repo_dir / ".git" / "config"
    git_file.parent.mkdir(parents=True, exist_ok=True)
    git_file.write_text("git config", encoding="utf-8")

    venv_file = repo_dir / ".venv" / "pyvenv.cfg"
    venv_file.parent.mkdir(parents=True, exist_ok=True)
    venv_file.write_text("venv config", encoding="utf-8")

    valid_file = repo_dir / "src" / "contract.py"
    valid_file.parent.mkdir(parents=True, exist_ok=True)
    valid_file.write_text("contract code", encoding="utf-8")

    freeze_view = freeze_contract(
        factory,
        project_id,
        module_id="mod-0",
        repo=repo_dir,
        patterns=["**/*"],
    )

    assert "src/contract.py" in freeze_view.files
    assert not any(p.startswith(".git") or p.startswith(".venv") for p in freeze_view.files)


# ---------------------------------------------------------------------------
# check_frozen Tests
# ---------------------------------------------------------------------------


def test_check_frozen_clean_modified_deleted_and_changed_paths_filter(tmp_path: Path) -> None:
    """check_frozen correctly detects clean, modified, and deleted contract files."""
    repo = tmp_path / "check_repo"
    repo.mkdir(parents=True, exist_ok=True)

    f_clean = repo / "clean.py"
    f_clean.write_bytes(b"content clean\n")

    f_mod = repo / "modified.py"
    f_mod.write_bytes(b"original content\n")

    f_del = repo / "deleted.py"
    f_del.write_bytes(b"to be deleted\n")

    frozen = {
        "clean.py": hash_file(f_clean),
        "modified.py": hash_file(f_mod),
        "deleted.py": hash_file(f_del),
    }

    # Case 1: Clean check
    clean_violations = check_frozen(repo, frozen)
    assert clean_violations == []

    # Case 2: Modify f_mod and delete f_del
    f_mod.write_bytes(b"modified content!\n")
    f_del.unlink()

    all_violations = check_frozen(repo, frozen)
    assert len(all_violations) == 2
    assert all(isinstance(v, FrozenViolation) for v in all_violations)
    v_map = {v.path: v for v in all_violations}

    assert v_map["modified.py"].kind == "modified"
    assert v_map["modified.py"].expected_sha == frozen["modified.py"]
    assert v_map["modified.py"].actual_sha == hash_file(f_mod)

    assert v_map["deleted.py"].kind == "deleted"
    assert v_map["deleted.py"].actual_sha is None

    # Case 3: Filter by changed_paths
    filtered = check_frozen(repo, frozen, changed_paths=["clean.py"])
    assert filtered == []

    filtered_mod = check_frozen(repo, frozen, changed_paths=["modified.py"])
    assert len(filtered_mod) == 1
    assert filtered_mod[0].path == "modified.py"


def test_check_frozen_detects_crlf_modification(tmp_path: Path) -> None:
    """Changing line endings from LF to CRLF is detected as a modified violation."""
    repo = tmp_path / "crlf_repo"
    repo.mkdir(parents=True, exist_ok=True)

    file_path = repo / "api.py"
    file_path.write_bytes(b"def api():\n    return True\n")
    original_sha = hash_file(file_path)

    frozen = {"api.py": original_sha}

    # Switch line endings to CRLF
    file_path.write_bytes(b"def api():\r\n    return True\r\n")

    violations = check_frozen(repo, frozen)
    assert len(violations) == 1
    assert violations[0].path == "api.py"
    assert violations[0].kind == "modified"
    assert violations[0].actual_sha != original_sha


# ---------------------------------------------------------------------------
# ArrService Tests
# ---------------------------------------------------------------------------


def test_arr_open_sanitizes_prefixes_deduplicates_and_calls_on_open(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """open truncates lengths, prefixes title, de-duplicates, and fires on_open callback once."""
    service, project_id, _, _, _ = contracts_env

    opened_records: list[tuple[str, str]] = []

    def on_open_hook(pid: str, aid: str) -> None:
        opened_records.append((pid, aid))

    service._on_open = on_open_hook

    # Create secret and long content
    redactor = get_redactor()
    secret_str = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    redactor.register(secret_str)

    title = "Allow additional endpoint " + ("X" * 400)  # > 300
    justification = f"Need token {secret_str} access " + ("Y" * 5000)  # > 4000
    diff = "diff --git a/file b/file\n" + ("Z" * 60000)  # > 50000

    arr_id_1 = service.open(
        project_id,
        kind="contract",
        target="contract",
        title=title,
        justification=justification,
        proposed_diff=diff,
    )

    assert len(opened_records) == 1
    assert opened_records[0] == (project_id, arr_id_1)

    view_1 = service.get(arr_id_1)
    assert isinstance(view_1, ArrView)
    assert view_1.kind == "contract"
    assert view_1.target == "contract"
    assert secret_str not in view_1.justification
    assert len(view_1.title) <= 300
    assert len(view_1.justification) <= 4000
    assert len(view_1.proposed_diff) <= 50000
    assert view_1.status == ArrStatus.OPEN

    # Duplicate call with identical details must return the same ID and not call on_open again
    arr_id_2 = service.open(
        project_id,
        kind="contract",
        target="contract",
        title=title,
        justification=justification,
        proposed_diff=diff,
    )

    assert arr_id_2 == arr_id_1
    assert len(opened_records) == 1  # on_open called exactly once!


def test_arr_approve_contract_kind_lifecycle(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """Approving a contract-kind ARR bumps contract version, writes freeze with __pending_arr__,

    and records dirty modules.
    """
    service, project_id, repo_dir, actor, factory = contracts_env

    # 1. Establish initial freeze v1
    src_file = repo_dir / "core.py"
    src_file.write_text("contract v1", encoding="utf-8")
    freeze_contract(factory, project_id, "mod-0", repo_dir, ["core.py"])

    # Setup dirty_marker hook
    def dirty_hook(pid: str) -> list[str]:
        return ["mod-feature-1", "mod-feature-2"]

    service._dirty_marker = dirty_hook

    # 2. Open contract ARR
    arr_id = service.open(
        project_id,
        kind="contract",
        target="contract",
        title="Add user identity schema",
        justification="Require user identification in core contract",
        proposed_diff="+ user_id: str",
    )

    # 3. Approve ARR
    approved_view = service.approve(arr_id, actor=actor, note="Approved in team meeting")

    assert approved_view.status == ArrStatus.APPROVED
    assert approved_view.decided_at is not None
    assert "mod-feature-1" in (approved_view.decision_note or "")

    # 4. Verify project contract_version bumped to 2
    with factory() as session:
        proj = session.get(Project, project_id)
        assert proj is not None
        assert proj.contract_version == 2

        # Verify new freeze row has __pending_arr__
        freeze_v2 = session.scalars(
            select(ContractFreeze)
            .where(ContractFreeze.project_id == project_id, ContractFreeze.contract_version == 2)
        ).first()
        assert freeze_v2 is not None
        assert freeze_v2.files_json.get("__pending_arr__") == arr_id
        assert freeze_v2.files_json.get("core.py") == hash_file(src_file)

        # Verify ADR draft created
        adrs_list = session.scalars(select(Adr).where(Adr.project_id == project_id)).all()
        assert len(adrs_list) == 1
        assert "Contract Revision v2" in adrs_list[0].title


def test_arr_approve_adr_kind_lifecycle_supersedes_old_adr(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """Approving an adr-kind ARR creates replacement ADR draft and supersedes the target ADR."""
    service, project_id, _, actor, factory = contracts_env

    # 1. Create and accept an initial ADR: ADR-001
    old_doc = AdrDoc(
        key="ADR-001",
        title="Initial Database Engine",
        status=AdrStatus.ACCEPTED,
        date=date.today(),
        body_markdown="## Decision\nWe use SQLite.",
    )
    service.adrs.create(project_id, old_doc)

    # 2. Open an adr-kind ARR targeting ADR-001
    arr_id = service.open(
        project_id,
        kind="adr",
        target="ADR-001",
        title="Migrate SQLite to PostgreSQL",
        justification="PostgreSQL is required for multi-region clustering",
        proposed_diff="diff --git a/db b/db\n- sqlite\n+ postgres",
    )

    # 3. Approve the ARR
    approved = service.approve(arr_id, actor=actor, note="Approved cloud migration")
    assert approved.status == ArrStatus.APPROVED
    assert approved.kind == "adr"
    assert approved.target == "ADR-001"

    # 4. Verify ADR-001 is now SUPERSEDED in database
    with factory() as session:
        old_adr = session.scalars(
            select(Adr).where(Adr.project_id == project_id, Adr.adr_key == "ADR-001")
        ).first()
        assert old_adr is not None
        assert old_adr.status == AdrStatus.SUPERSEDED

        # Verify new replacement ADR was created
        new_adrs = session.scalars(
            select(Adr).where(Adr.project_id == project_id, Adr.adr_key != "ADR-001")
        ).all()
        assert len(new_adrs) == 1
        assert "Replacement for ADR-001" in new_adrs[0].title


def test_arr_reject_lifecycle(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """Rejecting an ARR updates status to REJECTED with decision note and decided_at."""
    service, project_id, _, actor, _ = contracts_env

    arr_id = service.open(
        project_id,
        kind="contract",
        target="contract",
        title="Unnecessary Breaking Change",
        justification="Proposal to drop backward compatibility",
        proposed_diff="- def legacy_func()",
    )

    rejected = service.reject(arr_id, actor=actor, note="Rejected due to compatibility constraints")

    assert rejected.status == ArrStatus.REJECTED
    assert rejected.decided_at is not None
    assert rejected.decision_note == "Rejected due to compatibility constraints"


def test_arr_requires_user_actor(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """approve and reject require UserActor, rejecting unauthorized actors with AuthError."""
    service, project_id, _, _, _ = contracts_env

    arr_id = service.open(
        project_id,
        kind="contract",
        target="contract",
        title="Change without auth",
        justification="Justification text",
        proposed_diff="diff",
    )

    with pytest.raises(AuthError, match="requires an authenticated user"):
        service.approve(arr_id, actor="invalid-actor")  # type: ignore[arg-type]  # testing non-UserActor

    with pytest.raises(AuthError, match="requires an authenticated user"):
        service.reject(arr_id, actor="invalid-actor")  # type: ignore[arg-type]  # testing non-UserActor


def test_arr_double_approve_or_reject_raises(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """Approving or rejecting an already decided ARR raises ValidationFailure."""
    service, project_id, _, actor, _ = contracts_env

    arr_id = service.open(
        project_id,
        kind="contract",
        target="contract",
        title="Double decision test",
        justification="Testing idempotence",
        proposed_diff="diff",
    )

    service.approve(arr_id, actor=actor, note="First approval")

    with pytest.raises(ValidationFailure, match="only OPEN allowed"):
        service.approve(arr_id, actor=actor, note="Second approval attempt")

    with pytest.raises(ValidationFailure, match="only OPEN allowed"):
        service.reject(arr_id, actor=actor, note="Reject after approval")


def test_arr_list_and_get(
    contracts_env: tuple[ArrService, str, Path, UserActor, sessionmaker[Session]],
) -> None:
    """list and get retrieve correct ArrView records with status filtering."""
    service, project_id, _, actor, _ = contracts_env

    id_1 = service.open(
        project_id,
        kind="contract",
        target="contract",
        title="ARR One",
        justification="Justification 1",
        proposed_diff="diff 1",
    )
    id_2 = service.open(
        project_id,
        kind="adr",
        target="ADR-002",
        title="ARR Two",
        justification="Justification 2",
        proposed_diff="diff 2",
    )

    service.reject(id_2, actor=actor, note="Rejected")

    # List all
    all_arrs = service.list(project_id)
    assert len(all_arrs) == 2
    assert {a.id for a in all_arrs} == {id_1, id_2}

    # List filtered by status
    open_arrs = service.list(project_id, status=ArrStatus.OPEN)
    assert len(open_arrs) == 1
    assert open_arrs[0].id == id_1

    rejected_arrs = service.list(project_id, status=ArrStatus.REJECTED)
    assert len(rejected_arrs) == 1
    assert rejected_arrs[0].id == id_2

    # Get single
    view_1 = service.get(id_1)
    assert view_1.id == id_1
    assert view_1.title == "ARR One"

    # Get non-existent
    with pytest.raises(NotFoundError, match="not found"):
        service.get(new_id())
