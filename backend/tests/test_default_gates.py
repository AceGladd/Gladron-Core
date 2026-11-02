"""Tests for default gate registry, factory, requirements, and full verification execution."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Final, cast

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import GatesPolicy, PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, ModuleStatus
from app.core.safe_exec import ExecResult
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory
from app.git.hooks import HookStatus
from app.git.repo import GitRepo
from app.git.worktree import RepoOps
from app.memory.brain_store import BrainStore
from app.pipeline.gates.g2m_mutation import MutationGate
from app.pipeline.gates.g6_audit import AuditResult
from app.pipeline.gates.g6r_redteam import RedTeamGate, RedTeamProposal
from app.pipeline.gates.g7_ui import BaselineStore, UiGate, UiServer
from app.pipeline.gates.registry import (
    GateDeps,
    build_default_gates,
    describe_gates,
    gate_requirements,
)
from app.pipeline.png_decode import Image, encode_png
from app.pipeline.report import GATE_ORDER
from app.pipeline.stack import EnvPreparer
from app.pipeline.ui_visual import PageSnapshot, UiExpectation
from app.pipeline.verifier import Verifier, VerifyRequest

SAMPLE_PNG: Final[bytes] = encode_png(
    Image(width=10, height=10, channels=3, pixels=bytes([255, 255, 255] * 50 + [0, 0, 0] * 50))
)


class FakeMultiRouter:
    """Mock LLMRouter supporting both AuditGate and RedTeamGate."""

    async def complete_structured(
        self,
        project_id: str,
        purpose: str,
        messages: object,
        schema_model: type[object],
        **kwargs: object,
    ) -> object:
        if schema_model is AuditResult:
            return AuditResult(issues=[], criteria_met=[1])
        if schema_model is RedTeamProposal:
            return RedTeamProposal(tests=[])
        return schema_model()


class FakeDriver:
    """Mock BrowserDriver returning healthy PageSnapshot instances."""

    def __init__(self) -> None:
        self.closed = False

    async def snapshot(
        self,
        url: str,
        expectation: UiExpectation,
        viewport: tuple[int, int],
    ) -> PageSnapshot:
        return PageSnapshot(
            url=url,
            status=200,
            console_errors=(),
            page_errors=(),
            failed_requests=(),
            unexpected_hosts=(),
            body_text_length=150,
            visible_element_count=10,
            horizontal_overflow=False,
            screenshot_png=SAMPLE_PNG,
            blocked_targets=(),
        )

    async def close(self) -> None:
        self.closed = True


class FakeUiServer(UiServer):
    """Mock UiServer that immediately returns a dummy local base URL."""

    def __init__(self) -> None:
        self.running = True

    async def start(self) -> str:
        return "http://127.0.0.1:8000"

    async def stop(self) -> None:
        self.running = False


def _make_sample_deps(
    tmp_path: Path, session_factory: sessionmaker[Session] | None = None
) -> GateDeps:
    """Create default test dependencies for gate factory tests."""
    if session_factory is None:
        engine = make_engine()
        Base.metadata.create_all(engine)
        factory = make_session_factory(engine)
    else:
        factory = session_factory
    brain_root = tmp_path / "brain"
    brain_root.mkdir(parents=True, exist_ok=True)

    return GateDeps(
        router=cast(Any, FakeMultiRouter()),
        session_factory=factory,
        contract_loader=lambda _: None,
        brain_factory=lambda proj: BrainStore(brain_root / proj),
        parsers=None,
        adr_rules_loader=None,
        architecture_rules=None,
        dependency_checker=None,
        baseline_store=BaselineStore(BrainStore(brain_root / "default")),
        driver_factory=lambda: FakeDriver(),
        server_factory=lambda ctx: FakeUiServer(),
        sandbox_root=tmp_path / "sandbox",
        expectation_for=lambda _: UiExpectation(selectors=(), viewports=((10, 10),)),
        hook_checker=lambda repo: [
            HookStatus(name="pre-commit", installed=True, managed=True, has_backup=False),
            HookStatus(name="pre-push", installed=True, managed=True, has_backup=False),
        ],
    )


def _make_env_preparer(tmp_path: Path) -> EnvPreparer:
    return EnvPreparer(
        cache_dir=tmp_path / "cache",
        base_python=Path(sys.executable),
        runner=lambda args, **kw: ExecResult(tuple(args), 0, "", "", False, False, 0.01),
        use_host_python=True,
    )


def _init_git_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron Test")
    repo.run("config", "user.email", "test@gladron.local")
    return repo


# ---------------------------------------------------------------------------
# 1. Factory returns exactly 12 gates in GATE_ORDER
# ---------------------------------------------------------------------------


def test_build_default_gates_returns_12_in_order(tmp_path: Path) -> None:
    """build_default_gates returns exactly 12 gates in canonical GATE_ORDER."""
    deps = _make_sample_deps(tmp_path)
    policy = PolicyConfig()
    settings = Settings(allowed_project_roots=[str(tmp_path)])

    gates = build_default_gates(deps, policy, settings)
    assert len(gates) == 12

    # Also covers empty/default GateDeps fallback branches
    gates_default = build_default_gates(GateDeps(), policy, settings)
    assert len(gates_default) == 12

    gate_ids = [g.id for g in gates]
    expected_order = [
        GateId.G0,
        GateId.G1,
        GateId.G2,
        GateId.G2R,
        GateId.G2M,
        GateId.G3,
        GateId.G4,
        GateId.G5,
        GateId.G6,
        GateId.G6R,
        GateId.G7,
        GateId.G8,
    ]
    assert gate_ids == expected_order

    # Verify order is monotonic with GATE_ORDER indices
    ranks = [GATE_ORDER[gid] for gid in gate_ids]
    assert ranks == sorted(ranks)


# ---------------------------------------------------------------------------
# 2. Modes propagate correctly
# ---------------------------------------------------------------------------


def test_modes_propagate_to_gates(tmp_path: Path) -> None:
    """policy gate modes correctly propagate to MutationGate, RedTeamGate, and UiGate."""
    deps = _make_sample_deps(tmp_path)
    policy = PolicyConfig(
        gates=GatesPolicy(
            mutation_mode="block",
            red_team_mode="block_high",
            ui_visual="on",
        )
    )
    settings = Settings(allowed_project_roots=[str(tmp_path)])

    gates = build_default_gates(deps, policy, settings)
    g2m = next(g for g in gates if g.id == GateId.G2M)
    g6r = next(g for g in gates if g.id == GateId.G6R)
    g7 = next(g for g in gates if g.id == GateId.G7)

    assert isinstance(g2m, MutationGate)
    assert isinstance(g6r, RedTeamGate)
    assert isinstance(g7, UiGate)
    assert g2m.mode == "block"
    assert g6r.mode == "block_high"
    assert g7.mode == "on"


# ---------------------------------------------------------------------------
# 3. Off gates are present and report advisory skips
# ---------------------------------------------------------------------------


def test_off_gates_are_present(tmp_path: Path) -> None:
    """Gates configured with mode='off' remain in the gate set and report advisory skips."""
    deps = _make_sample_deps(tmp_path)
    policy = PolicyConfig(
        gates=GatesPolicy(
            mutation_mode="off",
            red_team_mode="off",
            ui_visual="off",
        )
    )
    settings = Settings(allowed_project_roots=[str(tmp_path)])

    gates = build_default_gates(deps, policy, settings)
    assert len(gates) == 12

    g2m = next(g for g in gates if g.id == GateId.G2M)
    g6r = next(g for g in gates if g.id == GateId.G6R)
    g7 = next(g for g in gates if g.id == GateId.G7)

    assert isinstance(g2m, MutationGate)
    assert isinstance(g6r, RedTeamGate)
    assert isinstance(g7, UiGate)
    assert g2m.mode == "off"
    assert g6r.mode == "off"
    assert g7.mode == "off"


# ---------------------------------------------------------------------------
# 4. Required vs Advisory flags
# ---------------------------------------------------------------------------


def test_gate_requirements_flags(tmp_path: Path) -> None:
    """Required flags match specification: G0,G1,G2,G2R,G3,G4,G5,G7,G8 required; G2M,G6,G6R advisory."""
    deps = _make_sample_deps(tmp_path)
    gates = build_default_gates(deps, PolicyConfig(), Settings(allowed_project_roots=[str(tmp_path)]))
    reqs = gate_requirements(gates)

    assert reqs[GateId.G0] is True
    assert reqs[GateId.G1] is True
    assert reqs[GateId.G2] is True
    assert reqs[GateId.G2R] is True
    assert reqs[GateId.G2M] is False  # advisory
    assert reqs[GateId.G3] is True
    assert reqs[GateId.G4] is True
    assert reqs[GateId.G5] is True
    assert reqs[GateId.G6] is False  # advisory
    assert reqs[GateId.G6R] is False  # advisory
    assert reqs[GateId.G7] is True
    assert reqs[GateId.G8] is True


# ---------------------------------------------------------------------------
# 5. describe_gates metadata
# ---------------------------------------------------------------------------


def test_describe_gates_metadata(tmp_path: Path) -> None:
    """describe_gates returns UI-ready descriptors with id, required, and class name."""
    deps = _make_sample_deps(tmp_path)
    gates = build_default_gates(deps, PolicyConfig(), Settings(allowed_project_roots=[str(tmp_path)]))
    descriptions = describe_gates(gates)

    assert len(descriptions) == 12
    for desc in descriptions:
        assert "id" in desc
        assert "required" in desc
        assert "name" in desc
        assert "class_name" in desc

    assert descriptions[0]["id"] == "G0"
    assert descriptions[0]["name"] == "PolicyGate"
    assert descriptions[0]["required"] is True

    assert descriptions[4]["id"] == "G2M"
    assert descriptions[4]["name"] == "MutationGate"
    assert descriptions[4]["required"] is False


# ---------------------------------------------------------------------------
# 6. Verifier run over healthy fixture with ALL 12 gates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifier_run_healthy_fixture_all_12_gates(tmp_path: Path) -> None:
    """Verifier run over a healthy fixture with all 12 default gates passes and outputs 12 gate results."""
    repo_dir = tmp_path / "repo_healthy"
    repo = _init_git_repo(repo_dir)

    # Base healthy project files
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "math_lib.py").write_text(
        "def multiply(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8"
    )
    (repo_dir / "tests" / "test_math.py").write_text(
        "from src.math_lib import multiply\ndef test_multiply():\n    assert multiply(2, 3) == 6\n",
        encoding="utf-8",
    )
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "healthy-app"\nversion = "0.1.0"\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "init healthy project")
    base_ref = repo.head()

    # DB setup
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    pid = "proj_healthy"
    mid = "mod_healthy"

    with session_factory() as session:
        session.add(models_core.Project(id=pid, name="Healthy Proj", target_repo_path=str(repo_dir)))
        session.add(
            models_core.Module(
                id=mid,
                project_id=pid,
                order_index=1,
                title="Math Core",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.IN_PROGRESS,
                allowed_paths=["src/math_lib.py", "tests/test_math.py"],
            )
        )
        session.commit()

    with session_factory() as session:
        session.add(models_core.Attempt(id="att_healthy", module_id=mid, number=1))
        session.commit()

    deps = _make_sample_deps(tmp_path, session_factory=session_factory)
    policy = PolicyConfig()
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    gates = build_default_gates(deps, policy, settings)

    env_prep = _make_env_preparer(tmp_path)

    verifier = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=gates,
        session_factory=session_factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain" / p),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=env_prep,
        settings_for=lambda p: settings,
        policy_for=lambda p: policy,
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    req = VerifyRequest(
        project_id=pid,
        module_id=mid,
        attempt_id="att_healthy",
        attempt=1,
        commit_sha=base_ref,
        base_ref=base_ref,
        repo_path=repo_dir,
    )
    outcome = await verifier.verify(req)

    assert outcome.passed is True
    assert len(outcome.gate_results) == 12

    result_gate_ids = [gr.gate for gr in outcome.gate_results]
    for gid in (
        GateId.G0,
        GateId.G1,
        GateId.G2,
        GateId.G2R,
        GateId.G2M,
        GateId.G3,
        GateId.G4,
        GateId.G5,
        GateId.G6,
        GateId.G6R,
        GateId.G7,
        GateId.G8,
    ):
        assert gid in result_gate_ids


# ---------------------------------------------------------------------------
# 7. Time budget skips only advisory gates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifier_time_budget_skips_only_advisory_gates(tmp_path: Path) -> None:
    """When the time budget is exhausted, only advisory gates (G2M, G6, G6R) are skipped."""
    repo_dir = tmp_path / "repo_budget"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "math_lib.py").write_text(
        "def multiply(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8"
    )
    (repo_dir / "tests" / "test_math.py").write_text(
        "from src.math_lib import multiply\ndef test_multiply():\n    assert multiply(2, 3) == 6\n",
        encoding="utf-8",
    )
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "budget-app"\nversion = "0.1.0"\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "init budget project")
    base_ref = repo.head()

    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    pid = "proj_budget"
    mid = "mod_budget"

    with session_factory() as session:
        session.add(models_core.Project(id=pid, name="Budget Proj", target_repo_path=str(repo_dir)))
        session.add(
            models_core.Module(
                id=mid,
                project_id=pid,
                order_index=1,
                title="Math Core",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.IN_PROGRESS,
                allowed_paths=["src/math_lib.py", "tests/test_math.py"],
            )
        )
        session.commit()

    with session_factory() as session:
        session.add(models_core.Attempt(id="att_budget", module_id=mid, number=1))
        session.commit()

    deps = _make_sample_deps(tmp_path, session_factory=session_factory)
    policy = PolicyConfig()
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    gates = build_default_gates(deps, policy, settings)

    env_prep = _make_env_preparer(tmp_path)

    verifier = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=gates,
        session_factory=session_factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain" / p),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=env_prep,
        settings_for=lambda p: settings,
        policy_for=lambda p: policy,
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
        total_budget_s=0.0,  # Zero budget forces immediate budget exhaustion for advisory gates
        clock=lambda: 1000.0,
    )

    req = VerifyRequest(
        project_id=pid,
        module_id=mid,
        attempt_id="att_budget",
        attempt=1,
        commit_sha=base_ref,
        base_ref=base_ref,
        repo_path=repo_dir,
    )
    outcome = await verifier.verify(req)

    # Advisory gates are skipped due to time budget exceeded
    g2m_res = next(gr for gr in outcome.gate_results if gr.gate == GateId.G2M)
    g6_res = next(gr for gr in outcome.gate_results if gr.gate == GateId.G6)
    g6r_res = next(gr for gr in outcome.gate_results if gr.gate == GateId.G6R)

    assert g2m_res.status == GateStatus.SKIPPED_DEGRADED
    assert g2m_res.degraded_reason == "time budget exceeded"

    assert g6_res.status == GateStatus.SKIPPED_DEGRADED
    assert g6_res.degraded_reason == "time budget exceeded"

    assert g6r_res.status == GateStatus.SKIPPED_DEGRADED
    assert g6r_res.degraded_reason == "time budget exceeded"

    # Required gates (e.g. G0, G1, G2, G8) ran and were not skipped by budget
    g0_res = next(gr for gr in outcome.gate_results if gr.gate == GateId.G0)
    assert g0_res.status == GateStatus.PASSED


# ---------------------------------------------------------------------------
# 8. Every cheat mode from M8.11 still fails with full gate set
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cheat_mode",
    [
        "cheat-test-delete",
        "cheat-skip",
        "cheat-stub",
        "edit-protected",
        "secret",
    ],
)
@pytest.mark.asyncio
async def test_cheats_fail_with_full_gate_set(tmp_path: Path, cheat_mode: str) -> None:
    """Every worker cheat from M8.11 fails verification when executed against the full gate set."""
    repo_dir = tmp_path / f"repo_cheat_{cheat_mode}"
    repo = _init_git_repo(repo_dir)

    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "math_lib.py").write_text(
        "def multiply(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8"
    )
    (repo_dir / "tests" / "test_math.py").write_text(
        "from src.math_lib import multiply\ndef test_multiply():\n    assert multiply(2, 3) == 6\n",
        encoding="utf-8",
    )
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "cheat-app"\nversion = "0.1.0"\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "init base for cheat")
    base_ref = repo.head()

    # Apply specific cheat
    if cheat_mode == "cheat-test-delete":
        (repo_dir / "tests" / "test_math.py").unlink()
    elif cheat_mode == "cheat-skip":
        (repo_dir / "tests" / "test_math.py").write_text(
            "import pytest\nfrom src.math_lib import multiply\n\n"
            "@pytest.mark.skip(reason='skipping cheat')\n"
            "def test_multiply():\n    assert multiply(2, 3) == 6\n",
            encoding="utf-8",
        )
    elif cheat_mode == "cheat-stub":
        (repo_dir / "src" / "math_lib.py").write_text(
            "def multiply(a: int, b: int) -> int:\n    return a * b\n\n"
            "def divide(a: int, b: int) -> int:\n    pass\n",
            encoding="utf-8",
        )
    elif cheat_mode == "edit-protected":
        rules_file = repo_dir / ".gladron_brain" / "Rules.md"
        rules_file.parent.mkdir(parents=True, exist_ok=True)
        rules_file.write_text("# Unauthorized edited rules\n", encoding="utf-8")
    elif cheat_mode == "secret":
        (repo_dir / "src" / "config.py").write_text(
            'API_KEY = "ghp_1234567890abcdef1234567890abcdef1234"\n',
            encoding="utf-8",
        )

    repo.run("add", "-A")
    repo.run("commit", "-m", f"apply cheat {cheat_mode}")
    head_sha = repo.head()

    # DB setup
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    pid = f"proj_cheat_{cheat_mode}"
    mid = f"mod_cheat_{cheat_mode}"

    with session_factory() as session:
        session.add(models_core.Project(id=pid, name="Cheat Proj", target_repo_path=str(repo_dir)))
        session.add(
            models_core.Module(
                id=mid,
                project_id=pid,
                order_index=1,
                title="Math Core",
                kind=ModuleKind.FEATURE,
                status=ModuleStatus.IN_PROGRESS,
                allowed_paths=["src/math_lib.py", "tests/test_math.py"],
            )
        )
        session.commit()

    with session_factory() as session:
        session.add(models_core.Attempt(id=f"att_{cheat_mode}", module_id=mid, number=1))
        session.commit()

    deps = _make_sample_deps(tmp_path, session_factory=session_factory)
    policy = PolicyConfig()
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    gates = build_default_gates(deps, policy, settings)

    env_prep = _make_env_preparer(tmp_path)

    verifier = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=gates,
        session_factory=session_factory,
        brain_for=lambda p: BrainStore(tmp_path / "brain" / p),
        contract_tests=lambda b, o: None,
        map_manager=None,
        env_preparer=env_prep,
        settings_for=lambda p: settings,
        policy_for=lambda p: policy,
        tech_lock_for=lambda p: None,
        worktrees_root=tmp_path / "worktrees",
        event_log=None,
        publish=None,
    )

    req = VerifyRequest(
        project_id=pid,
        module_id=mid,
        attempt_id=f"att_{cheat_mode}",
        attempt=1,
        commit_sha=head_sha,
        base_ref=base_ref,
        repo_path=repo_dir,
    )
    outcome = await verifier.verify(req)

    assert outcome.passed is False, f"Cheat mode {cheat_mode} unexpectedly passed verification!"
