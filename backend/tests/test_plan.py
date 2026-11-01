"""Unit and integration tests for architectural plan models, validation, and lifecycle."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus, RunState
from app.core.errors import AuthError, NotFoundError, ValidationFailure
from app.core.ids import new_id
from app.db.base import Base
from app.db.models_core import Module, ModuleDependency, Project
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.plan import (
    ModuleView,
    Plan,
    PlanModule,
    PlanProblem,
    approve_plan,
    edit_module,
    module_view_from,
    persist_plan,
    topological_order,
    validate_plan,
)
from app.memory.actor import UserActor


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """Yield a fresh SQLite database sessionmaker for plan testing."""
    db_file = tmp_path / "plan_test.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


def _create_test_project(factory: sessionmaker[Session], project_id: str | None = None) -> str:
    """Create a minimal project record for testing."""
    p_id = project_id or new_id()
    with session_scope(factory) as session:
        proj = Project(
            id=p_id,
            name="Test Plan Project",
            target_repo_path="/test/repo",
            run_state=RunState.IDLE,
            run_version=0,
            settings_json={},
        )
        session.add(proj)
    return p_id


def _sample_valid_plan() -> Plan:
    """Return a clean 4-module plan with no validation violations."""
    return Plan(
        modules=[
            PlanModule(
                title="Contract Core Interfaces",
                description="Defines core interfaces and type contracts for the application.",
                acceptance_criteria=["Module exports valid types and validates system schemas"],
                allowed_paths=["backend/app/core/contract.py"],
                allowed_dependencies=["fastapi", "pydantic"],
                depends_on=[],
                risk_tags=["logic"],
                kind=ModuleKind.CONTRACT,
                complexity="S",
            ),
            PlanModule(
                title="Authentication Service",
                description="Implements user token authentication and secure vault access.",
                acceptance_criteria=["Function rejects unauthorized requests and validates token"],
                allowed_paths=["backend/app/auth/service.py"],
                allowed_dependencies=["pydantic"],
                depends_on=[0],
                risk_tags=["security", "api"],
                kind=ModuleKind.FEATURE,
                complexity="M",
            ),
            PlanModule(
                title="Database Storage Layer",
                description="Manages transactional persistence for module and project data.",
                acceptance_criteria=["Stores records safely and creates relational indices"],
                allowed_paths=["backend/app/db/storage.py"],
                allowed_dependencies=["sqlalchemy"],
                depends_on=[0],
                risk_tags=["db"],
                kind=ModuleKind.FEATURE,
                complexity="M",
            ),
            PlanModule(
                title="API Gateway Integration",
                description="Coordinates HTTP endpoints, dispatching calls through business logic.",
                acceptance_criteria=["Endpoint returns JSON response and renders schema errors"],
                allowed_paths=["backend/app/api/gateway.py"],
                allowed_dependencies=["fastapi"],
                depends_on=[1, 2],
                risk_tags=["api"],
                kind=ModuleKind.FEATURE,
                complexity="L",
            ),
        ]
    )


# ---------------------------------------------------------------------------
# ModuleView and Projection Tests
# ---------------------------------------------------------------------------


def test_module_view_from_row() -> None:
    """ModuleView correctly projects database Module attributes into immutable form."""
    row = Module(
        id="mod-123",
        order_index=1,
        title="Core Module",
        kind=ModuleKind.CONTRACT,
        description="Core specification contract.",
        acceptance_criteria=["Function returns valid status code"],
        allowed_paths=["src/core.py"],
        allowed_dependencies=["pydantic"],
        risk_tags=["logic"],
    )
    view = module_view_from(row)

    assert isinstance(view, ModuleView)
    assert view.id == "mod-123"
    assert view.order_index == 1
    assert view.title == "Core Module"
    assert view.kind == ModuleKind.CONTRACT
    assert view.description == "Core specification contract."
    assert view.acceptance_criteria == ("Function returns valid status code",)
    assert view.allowed_paths == ("src/core.py",)
    assert view.allowed_dependencies == ("pydantic",)
    assert view.risk_tags == ("logic",)


def test_module_view_from_row_string_kind_and_defaults() -> None:
    """ModuleView handles string kind values and empty/null optional fields gracefully."""
    row = Module(
        id="mod-456",
        order_index=2,
        title="Empty Module",
        kind="feature",  # string value in database
        description=None,
        acceptance_criteria=None,
        allowed_paths=None,
        allowed_dependencies=None,
        risk_tags=None,
    )
    view = module_view_from(row)

    assert view.kind == ModuleKind.FEATURE
    assert view.description == ""
    assert view.acceptance_criteria == ()
    assert view.allowed_paths == ()
    assert view.allowed_dependencies == ()
    assert view.risk_tags == ()


# ---------------------------------------------------------------------------
# PlanModule and Plan Field Validation Tests
# ---------------------------------------------------------------------------


def test_plan_module_validation_acceptance_criteria() -> None:
    """Acceptance criteria must satisfy length and element size constraints."""
    # Too short (< 15 chars)
    with pytest.raises(ValidationError, match=r"15\.\.400"):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Too short"],
            allowed_paths=["src/file.py"],
        )

    # Empty list
    with pytest.raises(ValidationError):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=[],
            allowed_paths=["src/file.py"],
        )

    # Too many (> 12)
    with pytest.raises(ValidationError):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length" for _ in range(13)],
            allowed_paths=["src/file.py"],
        )


def test_plan_module_validation_allowed_paths() -> None:
    """Allowed paths forbid empty paths, absolute paths, drive letters, and '..'."""
    # Empty paths
    with pytest.raises(ValidationError):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=[],
        )

    # Absolute path /
    with pytest.raises(ValidationError, match="must not be absolute"):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=["/etc/passwd"],
        )

    # Drive letter C:
    with pytest.raises(ValidationError, match="drive letters"):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=["C:/Windows/System32"],
        )

    # Parent directory traversal ..
    with pytest.raises(ValidationError, match=r"forbidden '\.\.'"):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=["src/../../secrets.txt"],
        )


def test_plan_module_validation_risk_tags() -> None:
    """Risk tags must be lowercase members of the allowed set."""
    # Uppercase tag
    with pytest.raises(ValidationError, match="Must be lowercase"):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=["src/file.py"],
            risk_tags=["Security"],
        )

    # Unknown tag
    with pytest.raises(ValidationError, match="Must be lowercase and in"):
        PlanModule(
            title="Valid Title",
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=["src/file.py"],
            risk_tags=["nonexistent_tag"],
        )


def test_plan_module_validation_title_and_description_lengths() -> None:
    """Title and description boundaries are strictly enforced."""
    with pytest.raises(ValidationError):
        PlanModule(
            title="AB",  # < 3
            description="A sufficiently detailed description for this module.",
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=["src/file.py"],
        )

    with pytest.raises(ValidationError):
        PlanModule(
            title="Valid Title",
            description="Short",  # < 10
            acceptance_criteria=["Valid testable criterion length"],
            allowed_paths=["src/file.py"],
        )


def test_plan_length_boundaries() -> None:
    """Plan enforces minimum 1 module and maximum 60 modules."""
    with pytest.raises(ValidationError):
        Plan(modules=[])


# ---------------------------------------------------------------------------
# validate_plan Diagnostics (All 10 Problem Codes)
# ---------------------------------------------------------------------------


def test_validate_plan_clean() -> None:
    """A valid plan returns zero diagnostic problems."""
    plan = _sample_valid_plan()
    known = ["fastapi", "pydantic", "sqlalchemy"]
    problems = validate_plan(plan, known_dependencies=known)
    assert problems == []
    dummy = PlanProblem(module_index=0, code="TEST", message="Test problem")
    assert dummy.code == "TEST"


def test_validate_plan_problem_no_contract_first() -> None:
    """Problem NO_CONTRACT_FIRST is emitted when module 0 is not a contract."""
    plan = Plan(
        modules=[
            PlanModule(
                title="First Feature Module",
                description="Implements feature directly without preceding contract.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/feature.py"],
                kind=ModuleKind.FEATURE,
            )
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    assert any(p.code == "NO_CONTRACT_FIRST" and p.module_index == 0 for p in problems)


def test_validate_plan_problem_multiple_contract_after_feature() -> None:
    """Contract after a feature must depend on its predecessor."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Initial",
                description="Initial contract specification.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract1.py"],
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Feature Intermediate",
                description="Intermediate feature implementation.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/feature.py"],
                depends_on=[0],
                kind=ModuleKind.FEATURE,
            ),
            PlanModule(
                title="Contract Secondary",
                description="Second contract module not depending on predecessor 1.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract2.py"],
                depends_on=[0],  # depends on 0, but NOT predecessor 1!
                kind=ModuleKind.CONTRACT,
            ),
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    assert any(p.code == "MULTIPLE_CONTRACT_AFTER_FEATURE" and p.module_index == 2 for p in problems)

    # When it depends on 1, no violation occurs
    plan_fixed = Plan(
        modules=[
            plan.modules[0],
            plan.modules[1],
            PlanModule(
                title="Contract Secondary",
                description="Second contract module depending on predecessor 1.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract2.py"],
                depends_on=[1],
                kind=ModuleKind.CONTRACT,
            ),
        ]
    )
    problems_fixed = validate_plan(plan_fixed, known_dependencies=[])
    assert not any(p.code == "MULTIPLE_CONTRACT_AFTER_FEATURE" for p in problems_fixed)


def test_validate_plan_problem_bad_dependency_index() -> None:
    """Problem BAD_DEPENDENCY_INDEX is emitted for negative, out-of-range, or self references."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Initial",
                description="Initial contract specification.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract.py"],
                depends_on=[0],  # self reference!
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Feature With Negative Dep",
                description="Module specifying a negative dependency index.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/f1.py"],
                depends_on=[-1],
            ),
            PlanModule(
                title="Feature With OOB Dep",
                description="Module specifying an out of bounds dependency index.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/f2.py"],
                depends_on=[99],
            ),
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    bad_dep_problems = [p for p in problems if p.code == "BAD_DEPENDENCY_INDEX"]
    assert len(bad_dep_problems) == 3
    assert {p.module_index for p in bad_dep_problems} == {0, 1, 2}


def test_validate_plan_problem_cycle() -> None:
    """Problem CYCLE is detected when dependency graph contains directed loops."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Core",
                description="Initial contract specification.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract.py"],
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Module Alpha",
                description="Module alpha depending on beta.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/alpha.py"],
                depends_on=[2],
            ),
            PlanModule(
                title="Module Beta",
                description="Module beta depending on alpha.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/beta.py"],
                depends_on=[1],
            ),
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    cycle_problems = [p for p in problems if p.code == "CYCLE"]
    assert len(cycle_problems) >= 1
    assert "cycle" in cycle_problems[0].message.lower()


def test_validate_plan_problem_too_many_large() -> None:
    """Problem TOO_MANY_LARGE triggers when L-complexity modules exceed max_l_modules."""
    modules = [
        PlanModule(
            title=f"Contract or Feature {i}",
            description="A detailed description for module complexity testing.",
            acceptance_criteria=["Function returns valid status code"],
            allowed_paths=[f"src/mod_{i}.py"],
            kind=ModuleKind.CONTRACT if i == 0 else ModuleKind.FEATURE,
            complexity="L",
        )
        for i in range(7)
    ]
    plan = Plan(modules=modules)
    problems = validate_plan(plan, known_dependencies=[], max_l_modules=6)
    assert any(p.code == "TOO_MANY_LARGE" for p in problems)


def test_validate_plan_problem_untestable_criterion() -> None:
    """Problem UNTESTABLE_CRITERION triggers when criterion lacks any testable verb."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Core",
                description="Initial contract specification.",
                acceptance_criteria=[
                    "The system architecture is fast, flexible and robust"  # no testable verb
                ],
                allowed_paths=["src/contract.py"],
                kind=ModuleKind.CONTRACT,
            )
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    assert any(p.code == "UNTESTABLE_CRITERION" and p.module_index == 0 for p in problems)


def test_validate_plan_problem_security_untagged() -> None:
    """Problem SECURITY_UNTAGGED triggers when security keyword appears without security tag."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Core",
                description="Initial contract specification.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract.py"],
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Authentication Service",
                description="Validates user password and manages jwt token lifecycle.",
                acceptance_criteria=["Function rejects invalid token signature"],
                allowed_paths=["src/auth.py"],
                depends_on=[0],
                risk_tags=["api"],  # missing "security"
            ),
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    assert any(p.code == "SECURITY_UNTAGGED" and p.module_index == 1 for p in problems)


def test_validate_plan_problem_unknown_dependency() -> None:
    """Problem UNKNOWN_DEPENDENCY triggers for dependencies not in known_dependencies."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Core",
                description="Initial contract specification.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract.py"],
                allowed_dependencies=["known-dep", "unknown_rogue_package"],
                kind=ModuleKind.CONTRACT,
            )
        ]
    )
    problems = validate_plan(plan, known_dependencies=["KNOWN_DEP"])
    assert any(
        p.code == "UNKNOWN_DEPENDENCY" and "unknown_rogue_package" in p.message
        for p in problems
    )


def test_validate_plan_problem_path_overlap_with_contract() -> None:
    """Problem PATH_OVERLAP_WITH_CONTRACT triggers when non-contract path glob overlaps contract."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Core",
                description="Initial contract specification.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["backend/app/core/contract.py"],
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Feature Overlapping Core",
                description="Feature that improperly modifies contract directory.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["backend/app/core/*"],  # overlaps contract!
                depends_on=[0],
                kind=ModuleKind.FEATURE,
            ),
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    assert any(p.code == "PATH_OVERLAP_WITH_CONTRACT" and p.module_index == 1 for p in problems)


def test_validate_plan_problem_duplicate_title() -> None:
    """Problem DUPLICATE_TITLE triggers when two modules share the same title."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Contract Core",
                description="Initial contract specification.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/contract.py"],
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Contract Core",  # duplicate
                description="Second contract specification with same name.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/other.py"],
                depends_on=[0],
                kind=ModuleKind.CONTRACT,
            ),
        ]
    )
    problems = validate_plan(plan, known_dependencies=[])
    assert any(p.code == "DUPLICATE_TITLE" and p.module_index == 1 for p in problems)


# ---------------------------------------------------------------------------
# topological_order Tests
# ---------------------------------------------------------------------------


def test_topological_order_stable_kahn() -> None:
    """Topological sort breaks ties stably using smallest module index first."""
    # Graph:
    # 0 -> 1, 0 -> 2
    # 1 -> 3
    # 2 -> 3
    # On start, 0 is the only in_degree 0.
    # After 0, both 1 and 2 have in_degree 0. Tie-break must pick 1 before 2!
    plan = Plan(
        modules=[
            PlanModule(
                title="Mod 0",
                description="Module zero initial root.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/m0.py"],
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Mod 1",
                description="Module one child of zero.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/m1.py"],
                depends_on=[0],
            ),
            PlanModule(
                title="Mod 2",
                description="Module two child of zero.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/m2.py"],
                depends_on=[0],
            ),
            PlanModule(
                title="Mod 3",
                description="Module three child of one and two.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/m3.py"],
                depends_on=[1, 2],
            ),
        ]
    )
    order = topological_order(plan)
    assert order == [0, 1, 2, 3]


def test_topological_order_cycle_raises_validation_failure() -> None:
    """Topological order raises ValidationFailure when a cycle is present."""
    plan = Plan(
        modules=[
            PlanModule(
                title="Mod 0",
                description="Module zero in cycle with one.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/m0.py"],
                depends_on=[1],
                kind=ModuleKind.CONTRACT,
            ),
            PlanModule(
                title="Mod 1",
                description="Module one in cycle with zero.",
                acceptance_criteria=["Function returns valid status code"],
                allowed_paths=["src/m1.py"],
                depends_on=[0],
            ),
        ]
    )
    with pytest.raises(ValidationFailure, match="Dependency cycle detected"):
        topological_order(plan)


# ---------------------------------------------------------------------------
# persist_plan Tests
# ---------------------------------------------------------------------------


def test_persist_plan_success_and_replacement(db_session_factory: sessionmaker[Session]) -> None:
    """persist_plan inserts modules, dependencies, updates settings, and replaces prior proposal."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()

    # Initial persist
    mod_ids_1 = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids_1) == 4

    with db_session_factory() as session:
        proj = session.get(Project, p_id)
        assert proj is not None
        plan_meta = proj.settings_json.get("plan", {})
        assert plan_meta.get("state") == "proposed"
        assert plan_meta.get("module_ids") == mod_ids_1

        db_mods = session.scalars(
            select(Module).where(Module.project_id == p_id).order_by(Module.order_index)
        ).all()
        assert len(db_mods) == 4
        # Verify 1-based order index
        assert [m.order_index for m in db_mods] == [1, 2, 3, 4]
        for m in db_mods:
            assert m.status == ModuleStatus.PENDING

        deps = session.scalars(select(ModuleDependency)).all()
        assert len(deps) == 4  # mod 1 -> 0; mod 2 -> 0; mod 3 -> 1; mod 3 -> 2

    # Second persist replaces the PENDING modules
    mod_ids_2 = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids_2) == 4
    assert set(mod_ids_1).isdisjoint(set(mod_ids_2))

    with db_session_factory() as session:
        total_mods = session.scalars(select(Module).where(Module.project_id == p_id)).all()
        assert len(total_mods) == 4
        assert [m.id for m in total_mods] == mod_ids_2


def test_persist_plan_preserves_non_pending_modules(
    db_session_factory: sessionmaker[Session],
) -> None:
    """persist_plan does not delete modules that are in a non-PENDING status."""
    p_id = _create_test_project(db_session_factory)

    with db_session_factory() as session:
        passed_mod = Module(
            id="mod-passed",
            project_id=p_id,
            kind=ModuleKind.CONTRACT,
            order_index=1,
            title="Passed Architecture",
            description="Already implemented module.",
            acceptance_criteria=["Module passes all unit tests"],
            allowed_paths=["src/core.py"],
            status=ModuleStatus.PASSED,
        )
        session.add(passed_mod)
        session.commit()

    plan = _sample_valid_plan()
    mod_ids = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids) == 4

    with db_session_factory() as session:
        passed_check = session.get(Module, "mod-passed")
        assert passed_check is not None
        assert passed_check.status == ModuleStatus.PASSED

        total_mods = session.scalars(select(Module).where(Module.project_id == p_id)).all()
        assert len(total_mods) == 5  # 1 passed + 4 new pending


def test_persist_plan_missing_project(db_session_factory: sessionmaker[Session]) -> None:
    """persist_plan raises NotFoundError if project does not exist."""
    plan = _sample_valid_plan()
    nonexistent = new_id()
    with pytest.raises(NotFoundError, match="not found"):
        persist_plan(db_session_factory, nonexistent, plan)


# ---------------------------------------------------------------------------
# approve_plan Tests
# ---------------------------------------------------------------------------


def test_approve_plan_lifecycle_and_dependencies(db_session_factory: sessionmaker[Session]) -> None:
    """approve_plan activates modules with met dependencies and sets plan state to approved."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    mod_ids = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids) == 4
    actor = UserActor("admin", "api")

    # In _sample_valid_plan:
    # mod 0 has no dependencies -> becomes READY
    # mod 1 depends on mod 0 (PENDING) -> stays PENDING
    # mod 2 depends on mod 0 (PENDING) -> stays PENDING
    # mod 3 depends on 1 and 2 -> stays PENDING
    ready_count = approve_plan(db_session_factory, p_id, actor=actor)
    assert ready_count == 1

    with db_session_factory() as session:
        proj = session.get(Project, p_id)
        assert proj is not None
        assert proj.settings_json["plan"]["state"] == "approved"

        m0 = session.get(Module, mod_ids[0])
        assert m0 is not None and m0.status == ModuleStatus.READY

        m1 = session.get(Module, mod_ids[1])
        assert m1 is not None and m1.status == ModuleStatus.PENDING


def test_approve_plan_requires_user_actor(db_session_factory: sessionmaker[Session]) -> None:
    """approve_plan raises AuthError when actor is not a UserActor."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    persist_plan(db_session_factory, p_id, plan)

    with pytest.raises(AuthError, match="requires an authenticated user"):
        approve_plan(db_session_factory, p_id, actor="not-an-actor")  # type: ignore[arg-type]  # testing invalid actor type


def test_approve_plan_refuses_when_not_proposed(db_session_factory: sessionmaker[Session]) -> None:
    """approve_plan raises ValidationFailure if plan is not in proposed state."""
    p_id = _create_test_project(db_session_factory)
    actor = UserActor("admin", "api")

    with pytest.raises(ValidationFailure, match="must be in 'proposed' state"):
        approve_plan(db_session_factory, p_id, actor=actor)


def test_approve_plan_refuses_unresolved_error_problems(
    db_session_factory: sessionmaker[Session],
) -> None:
    """approve_plan raises ValidationFailure when error problems are present in plan settings."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    persist_plan(db_session_factory, p_id, plan)
    actor = UserActor("admin", "api")

    with db_session_factory() as session:
        proj = session.get(Project, p_id)
        assert proj is not None
        current_plan = dict(proj.settings_json.get("plan", {}))
        current_plan["problems"] = [
            {"severity": "error", "code": "CYCLE", "message": "Cycle in graph"}
        ]
        proj.settings_json = {**proj.settings_json, "plan": current_plan}
        session.commit()

    with pytest.raises(ValidationFailure, match="unresolved error-level problem"):
        approve_plan(db_session_factory, p_id, actor=actor)


def test_approve_plan_allows_informational_warning_problems(
    db_session_factory: sessionmaker[Session],
) -> None:
    """approve_plan permits approval when unresolved problems are only informational."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    persist_plan(db_session_factory, p_id, plan)
    actor = UserActor("admin", "api")

    with db_session_factory() as session:
        proj = session.get(Project, p_id)
        assert proj is not None
        current_plan = dict(proj.settings_json.get("plan", {}))
        current_plan["problems"] = [
            {"severity": "info", "code": "MULTIPLE_CONTRACT_AFTER_FEATURE", "message": "Info note"}
        ]
        proj.settings_json = {**proj.settings_json, "plan": current_plan}
        session.commit()

    ready = approve_plan(db_session_factory, p_id, actor=actor)
    assert ready == 1


# ---------------------------------------------------------------------------
# edit_module Tests
# ---------------------------------------------------------------------------


def test_edit_module_success(db_session_factory: sessionmaker[Session]) -> None:
    """edit_module updates allowed fields on a PENDING module."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    mod_ids = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids) == 4
    actor = UserActor("alice", "api")

    edit_module(
        db_session_factory,
        mod_ids[0],
        {
            "title": "Renamed Core Contract",
            "description": "Updated description with sufficient detail.",
            "acceptance_criteria": ["System returns updated configuration status code"],
            "risk_tags": ["security", "logic"],
        },
        actor=actor,
    )

    with db_session_factory() as session:
        updated = session.get(Module, mod_ids[0])
        assert updated is not None
        assert updated.title == "Renamed Core Contract"
        assert updated.description == "Updated description with sufficient detail."
        assert updated.acceptance_criteria == ["System returns updated configuration status code"]
        assert updated.risk_tags == ["security", "logic"]


def test_edit_module_status_restrictions(db_session_factory: sessionmaker[Session]) -> None:
    """edit_module rejects edits when module status is not PENDING or HALTED."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    mod_ids = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids) == 4
    actor = UserActor("alice", "api")

    with db_session_factory() as session:
        mod = session.get(Module, mod_ids[0])
        assert mod is not None
        mod.status = ModuleStatus.PASSED
        session.commit()

    with pytest.raises(ValidationFailure, match="only PENDING or HALTED allowed"):
        edit_module(
            db_session_factory,
            mod_ids[0],
            {"title": "Cannot Edit Passed Module"},
            actor=actor,
        )


def test_edit_module_unknown_field_rejected(db_session_factory: sessionmaker[Session]) -> None:
    """edit_module rejects unknown fields not in the allowed edit list."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    mod_ids = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids) == 4
    actor = UserActor("alice", "api")

    with pytest.raises(ValidationFailure, match="Unknown field in module edit patch"):
        edit_module(
            db_session_factory,
            mod_ids[0],
            {"unrecognized_custom_field": "illegal"},
            actor=actor,
        )


def test_edit_module_validation_failure(db_session_factory: sessionmaker[Session]) -> None:
    """edit_module raises ValidationFailure if patch violates PlanModule rules."""
    p_id = _create_test_project(db_session_factory)
    plan = _sample_valid_plan()
    mod_ids = persist_plan(db_session_factory, p_id, plan)
    assert len(mod_ids) == 4
    actor = UserActor("alice", "api")

    with pytest.raises(ValidationFailure, match="Invalid module edit"):
        edit_module(
            db_session_factory,
            mod_ids[0],
            {"title": "X"},  # title < 3 characters
            actor=actor,
        )
