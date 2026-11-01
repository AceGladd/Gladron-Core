"""Tests for planning API router, inception, decomposition, ARRs, slicing, and prompts."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.planning import build_planning_router
from app.core.auth import TokenAuth
from app.core.config import LicensePolicy, Settings, SupplyChainPolicy, ensure_data_dirs
from app.core.enums import ModuleKind, ModuleStatus
from app.core.errors import AuthError
from app.core.ids import new_id
from app.db import models_core
from app.db.migrate import run_migrations
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.contract_tests import (
    ContractTestFile,
    ContractTestGenerator,
    ContractTestSet,
    Stack,
    load_contract_tests,
    save_contract_tests,
)
from app.llm.contracts import ArrService
from app.llm.decomposer import Decomposer, DecomposeResult
from app.llm.inception import InceptionPipeline
from app.llm.inception_interview import DecisionStore
from app.llm.inception_stack import (
    AxisAssessment,
    Evidence,
    StackAssessment,
    StackChallenger,
    StackChallengeReport,
)
from app.llm.plan import (
    ModuleView,
    Plan,
    PlanModule,
    PlanProblem,
)
from app.llm.prompts import PromptCompiler
from app.llm.slicer import SliceProposal, Slicer
from app.main import create_app
from app.memory.actor import UserActor
from app.memory.adr import AdrService
from app.memory.brain_store import BrainStore, make_brain_for
from app.memory.context_builder import ContextBuilder
from app.memory.providers import default_providers
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease
from app.techintel.resolver import ResolveContext

PID: Final[str] = "11111111111111111111111111111111"
UNKNOWN_PID: Final[str] = "99999999999999999999999999999999"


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
            full_name="test/repo",
            stars=100,
            archived=False,
            pushed_at=datetime(2026, 1, 1, tzinfo=UTC),
            default_branch="main",
            license_spdx="MIT",
        )

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        _ = (ecosystem, name, version)
        return 1


class FakeChallenger:
    """Deterministic challenger fake returning configured stack assessments."""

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


class FakeDecomposer:
    """Deterministic decomposer returning a preset Plan and diagnostics."""

    def __init__(self, plan: Plan, problems: Sequence[PlanProblem] = ()) -> None:
        self.plan = plan
        self.problems = tuple(problems)

    async def decompose(
        self,
        project_id: str,
        spec_markdown: str,
        *,
        known_dependencies: Sequence[str],
    ) -> DecomposeResult:
        _ = (project_id, spec_markdown, known_dependencies)
        return DecomposeResult(
            plan=self.plan,
            problems=self.problems,
            rounds=1,
            used_llm=False,
            notes=(),
        )


class FakeSlicer:
    """Mock slicer recording actor and applying split child modules."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory
        self.last_actor: UserActor | None = None
        self.last_auto_slice: bool | None = None

    async def propose(
        self,
        project_id: str,
        module_id: str,
        reason: str,
    ) -> SliceProposal:
        _ = project_id
        child1 = PlanModule(
            title="Child Module 1",
            kind=ModuleKind.FEATURE,
            description="Child module 1 logic description.",
            acceptance_criteria=["Child 1 handles request parsing and validates payload."],
            allowed_paths=["src/child1/**"],
            allowed_dependencies=["fastapi"],
            depends_on=[],
            risk_tags=[],
        )
        child2 = PlanModule(
            title="Child Module 2",
            kind=ModuleKind.FEATURE,
            description="Child module 2 logic description.",
            acceptance_criteria=["Child 2 responds with JSON result and emits event."],
            allowed_paths=["src/child2/**"],
            allowed_dependencies=["fastapi"],
            depends_on=[0],
            risk_tags=[],
        )
        return SliceProposal(
            parent_id=module_id,
            children=[child1, child2],
            reasons=[reason],
        )

    def apply(
        self,
        project_id: str,
        proposal: SliceProposal,
        *,
        actor: UserActor | None,
        auto_slice: bool,
    ) -> list[str]:
        self.last_actor = actor
        self.last_auto_slice = auto_slice
        if not auto_slice and actor is None:
            raise AuthError("apply requires an authenticated user actor unless auto_slice is True")

        with session_scope(self.session_factory) as s:
            created_ids: list[str] = []
            for idx, c in enumerate(proposal.children):
                cid = new_id()
                created_ids.append(cid)
                mod = models_core.Module(
                    id=cid,
                    project_id=project_id,
                    order_index=10 + idx,
                    title=c.title,
                    kind=c.kind,
                    status=ModuleStatus.PENDING,
                    description=c.description,
                    acceptance_criteria=list(c.acceptance_criteria),
                    allowed_paths=list(c.allowed_paths),
                    allowed_dependencies=list(c.allowed_dependencies),
                    risk_tags=list(c.risk_tags),
                )
                s.add(mod)
            s.commit()
            return created_ids


class FakeContractTestGenerator:
    """Mock contract test generator saving deterministic contract tests to brain."""

    def __init__(self, brain_for: Callable[[str], BrainStore]) -> None:
        self.brain_for = brain_for
        self.last_stack: Stack | None = None

    async def generate(
        self,
        project_id: str,
        module: ModuleView,
        stack: Stack,
        *,
        interface_skeleton: str = "",
    ) -> ContractTestSet:
        _ = interface_skeleton
        self.last_stack = stack
        test_set = ContractTestSet(
            files=(
                ContractTestFile(
                    path=f"tests/contract/test_mod_{module.order_index}_contracts.py",
                    content="def test_contract() -> None:\n    assert True\n",
                ),
            ),
            module_order=module.order_index,
        )
        self.save(self.brain_for(project_id), project_id, module.order_index, test_set)
        return test_set

    def save(
        self,
        brain: BrainStore,
        project_id: str,
        module_order: int,
        tests: ContractTestSet,
    ) -> list[str]:
        _ = project_id
        return save_contract_tests(brain, module_order, tests)

    def load(
        self,
        brain: BrainStore,
        module_order: int,
    ) -> ContractTestSet | None:
        return load_contract_tests(brain, module_order)


class PlanningEnv:
    """Consolidated test environment holder for planning API router testing."""

    def __init__(
        self,
        client: TestClient,
        session_factory: sessionmaker[Session],
        slicer: FakeSlicer,
        contract_tests: FakeContractTestGenerator,
        mid_contract: str,
        mid_feature: str,
        token: str,
    ) -> None:
        self.client = client
        self.session_factory = session_factory
        self.slicer = slicer
        self.contract_tests = contract_tests
        self.mid_contract = mid_contract
        self.mid_feature = mid_feature
        self.auth_headers = {"Authorization": f"Bearer {token}"}


@pytest.fixture
def env(tmp_path: Path) -> Generator[PlanningEnv, None, None]:
    """Initialize SQLite database, project repositories, and FastAPI TestClient."""
    data_dirs = ensure_data_dirs(tmp_path / "data")
    run_migrations(data_dirs.db_path)
    engine = make_engine(data_dirs.db_path)
    session_factory = make_session_factory(engine)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")

    mid_contract = "mod-0-contract"
    mid_feature = "mod-1-feature"

    with session_scope(session_factory) as s:
        p = models_core.Project(
            id=PID,
            name="Test Planning Project",
            target_repo_path=str(repo_dir),
            base_branch="main",
            spec_markdown="# Initial Spec\nFastAPI and native-crypto signing.",
            settings_json={},
        )
        s.add(p)

        m0 = models_core.Module(
            id=mid_contract,
            project_id=PID,
            order_index=0,
            title="Contract Module",
            kind=ModuleKind.CONTRACT,
            status=ModuleStatus.PENDING,
            description="Interface schemas.",
            acceptance_criteria=["Module 0 defines type contracts."],
            allowed_paths=["contracts/**"],
            allowed_dependencies=["fastapi"],
            risk_tags=[],
        )
        s.add(m0)

        m1 = models_core.Module(
            id=mid_feature,
            project_id=PID,
            order_index=1,
            title="Feature Logic",
            kind=ModuleKind.FEATURE,
            status=ModuleStatus.PENDING,
            description="Feature business logic.",
            acceptance_criteria=["Module 1 processes records."],
            allowed_paths=["src/feature/**"],
            allowed_dependencies=["fastapi"],
            risk_tags=["logic"],
        )
        s.add(m1)

    brain_for = make_brain_for(data_dirs.projects)
    adrs = AdrService(session_factory, brain_for=brain_for)
    decisions = DecisionStore(session_factory)

    assessments = [
        StackAssessment(
            name="fastapi",
            kind="framework",
            ops_overhead=AxisAssessment(rating="LOW", rationale="pure python", evidence=[]),
            windows_compat=AxisAssessment(rating="LOW", rationale="windows ok", evidence=[]),
            attack_surface=AxisAssessment(rating="LOW", rationale="clean", evidence=[]),
            footprint=AxisAssessment(rating="LOW", rationale="compact", evidence=[]),
            recommendation="keep",
            alternatives=[],
        ),
        StackAssessment(
            name="native-crypto",
            kind="library",
            ops_overhead=AxisAssessment(rating="LOW", rationale="lib", evidence=[]),
            windows_compat=AxisAssessment(
                rating="HIGH",
                rationale="requires compiler",
                evidence=[Evidence(kind="windows_compat", detail="native build required")],
            ),
            attack_surface=AxisAssessment(rating="LOW", rationale="clean", evidence=[]),
            footprint=AxisAssessment(rating="MEDIUM", rationale="toolchain required", evidence=[]),
            recommendation="replace",
            alternatives=["cryptography"],
        ),
    ]
    report = StackChallengeReport(
        assessments=assessments,
        generated_at="2026-11-01T21:00:00Z",
        notes=["Challenge completed."],
    )
    pipeline = InceptionPipeline(
        challenger=cast(StackChallenger, FakeChallenger(report)),
        decisions=decisions,
        adrs=adrs,
        metadata=FakeMetadata(),
        lock_path_for=lambda pid: data_dirs.projects / pid / "tech-lock.json",
        context_for=lambda pid: ResolveContext(
            policy=SupplyChainPolicy(),
            licenses=LicensePolicy(),
        ),
        policy_sha256="0" * 64,
        session_factory=session_factory,
    )

    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Module",
                kind=ModuleKind.CONTRACT,
                description="Core interface schemas and type definitions.",
                acceptance_criteria=["Module 0 defines type contracts."],
                allowed_paths=["contracts/**"],
                allowed_dependencies=["fastapi"],
                depends_on=[],
                risk_tags=[],
            ),
            PlanModule(
                title="Feature Logic",
                kind=ModuleKind.FEATURE,
                description="Core domain logic and data transformations.",
                acceptance_criteria=["Module 1 processes records and verifies schema."],
                allowed_paths=["src/feature/**"],
                allowed_dependencies=["fastapi"],
                depends_on=[0],
                risk_tags=["logic"],
            ),
        ]
    )
    decomposer = FakeDecomposer(plan)
    arr_service = ArrService(session_factory, adrs=adrs)
    slicer = FakeSlicer(session_factory)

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
    contract_tests = FakeContractTestGenerator(brain_for)

    token_auth = TokenAuth()
    router = build_planning_router(
        token_auth=token_auth,
        pipeline=pipeline,
        decomposer=cast(Decomposer, decomposer),
        arr=arr_service,
        slicer=cast(Slicer, slicer),
        compiler=compiler,
        contract_tests=cast(ContractTestGenerator, contract_tests),
        session_factory=session_factory,
        known_dependencies_for=lambda pid: ["fastapi", "cryptography"],
    )

    settings = Settings()
    app = create_app(settings=settings, token_auth=token_auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    try:
        yield PlanningEnv(
            client=client,
            session_factory=session_factory,
            slicer=slicer,
            contract_tests=contract_tests,
            mid_contract=mid_contract,
            mid_feature=mid_feature,
            token=token_auth.token,
        )
    finally:
        engine.dispose()


def test_routes_require_authentication(env: PlanningEnv) -> None:
    """Verify that all planning API endpoints reject requests missing authorization tokens."""
    unauthed_cases: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", f"/api/projects/{PID}/inception/start", {"spec": "test"}),
        ("GET", f"/api/projects/{PID}/inception/status", None),
        ("POST", f"/api/projects/{PID}/inception/answer", {"fork_id": "f", "option_id": "o"}),
        ("POST", f"/api/projects/{PID}/decompose", None),
        ("GET", f"/api/projects/{PID}/plan", None),
        ("PUT", f"/api/projects/{PID}/plan/modules/{env.mid_contract}", {"title": "new"}),
        ("POST", f"/api/projects/{PID}/plan/approve", None),
        ("GET", f"/api/projects/{PID}/arrs", None),
        (
            "POST",
            f"/api/projects/{PID}/arrs",
            {
                "kind": "contract",
                "target": "c",
                "title": "t",
                "justification": "j",
                "proposed_diff": "d",
            },
        ),
        ("POST", f"/api/projects/{PID}/arrs/dummy/approve", {}),
        ("POST", f"/api/projects/{PID}/arrs/dummy/reject", {}),
        ("POST", f"/api/projects/{PID}/modules/{env.mid_feature}/slice/propose", {"reason": "big"}),
        ("POST", f"/api/projects/{PID}/slice/apply", {"children": []}),
        ("GET", f"/api/projects/{PID}/modules/{env.mid_feature}/preview-prompt", None),
        ("GET", f"/api/projects/{PID}/modules/{env.mid_contract}/contract-tests", None),
        ("POST", f"/api/projects/{PID}/modules/{env.mid_contract}/contract-tests/generate", {}),
    ]

    for method, path, json_body in unauthed_cases:
        if method == "GET":
            resp = env.client.get(path)
        elif method == "POST":
            resp = env.client.post(path, json=json_body)
        elif method == "PUT":
            resp = env.client.put(path, json=json_body)
        else:
            continue
        assert resp.status_code == 401, f"{method} {path} expected 401, got {resp.status_code}"


def test_unknown_project_returns_404(env: PlanningEnv) -> None:
    """Verify that accessing endpoints with a non-existent project returns 404."""
    resp = env.client.get(f"/api/projects/{UNKNOWN_PID}/plan", headers=env.auth_headers)
    assert resp.status_code == 404


def test_inception_flow(env: PlanningEnv) -> None:
    """Verify inception start, status, and answer routes."""
    start_resp = env.client.post(
        f"/api/projects/{PID}/inception/start",
        headers=env.auth_headers,
        json={
            "spec": "# New Spec\nFastAPI and native-crypto.",
            "mode": "collaborative_partner",
            "deep": False,
        },
    )
    assert start_resp.status_code == 200
    data = start_resp.json()
    assert data["status"] == "needs_decision"
    assert len(data["pending_forks"]) > 0

    # Verify spec was updated on project
    with session_scope(env.session_factory) as s:
        p = s.get(models_core.Project, PID)
        assert p is not None
        assert "# New Spec" in p.spec_markdown

    # Check status route
    status_resp = env.client.get(
        f"/api/projects/{PID}/inception/status",
        headers=env.auth_headers,
    )
    assert status_resp.status_code == 200
    st_data = status_resp.json()
    assert st_data["report"] is not None
    assert len(st_data["forks"]) > 0

    # Answer pending fork
    fork = data["pending_forks"][0]
    safe_opt = next(o for o in fork["options"] if o["id"] != "keep")
    ans_resp = env.client.post(
        f"/api/projects/{PID}/inception/answer",
        headers=env.auth_headers,
        json={
            "fork_id": fork["id"],
            "option_id": safe_opt["id"],
            "note": "Resolved with pure alternative.",
        },
    )
    assert ans_resp.status_code == 200
    assert ans_resp.json()["status"] == "ok"

    # Rerun inception to reach awaiting_plan_approval
    rerun_resp = env.client.post(
        f"/api/projects/{PID}/inception/start",
        headers=env.auth_headers,
        json={
            "spec": "# New Spec\nFastAPI and native-crypto.",
            "mode": "collaborative_partner",
            "deep": False,
        },
    )
    assert rerun_resp.status_code == 200
    r_data = rerun_resp.json()
    assert r_data["status"] == "awaiting_plan_approval"
    assert len(r_data["adr_keys"]) > 0
    assert r_data["lock_path"] is not None


def test_decompose_persists_proposed_plan(env: PlanningEnv) -> None:
    """Verify decomposition persists proposed plan and diagnostic problems."""
    decomp_resp = env.client.post(
        f"/api/projects/{PID}/decompose",
        headers=env.auth_headers,
    )
    assert decomp_resp.status_code == 200
    data = decomp_resp.json()
    assert "plan" in data
    assert len(data["plan"]["modules"]) == 2

    # Check GET /plan
    plan_resp = env.client.get(f"/api/projects/{PID}/plan", headers=env.auth_headers)
    assert plan_resp.status_code == 200
    p_data = plan_resp.json()
    assert p_data["state"] == "proposed"
    assert len(p_data["modules"]) == 2
    assert len(p_data["dependencies"]) == 1


def test_plan_edit_and_approve(env: PlanningEnv) -> None:
    """Verify module editing and plan approval transitioning modules to READY."""
    env.client.post(f"/api/projects/{PID}/decompose", headers=env.auth_headers)

    # Get modules to find contract module id
    plan_resp = env.client.get(f"/api/projects/{PID}/plan", headers=env.auth_headers)
    mods = plan_resp.json()["modules"]
    mod0_id = mods[0]["id"]

    # Edit module title
    edit_resp = env.client.put(
        f"/api/projects/{PID}/plan/modules/{mod0_id}",
        headers=env.auth_headers,
        json={"title": "Updated Contract Specifications"},
    )
    assert edit_resp.status_code == 200

    # Verify update
    updated_plan = env.client.get(f"/api/projects/{PID}/plan", headers=env.auth_headers).json()
    assert updated_plan["modules"][0]["title"] == "Updated Contract Specifications"

    # Approve plan
    app_resp = env.client.post(f"/api/projects/{PID}/plan/approve", headers=env.auth_headers)
    assert app_resp.status_code == 200
    assert app_resp.json()["ready_count"] == 1

    # Verify approved state and READY status
    approved_plan = env.client.get(f"/api/projects/{PID}/plan", headers=env.auth_headers).json()
    assert approved_plan["state"] == "approved"
    assert approved_plan["modules"][0]["status"] == "READY"


def test_plan_approve_refused_with_error_problem(env: PlanningEnv) -> None:
    """Verify approval is rejected when unresolved error-level plan diagnostics exist."""
    env.client.post(f"/api/projects/{PID}/decompose", headers=env.auth_headers)

    # Inject an error problem into project plan settings
    with session_scope(env.session_factory) as s:
        p = s.get(models_core.Project, PID)
        assert p is not None
        s_json = dict(p.settings_json)
        plan_cfg = dict(s_json.get("plan", {}))
        plan_cfg["problems"] = [
            {
                "module_index": 0,
                "code": "NO_CONTRACT_FIRST",
                "message": "Missing contract",
                "severity": "error",
            }
        ]
        s_json["plan"] = plan_cfg
        p.settings_json = s_json
        s.commit()

    resp = env.client.post(f"/api/projects/{PID}/plan/approve", headers=env.auth_headers)
    assert resp.status_code == 400


def test_arr_lifecycle(env: PlanningEnv) -> None:
    """Verify listing, opening, approving, and rejecting Architecture Revision Requests."""
    list_resp = env.client.get(f"/api/projects/{PID}/arrs", headers=env.auth_headers)
    assert list_resp.status_code == 200
    assert list_resp.json() == []

    # Open contract ARR
    create_resp = env.client.post(
        f"/api/projects/{PID}/arrs",
        headers=env.auth_headers,
        json={
            "kind": "contract",
            "target": "contracts/models.py",
            "title": "Add optional user metadata field",
            "justification": "Required for downstream audit telemetry.",
            "proposed_diff": "+ metadata: dict[str, str] = {}",
        },
    )
    assert create_resp.status_code == 200
    arr1 = create_resp.json()
    assert arr1["status"].lower() == "open"
    arr1_id = arr1["id"]

    # Filter by status=open
    open_list = env.client.get(f"/api/projects/{PID}/arrs?status=OPEN", headers=env.auth_headers).json()
    assert len(open_list) == 1
    assert open_list[0]["id"] == arr1_id

    # Approve ARR
    app_resp = env.client.post(
        f"/api/projects/{PID}/arrs/{arr1_id}/approve",
        headers=env.auth_headers,
        json={"note": "Approved by tech lead."},
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["status"].lower() == "approved"

    # Open second ARR to reject
    create_resp2 = env.client.post(
        f"/api/projects/{PID}/arrs",
        headers=env.auth_headers,
        json={
            "kind": "contract",
            "target": "contracts/models.py",
            "title": "Remove token field",
            "justification": "Deprecated field removal.",
            "proposed_diff": "- token: str",
        },
    )
    arr2_id = create_resp2.json()["id"]

    rej_resp = env.client.post(
        f"/api/projects/{PID}/arrs/{arr2_id}/reject",
        headers=env.auth_headers,
        json={"note": "Rejected; breaks backwards compatibility."},
    )
    assert rej_resp.status_code == 200
    assert rej_resp.json()["status"].lower() == "rejected"


def test_slice_endpoints(env: PlanningEnv) -> None:
    """Verify module slice propose and apply with both manual UserActor and auto_slice enabled."""
    propose_resp = env.client.post(
        f"/api/projects/{PID}/modules/{env.mid_feature}/slice/propose",
        headers=env.auth_headers,
        json={"reason": "Diff threshold exceeded 800 lines."},
    )
    assert propose_resp.status_code == 200
    prop_data = propose_resp.json()
    assert prop_data["parent_id"] == env.mid_feature
    assert len(prop_data["children"]) == 2

    # 1. Apply with auto_slice=False (requires UserActor, provided by route handler)
    apply_resp1 = env.client.post(
        f"/api/projects/{PID}/slice/apply",
        headers=env.auth_headers,
        json={
            "parent_id": env.mid_feature,
            "children": prop_data["children"],
            "reasons": prop_data["reasons"],
        },
    )
    assert apply_resp1.status_code == 200
    assert len(apply_resp1.json()["module_ids"]) == 2
    actor1: object = env.slicer.last_actor
    assert actor1 is not None
    auto_slice1: object = env.slicer.last_auto_slice
    assert auto_slice1 is False

    # 2. Apply with auto_slice=True (passes actor=None)
    with session_scope(env.session_factory) as s:
        p = s.get(models_core.Project, PID)
        assert p is not None
        s_json = dict(p.settings_json)
        s_json["auto_slice"] = True
        p.settings_json = s_json
        s.commit()

    apply_resp2 = env.client.post(
        f"/api/projects/{PID}/modules/{env.mid_feature}/slice/apply",
        headers=env.auth_headers,
        json={
            "children": prop_data["children"],
            "reasons": ["Automated slice trigger."],
        },
    )
    assert apply_resp2.status_code == 200
    assert len(apply_resp2.json()["module_ids"]) == 2
    actor2: object = env.slicer.last_actor
    assert actor2 is None
    auto_slice2: object = env.slicer.last_auto_slice
    assert auto_slice2 is True


def test_preview_prompt_levels(env: PlanningEnv) -> None:
    """Verify task prompt compilation for level 1 and canned fix prompts for levels 2..5."""
    # Level 1 task prompt
    p1_resp = env.client.get(
        f"/api/projects/{PID}/modules/{env.mid_feature}/preview-prompt?attempt=1&level=1",
        headers=env.auth_headers,
    )
    assert p1_resp.status_code == 200
    d1 = p1_resp.json()
    assert d1["tokens"] > 0
    assert "# TASK:" in d1["text"]

    # Levels 2..5 fix prompts
    for lvl in (2, 3, 4, 5):
        p_resp = env.client.get(
            f"/api/projects/{PID}/modules/{env.mid_feature}/preview-prompt?attempt={lvl}&level={lvl}",
            headers=env.auth_headers,
        )
        assert p_resp.status_code == 200
        dl = p_resp.json()
        assert "[PREVIEW]" in dl["text"]
        if lvl in (2, 3):
            assert "# FIX:" in dl["text"]
        elif lvl == 4:
            assert "# RESTART:" in dl["text"]
        else:
            assert "# MINIMAL:" in dl["text"]

    # Invalid levels
    assert env.client.get(
        f"/api/projects/{PID}/modules/{env.mid_feature}/preview-prompt?level=0",
        headers=env.auth_headers,
    ).status_code in (400, 422)

    assert env.client.get(
        f"/api/projects/{PID}/modules/{env.mid_feature}/preview-prompt?level=6",
        headers=env.auth_headers,
    ).status_code in (400, 422)


def test_contract_tests_endpoints(env: PlanningEnv) -> None:
    """Verify querying and generating contract tests for a module."""
    get_empty = env.client.get(
        f"/api/projects/{PID}/modules/{env.mid_contract}/contract-tests",
        headers=env.auth_headers,
    )
    assert get_empty.status_code == 200
    assert get_empty.json()["files"] == []

    # Generate contract tests defaulting via detect_stack
    gen_resp = env.client.post(
        f"/api/projects/{PID}/modules/{env.mid_contract}/contract-tests/generate",
        headers=env.auth_headers,
        json={},
    )
    assert gen_resp.status_code == 200
    gen_data = gen_resp.json()
    assert len(gen_data["files"]) == 1
    assert "test_mod_0_contracts.py" in gen_data["files"][0]["path"]
    assert env.contract_tests.last_stack == "python-pytest"

    # Query again and verify saved in brain
    get_loaded = env.client.get(
        f"/api/projects/{PID}/modules/{env.mid_contract}/contract-tests",
        headers=env.auth_headers,
    )
    assert get_loaded.status_code == 200
    assert len(get_loaded.json()["files"]) == 1

