"""Tests for V7 Prompt 05B: WorktreeHydrator, AST Module Dossiers, Parallel Waves & Park-Don't-Halt."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus
from app.core.module_dossier import build_module_dossier
from app.core.orchestrator import (
    detect_contract_defect_rfc,
    park_module_and_continue,
    select_cross_family_quota_fallback,
    select_ready_wave,
)
from app.db.base import Base
from app.db.models_core import Module, ModuleDependency, Project
from app.git.worktree_hydrator import hydrate_worktree
from app.llm.decomposer import DECOMPOSER_SYSTEM
from app.memory.context_builder import estimate_tokens


def _make_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'v7_scale.db').as_posix()}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_worktree_hydrator_isolates_ports_dbs_and_includes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env.local").write_text("LOCAL_FLAG=1\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text(".env.local\n", encoding="utf-8")

    env0 = hydrate_worktree(repo, tmp_path / "w00", slot_index=0)
    env1 = hydrate_worktree(repo, tmp_path / "w01", slot_index=1)

    assert env0.port_base != env1.port_base
    assert env0.test_db_path != env1.test_db_path
    assert ".env.local" in env0.copied_includes
    assert (tmp_path / "w00" / ".env.local").is_file()
    assert env0.env_overrides["UV_LINK_MODE"] == "hardlink"


def test_build_module_dossier_stays_compact_and_factual(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "payments.py").write_text(
        "class PaymentService:\n    pass\n\ndef charge_card(amount_cents: int, currency: str) -> bool:\n"
        "    return amount_cents > 0 and bool(currency)\n",
        encoding="utf-8",
    )
    brain = tmp_path / "brain"
    dossier = build_module_dossier(
        repo,
        "Payments Core",
        2,
        ["payments.py"],
        brain_root=brain,
        max_tokens=160,
    )
    assert "PaymentService" in dossier
    assert "charge_card" in dossier
    assert estimate_tokens(dossier) <= 160
    assert (brain / "dossiers" / "mod-2.md").is_file()


def test_select_ready_wave_park_dont_halt_rfc_and_quota_fallback(tmp_path: Path) -> None:
    sf = _make_session_factory(tmp_path)
    now = datetime.now(UTC)
    with sf() as db:
        proj = Project(
            id="proj-wave",
            name="WaveApp",
            target_repo_path=str(tmp_path),
            base_branch="main",
            created_at=now,
            updated_at=now,
        )
        db.add(proj)
        # M0 passed; M1 and M2 are mutually independent (non-overlapping paths); M3 overlaps M1
        db.add_all(
            [
                Module(
                    id="m0",
                    project_id="proj-wave",
                    order_index=0,
                    title="Contract",
                    kind=ModuleKind.CONTRACT,
                    status=ModuleStatus.PASSED,
                    allowed_paths=["shared/"],
                    created_at=now,
                    updated_at=now,
                ),
                Module(
                    id="m1",
                    project_id="proj-wave",
                    order_index=1,
                    title="Auth",
                    kind=ModuleKind.FEATURE,
                    status=ModuleStatus.READY,
                    allowed_paths=["backend/auth/"],
                    created_at=now,
                    updated_at=now,
                ),
                Module(
                    id="m2",
                    project_id="proj-wave",
                    order_index=2,
                    title="Billing",
                    kind=ModuleKind.FEATURE,
                    status=ModuleStatus.READY,
                    allowed_paths=["backend/billing/"],
                    created_at=now,
                    updated_at=now,
                ),
                Module(
                    id="m3",
                    project_id="proj-wave",
                    order_index=3,
                    title="Auth OAuth",
                    kind=ModuleKind.FEATURE,
                    status=ModuleStatus.READY,
                    allowed_paths=["backend/auth/oauth.py"],
                    created_at=now,
                    updated_at=now,
                ),
                ModuleDependency(module_id="m1", depends_on_module_id="m0"),
                ModuleDependency(module_id="m2", depends_on_module_id="m0"),
                ModuleDependency(module_id="m3", depends_on_module_id="m0"),
            ]
        )
        db.commit()

    wave = select_ready_wave(sf, "proj-wave", max_parallel=3)
    assert wave == ["m1", "m2"]  # m3 excluded because its path overlaps m1

    # Park m1 -> m2 and m3 can continue!
    remaining = park_module_and_continue(sf, "proj-wave", "m1", reason="exhausted retries")
    assert "m2" in remaining
    assert "m1" not in remaining

    # Contract defect RFC detection
    rfc = detect_contract_defect_rfc(
        "CONTRACT_DEFECT: schema requires str but DB column is int",
        ["G4_CONTRACT"],
    )
    assert rfc is not None and "schema requires str" in rfc
    assert detect_contract_defect_rfc("normal error", ["G2_TESTS"]) is None

    # Cross-family quota fallback
    fb = select_cross_family_quota_fallback(
        "anthropic",
        "claude-sonnet-4-6",
        [("anthropic", "claude-haiku-4-5"), ("openai", "gpt-5.4")],
    )
    assert fb == ("openai", "gpt-5.4")

    # Walking Skeleton instruction in Decomposer
    assert "Walking Skeleton" in DECOMPOSER_SYSTEM
