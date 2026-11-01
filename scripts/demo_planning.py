"""Demonstration script for Gladron Core planning and inception subsystem."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
import sys
import tempfile

from sqlalchemy import select

backend_dir = Path(__file__).resolve().parents[1] / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.core.config import LicensePolicy, SupplyChainPolicy, ensure_data_dirs  # noqa: E402
from app.core.enums import AutonomyMode, ModuleKind, ModuleStatus  # noqa: E402
from app.db import models_core  # noqa: E402
from app.db.migrate import run_migrations  # noqa: E402
from app.db.session import make_engine, make_session_factory, session_scope  # noqa: E402
from app.llm.contract_tests import (  # noqa: E402
    ContractTestFile,
    ContractTestSet,
    save_contract_tests,
)
from app.llm.decomposer import Decomposer  # noqa: E402
from app.llm.inception import InceptionPipeline  # noqa: E402
from app.llm.inception_interview import DecisionStore  # noqa: E402
from app.llm.inception_stack import (  # noqa: E402
    AxisAssessment,
    Evidence,
    StackAssessment,
    StackChallengeReport,
)
from app.llm.plan import (  # noqa: E402
    Plan,
    PlanModule,
    approve_plan,
    module_view_from,
    persist_plan,
    validate_plan,
)
from app.llm.preflight import run_preflight  # noqa: E402
from app.llm.prompts import FixReport, PromptCompiler  # noqa: E402
from app.memory.actor import UserActor  # noqa: E402
from app.memory.adr import AdrService  # noqa: E402
from app.memory.brain_store import make_brain_for  # noqa: E402
from app.memory.context_builder import ContextBuilder  # noqa: E402
from app.memory.providers import default_providers  # noqa: E402
from app.techintel.registries.advisories import OsvVuln  # noqa: E402
from app.techintel.registries.github import RepoInfo  # noqa: E402
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease  # noqa: E402
from app.techintel.resolver import ResolveContext  # noqa: E402
from app.techintel.tech_lock import load_lock  # noqa: E402

PROJECT_ID = "0123456789abcdef0123456789abcdef"


class FakeMetadata:
    """In-memory metadata provider returning pure wheels for dependencies."""

    def pypi(self, name: str) -> PypiProject | None:
        name_lower = name.lower()
        rel = PypiRelease(
            version="1.0.0",
            files=[
                PypiFile(
                    filename=f"{name_lower}-1.0.0-py3-none-any.whl",
                    packagetype="bdist_wheel",
                    upload_time=datetime(2026, 1, 1, tzinfo=UTC),
                    yanked=False,
                )
            ],
        )
        return PypiProject(
            name=name_lower,
            summary=f"Package {name_lower}",
            license="MIT",
            releases={"1.0.0": rel},
            latest="1.0.0",
        )

    def npm(self, name: str) -> None:
        _ = name

    def osv(self, ecosystem: str, name: str, version: str) -> list[OsvVuln]:
        _ = (ecosystem, name, version)
        return []

    def repo_for(self, urls: Mapping[str, str | None]) -> RepoInfo | None:
        _ = urls
        return RepoInfo(
            full_name="demo/repo",
            stars=500,
            archived=False,
            pushed_at=datetime(2026, 1, 1, tzinfo=UTC),
            default_branch="main",
            license_spdx="MIT",
        )

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        _ = (ecosystem, name, version)
        return 1


class FakeChallenger:
    """Deterministic challenger returning configured stack challenge assessment."""

    def __init__(self, report: StackChallengeReport) -> None:
        self.report = report

    async def challenge(
        self,
        project_id: str,
        spec: str,
        *,
        deep: bool = False,
    ) -> StackChallengeReport:
        _ = (project_id, spec, deep)
        return self.report


async def main() -> int:
    """Execute end-to-end planning and inception demo walkthrough."""
    current_step = "setup"
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_path = Path(tmp_dir)
            data_dirs = ensure_data_dirs(temp_path / "data")
            run_migrations(data_dirs.db_path)
            engine = make_engine(data_dirs.db_path)
            try:
                session_factory = make_session_factory(engine)

                repo_dir = temp_path / "repo"
                repo_dir.mkdir(parents=True, exist_ok=True)
                pyproject_file = repo_dir / "pyproject.toml"
                pyproject_file.write_text("[project]\nname = 'demo-repo'\n", encoding="utf-8")

                spec_text = (
                    "# Demo Specification\n\n"
                    "Architecture using Redis for queuing, FastAPI for HTTP, and native-crypto for signing.\n"
                )

                with session_scope(session_factory) as s:
                    p = models_core.Project(
                        id=PROJECT_ID,
                        name="Planning Demo Project",
                        target_repo_path=str(repo_dir),
                        base_branch="main",
                        spec_markdown=spec_text,
                        settings_json={},
                    )
                    s.add(p)

                # Step 1: Inception on Redis + FastAPI + native-crypto
                current_step = "inception_start"
                print("=== Step 1: Inception Stack Challenge ===")
                assessments = [
                    StackAssessment(
                        name="redis",
                        kind="service",
                        ops_overhead=AxisAssessment(
                            rating="HIGH",
                            rationale="External Redis daemon required",
                            evidence=[Evidence(kind="ops", detail="External service process")],
                        ),
                        windows_compat=AxisAssessment(
                            rating="MEDIUM",
                            rationale="No native Windows binary",
                            evidence=[],
                        ),
                        attack_surface=AxisAssessment(
                            rating="LOW",
                            rationale="Standard service footprint",
                            evidence=[],
                        ),
                        footprint=AxisAssessment(
                            rating="LOW",
                            rationale="Standard memory broker",
                            evidence=[],
                        ),
                        recommendation="consider_alternative",
                        alternatives=["sqlite"],
                    ),
                    StackAssessment(
                        name="fastapi",
                        kind="framework",
                        ops_overhead=AxisAssessment(
                            rating="LOW",
                            rationale="In-process ASGI application",
                            evidence=[],
                        ),
                        windows_compat=AxisAssessment(
                            rating="LOW",
                            rationale="Pure Python framework",
                            evidence=[],
                        ),
                        attack_surface=AxisAssessment(
                            rating="LOW",
                            rationale="Modern maintained framework",
                            evidence=[],
                        ),
                        footprint=AxisAssessment(
                            rating="LOW",
                            rationale="Lightweight distribution",
                            evidence=[Evidence(kind="footprint", detail="500000 bytes")],
                        ),
                        recommendation="keep",
                        alternatives=[],
                    ),
                    StackAssessment(
                        name="native-crypto",
                        kind="library",
                        ops_overhead=AxisAssessment(
                            rating="LOW",
                            rationale="In-process library",
                            evidence=[],
                        ),
                        windows_compat=AxisAssessment(
                            rating="HIGH",
                            rationale="Requires native MSVC compilation",
                            evidence=[Evidence(kind="windows_compat", detail="native build required")],
                        ),
                        attack_surface=AxisAssessment(
                            rating="LOW",
                            rationale="Standard cryptographic bindings",
                            evidence=[],
                        ),
                        footprint=AxisAssessment(
                            rating="MEDIUM",
                            rationale="Includes native build toolchain",
                            evidence=[Evidence(kind="footprint", detail="1200000 bytes")],
                        ),
                        recommendation="replace",
                        alternatives=["cryptography"],
                    ),
                ]

                challenge_report = StackChallengeReport(
                    assessments=assessments,
                    generated_at="2026-11-01T21:00:00Z",
                    notes=["Inception technology assessment completed."],
                )

                brain_for = make_brain_for(data_dirs.projects)
                adrs = AdrService(session_factory, brain_for=brain_for)
                decisions = DecisionStore(session_factory)
                metadata = FakeMetadata()

                pipeline = InceptionPipeline(
                    challenger=FakeChallenger(challenge_report),  # type: ignore[arg-type]
                    decisions=decisions,
                    adrs=adrs,
                    metadata=metadata,  # type: ignore[arg-type]
                    lock_path_for=lambda pid: data_dirs.projects / pid / "tech-lock.json",
                    context_for=lambda pid: ResolveContext(
                        policy=SupplyChainPolicy(),
                        licenses=LicensePolicy(),
                    ),
                    policy_sha256="0" * 64,
                    session_factory=session_factory,
                )

                res1 = await pipeline.run(
                    PROJECT_ID,
                    spec_text,
                    mode=AutonomyMode.COLLABORATIVE_PARTNER,
                )

                print("Stack challenge ratings:")
                for a in res1.report.assessments if res1.report else []:
                    print(
                        f"  {a.name}: recommendation={a.recommendation} "
                        f"(ops={a.ops_overhead.rating}, win={a.windows_compat.rating}, "
                        f"attack={a.attack_surface.rating}, foot={a.footprint.rating})"
                    )

                print(f"Pending forks count: {len(res1.pending_forks)}")
                for f in res1.pending_forks:
                    print(f"  Fork {f.id}: {f.question}")

                replace_fork = next(
                    (f for f in res1.pending_forks if "native" in f.id or "replace" in f.id),
                    None,
                )
                if replace_fork is None:
                    raise RuntimeError("Expected pending replace fork for native-crypto")

                # Step 2: Answer replace fork as user and rerun pipeline
                current_step = "inception_answer"
                print("\n=== Step 2: Answer Replace Fork ===")
                safe_opt = next(o for o in replace_fork.options if o.id != "keep")
                user_actor = UserActor(name="local-user", channel="cli")
                pipeline.answer(
                    PROJECT_ID,
                    replace_fork.id,
                    safe_opt.id,
                    actor=user_actor,
                    note="Select pure-python alternative for Windows compatibility.",
                )

                res2 = await pipeline.run(
                    PROJECT_ID,
                    spec_text,
                    mode=AutonomyMode.COLLABORATIVE_PARTNER,
                )
                print(f"Inception status: {res2.status}")
                print(f"Generated ADR keys: {list(res2.adr_keys)}")
                print(f"Tech-lock path: {res2.lock_path}")
                if res2.status != "awaiting_plan_approval":
                    raise RuntimeError(f"Expected awaiting_plan_approval, got {res2.status}")

                # Step 3: Decompose 3-module report, validate, and approve
                current_step = "decompose_and_approve"
                print("\n=== Step 3: Architecture Decomposition & Approval ===")
                m0 = PlanModule(
                    title="Contract Phase",
                    kind=ModuleKind.CONTRACT,
                    description="Core interface schemas, boundary types, and API contract specifications.",
                    acceptance_criteria=[
                        "Module 0 defines type contracts and returns frozen schema definitions."
                    ],
                    allowed_paths=["contracts/**"],
                    allowed_dependencies=["fastapi"],
                    depends_on=[],
                    risk_tags=[],
                )
                m1 = PlanModule(
                    title="Domain Core Logic",
                    kind=ModuleKind.FEATURE,
                    description="Core domain models, state management, and business logic execution.",
                    acceptance_criteria=[
                        "Module 1 creates domain entities and validates schema constraints."
                    ],
                    allowed_paths=["src/core/**"],
                    allowed_dependencies=["fastapi"],
                    depends_on=[0],
                    risk_tags=["logic"],
                )
                m2 = PlanModule(
                    title="API Endpoints",
                    kind=ModuleKind.FEATURE,
                    description="HTTP endpoints and external interaction interfaces.",
                    acceptance_criteria=[
                        "Module 2 responds with JSON payloads and rejects invalid requests."
                    ],
                    allowed_paths=["src/api/**"],
                    allowed_dependencies=["fastapi"],
                    depends_on=[1],
                    risk_tags=["api"],
                )
                plan = Plan(modules=[m0, m1, m2])
                problems = validate_plan(plan, known_dependencies=["fastapi", "cryptography"])
                if not problems:
                    print("problems = none")
                else:
                    print(f"problems = {[p.code for p in problems]}")
                    raise RuntimeError("Unexpected plan validation problems")

                module_ids = persist_plan(session_factory, PROJECT_ID, plan)
                ready_count = approve_plan(session_factory, PROJECT_ID, actor=user_actor)
                print(f"Plan approved; ready modules count: {ready_count}")

                with session_scope(session_factory) as s:
                    ready_mods = s.scalars(
                        select(models_core.Module).where(
                            models_core.Module.project_id == PROJECT_ID,
                            models_core.Module.status == ModuleStatus.READY,
                        )
                    ).all()
                    for rm in ready_mods:
                        print(f"  READY module: {rm.order_index} - {rm.title} ({rm.id})")

                # Step 4: Generate fake contract tests and persist to brain
                current_step = "contract_tests"
                print("\n=== Step 4: Contract Tests Generation ===")
                test_content = (
                    "from __future__ import annotations\n\n"
                    "def test_contract_types() -> None:\n"
                    "    assert True\n"
                )
                c_test_set = ContractTestSet(
                    files=(
                        ContractTestFile(
                            path="tests/contract/test_mod_0_contracts.py",
                            content=test_content,
                        ),
                    ),
                    module_order=0,
                )
                brain = brain_for(PROJECT_ID)
                written_test_paths = save_contract_tests(brain, 0, c_test_set)
                print(f"Contract test files written to brain: {written_test_paths}")

                # Step 5: Compile task prompt for module 1
                current_step = "task_prompt"
                print("\n=== Step 5: Task Prompt Compilation ===")
                providers = default_providers(
                    brain_for=brain_for,
                    adrs=adrs,
                    session_factory=session_factory,
                    protected_paths=lambda mid: (),
                )
                context_builder = ContextBuilder(providers)
                compiler = PromptCompiler(
                    builder=context_builder,
                    session_factory=session_factory,
                )
                mod_1_id = module_ids[1]
                compiled_task = compiler.build_task_prompt(
                    PROJECT_ID,
                    mod_1_id,
                    attempt=1,
                )
                print(f"Task prompt tokens: {compiled_task.tokens}")
                print("First 15 lines of task prompt:")
                for line in compiled_task.text.splitlines()[:15]:
                    print(f"  {line}")

                # Step 6: Build fix prompts for levels 2–5
                current_step = "fix_prompts"
                print("\n=== Step 6: Fix Prompt Headers (Levels 2–5) ===")
                for lvl in (2, 3, 4, 5):
                    canned = FixReport(
                        findings_markdown="[DEMO] Unit test assertion error on boundary test.",
                        test_output_tail="[DEMO] AssertionError: expected 200 got 500",
                        forensic=None,
                        lessons=(),
                        do_not=(),
                        whisper=None,
                        preserve_note="Keep existing behaviors intact.",
                    )
                    compiled_fix = compiler.build_fix_prompt(
                        PROJECT_ID,
                        mod_1_id,
                        attempt=lvl,
                        ladder_level=lvl,
                        report=canned,
                    )
                    first_line = compiled_fix.text.splitlines()[0]
                    print(f"Level {lvl}: {first_line}")

                # Step 7: Run preflight verification
                current_step = "preflight"
                print("\n=== Step 7: Preflight Verification ===")
                with session_scope(session_factory) as s:
                    mod_row = s.get(models_core.Module, mod_1_id)
                    if mod_row is None:
                        raise RuntimeError(f"Module {mod_1_id} not found")
                    mod_view = module_view_from(mod_row)

                # Mark dependency (mod 0) passed for preflight
                with session_scope(session_factory) as s:
                    m0_row = s.get(models_core.Module, module_ids[0])
                    if m0_row is not None:
                        m0_row.status = ModuleStatus.PASSED
                        s.commit()

                loaded_lock = load_lock(res2.lock_path) if res2.lock_path else None
                preflight_rep = run_preflight(
                    module=mod_view,
                    dependency_statuses={module_ids[0]: ModuleStatus.PASSED},
                    graph=None,
                    repo=repo_dir,
                    tech_lock=loaded_lock,
                    contract_tests=c_test_set,
                    frozen_paths=("contracts/**",),
                    open_arr_count=0,
                    prompt_tokens=compiled_task.tokens,
                    budget_tokens=24000,
                    referenced_names=(),
                )
                print(f"Preflight overall passed: {preflight_rep.passed}")
                failed_rules = {f.rule_id for f in preflight_rep.findings}
                print("Preflight check results:")
                for check in preflight_rep.checks_run:
                    status_str = "FAIL" if check in failed_rules else "PASS"
                    print(f"  {check}: {status_str}")
            finally:
                engine.dispose()

        print("\nDEMO OK")
        return 0

    except Exception as exc:
        print(f"\nDEMO FAILED: {current_step} ({exc})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
