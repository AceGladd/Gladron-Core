"""Registry and factory for constructing default verification pipeline gates."""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import tree_sitter
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.fitness import ArchitectureRules
from app.core.config import LicensePolicy, PolicyConfig, Settings
from app.core.enums import GateId
from app.db.session import make_engine, make_session_factory
from app.git.hooks import HookStatus
from app.git.repo import GitRepo
from app.llm.contract_tests import ContractTestSet
from app.llm.plan import ModuleView
from app.llm.router import LLMRouter
from app.memory.adr import EnforceRules
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.gates.g0 import PolicyGate
from app.pipeline.gates.g1_build import BuildGate
from app.pipeline.gates.g2_tests import TestsGate
from app.pipeline.gates.g2m_mutation import MutationGate
from app.pipeline.gates.g2r_regression import RegressionCache, RegressionGate
from app.pipeline.gates.g3_sast import SastGate
from app.pipeline.gates.g4_secrets import SecretsGate
from app.pipeline.gates.g5_sca import DependencyChecker, ScaGate
from app.pipeline.gates.g6_audit import AuditGate
from app.pipeline.gates.g6r_redteam import RedTeamGate
from app.pipeline.gates.g7_ui import BaselineStore, UiGate, UiServer
from app.pipeline.gates.g8_sbom import SbomGate
from app.pipeline.report import GATE_ORDER
from app.pipeline.ui_visual import BrowserDriver, PlaywrightDriver, UiExpectation


@dataclass(frozen=True, slots=True)
class GateDeps:
    """Dependencies required by verification gate constructors."""

    router: LLMRouter | None = None
    session_factory: sessionmaker[Session] | Callable[[], Session] | None = None
    contract_loader: Callable[[int], ContractTestSet | None] | None = None
    brain_factory: Callable[[str], BrainStore] | None = None
    parsers: Mapping[str, object] | None = None
    adr_rules_loader: Callable[[str], EnforceRules] | None = None
    architecture_rules: ArchitectureRules | None = None
    dependency_checker: DependencyChecker | None = None
    baseline_store: BaselineStore | None = None
    driver_factory: Callable[[], BrowserDriver] | None = None
    server_factory: Callable[[GateContext], UiServer] | None = None
    sandbox_root: Path | None = None
    sandbox_roots: Sequence[Path] | None = None
    regression_cache: RegressionCache | None = None
    license_policy: LicensePolicy | None = None
    expectation_for: Callable[[ModuleView], UiExpectation] | None = None
    hook_checker: Callable[[GitRepo], list[HookStatus]] | None = None


def build_default_gates(
    deps: GateDeps,
    policy: PolicyConfig,
    settings: Settings,
) -> list[Gate]:
    """Construct the complete suite of verification gates in canonical GATE_ORDER.

    Gates whose policy mode is 'off' are still included so verification reports always
    display every gate with transparent outcome reporting.
    """
    effective_sandbox = deps.sandbox_root or (
        deps.sandbox_roots[0]
        if deps.sandbox_roots
        else Path(tempfile.gettempdir()) / "gladron_sandboxes"
    )

    # G0: PolicyGate
    adr_rules = deps.adr_rules_loader or (lambda _pid: EnforceRules())
    parsers_map = cast(Mapping[str, tree_sitter.Parser] | None, deps.parsers)
    g0 = PolicyGate(
        adr_rules=adr_rules,
        architecture=deps.architecture_rules,
        parsers=parsers_map,
        hook_checker=deps.hook_checker,
    )

    # G1: BuildGate
    g1 = BuildGate()

    # G2: TestsGate
    g2 = TestsGate()

    # G2R: RegressionGate
    if deps.session_factory is not None:
        session_factory = deps.session_factory
    else:
        engine = make_engine()
        session_factory = make_session_factory(engine)

    contract_loader = deps.contract_loader or (lambda _: None)
    g2r = RegressionGate(
        session_factory=session_factory,
        contract_loader=contract_loader,
        cache=deps.regression_cache,
    )

    # G2M: MutationGate (mode from policy.gates.mutation_mode)
    g2m = MutationGate(
        mode=policy.gates.mutation_mode,
        sandbox_root=effective_sandbox,
    )

    # G3: SastGate
    g3 = SastGate()

    # G4: SecretsGate
    g4 = SecretsGate()

    # G5: ScaGate
    licenses = deps.license_policy or policy.licenses
    g5 = ScaGate(
        checker=deps.dependency_checker,
        licenses=licenses,
    )

    # G6: AuditGate
    g6 = AuditGate(router=deps.router)

    # G6R: RedTeamGate (mode from policy.gates.red_team_mode)
    g6r = RedTeamGate(
        router=deps.router,
        mode=policy.gates.red_team_mode,
        sandbox_root=effective_sandbox,
        parsers=deps.parsers,
    )

    # G7: UiGate (mode from policy.gates.ui_visual)
    brain_root = getattr(settings, "brain_root", effective_sandbox / "brain")
    brain_for = deps.brain_factory or (lambda proj: BrainStore(brain_root / proj))
    baseline_store = deps.baseline_store or BaselineStore(brain_for("default"))
    driver_factory = deps.driver_factory or PlaywrightDriver
    server_factory = deps.server_factory or (
        lambda ctx: UiServer(
            worktree=ctx.worktree,
            runner=ctx.run,
            build_cmd=ctx.stack.build_cmds[0] if ctx.stack.build_cmds else (),
            serve_cmd=("npm", "run", "preview", "--", "--host", "127.0.0.1", "--strictPort"),
        )
    )
    expectation_for = deps.expectation_for or (lambda _: UiExpectation(selectors=()))
    g7 = UiGate(
        mode=policy.gates.ui_visual,
        driver_factory=driver_factory,
        server_factory=server_factory,
        baselines=baseline_store,
        expectation_for=expectation_for,
    )

    # G8: SbomGate
    g8 = SbomGate(
        licenses=licenses,
        brain_for=brain_for,
    )

    gates: list[Gate] = [g0, g1, g2, g2r, g2m, g3, g4, g5, g6, g6r, g7, g8]
    return sorted(gates, key=lambda g: GATE_ORDER.get(g.id, 999))


def gate_requirements(gates: Sequence[Gate]) -> dict[GateId, bool]:
    """Map each gate to its required (blocking) status."""
    return {g.id: g.required for g in gates}


def describe_gates(gates: Sequence[Gate]) -> list[dict[str, object]]:
    """Produce human and UI readable descriptions of each gate in the sequence."""
    return [
        {
            "id": g.id.value if hasattr(g.id, "value") else str(g.id),
            "required": g.required,
            "name": g.__class__.__name__,
            "class_name": g.__class__.__name__,
        }
        for g in gates
    ]
