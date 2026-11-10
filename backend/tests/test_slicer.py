"""Unit tests for the dynamic module slicer (signals, triggers, validation, propose, apply)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus
from app.core.errors import AuthError, PolicyViolation, ValidationFailure
from app.core.ids import new_id
from app.db.base import Base
from app.db.models_core import Module, ModuleDependency, Project
from app.db.session import make_engine, make_session_factory
from app.llm.plan import ModuleView, PlanModule
from app.llm.slicer import (
    SlicePlan,
    SliceProposal,
    Slicer,
    SliceSignals,
    should_slice,
    validate_slice,
)
from app.llm.types import LLMMessage, Purpose
from app.memory.actor import UserActor


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """Yield a fresh SQLite database sessionmaker."""
    db_file = tmp_path / "slicer_test.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


class FakeRouter:
    """Mock LLMRouter for structured decomposition calls."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.call_count = 0
        self.recorded_calls: list[dict[str, Any]] = []

    async def complete_structured(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        schema_model: type[Any],
        **kwargs: Any,
    ) -> Any:
        self.call_count += 1
        self.recorded_calls.append(
            {
                "project_id": project_id,
                "purpose": purpose,
                "messages": list(messages),
                "schema_model": schema_model,
            }
        )
        if not self.responses:
            raise RuntimeError(f"FakeRouter exhausted responses on call {self.call_count}")
        return self.responses.pop(0)


def _sample_parent_view(
    *,
    order_index: int = 1,
    title: str = "Parent Feature Module",
    criteria: tuple[str, ...] | None = None,
    allowed_paths: tuple[str, ...] | None = None,
    allowed_deps: tuple[str, ...] | None = None,
) -> ModuleView:
    return ModuleView(
        id=f"mod-{order_index}",
        order_index=order_index,
        title=title,
        kind=ModuleKind.FEATURE,
        description="Parent module implementation and logic.",
        acceptance_criteria=criteria
        if criteria is not None
        else (
            "Module exports valid database models and types",
            "Module provides authentication token handlers",
        ),
        allowed_paths=allowed_paths if allowed_paths is not None else ("backend/app/**",),
        allowed_dependencies=allowed_deps
        if allowed_deps is not None
        else ("sqlalchemy", "pydantic"),
        risk_tags=("security", "logic"),
    )


def test_should_slice_triggers_and_attempt_5_veto() -> None:
    """should_slice triggers on diff, elapsed, stubs, handoff, fingerprints, and is vetoed at attempt 5."""
    base = SliceSignals(
        diff_lines=100,
        elapsed_fraction=0.1,
        stub_findings_repeated=False,
        handoff_reports_truncation=False,
        fingerprint_repeats=0,
        attempt=1,
    )
    ok, reasons = should_slice(base, diff_threshold=800)
    assert not ok
    assert len(reasons) == 0

    # 1. diff lines trigger
    ok, reasons = should_slice(
        SliceSignals(
            diff_lines=850,
            elapsed_fraction=0.1,
            stub_findings_repeated=False,
            handoff_reports_truncation=False,
            fingerprint_repeats=0,
            attempt=1,
        ),
        diff_threshold=800,
    )
    assert ok
    assert any("diff size exceeds threshold" in r for r in reasons)

    # 2. elapsed fraction trigger
    ok, reasons = should_slice(
        SliceSignals(
            diff_lines=100,
            elapsed_fraction=0.6,
            stub_findings_repeated=False,
            handoff_reports_truncation=False,
            fingerprint_repeats=0,
            attempt=1,
        )
    )
    assert ok
    assert any("elapsed time fraction exceeds threshold" in r for r in reasons)

    # 3. repeated findings trigger
    ok, reasons = should_slice(
        SliceSignals(
            diff_lines=100,
            elapsed_fraction=0.1,
            stub_findings_repeated=True,
            handoff_reports_truncation=False,
            fingerprint_repeats=0,
            attempt=1,
        )
    )
    assert ok
    assert any("stub findings repeated" in r for r in reasons)

    # 4. handoff reports truncation trigger
    ok, reasons = should_slice(
        SliceSignals(
            diff_lines=100,
            elapsed_fraction=0.1,
            stub_findings_repeated=False,
            handoff_reports_truncation=True,
            fingerprint_repeats=0,
            attempt=1,
        )
    )
    assert ok
    assert any("worker handoff reports truncation" in r for r in reasons)

    # 5. fingerprint repeats trigger
    ok, reasons = should_slice(
        SliceSignals(
            diff_lines=100,
            elapsed_fraction=0.1,
            stub_findings_repeated=False,
            handoff_reports_truncation=False,
            fingerprint_repeats=2,
            attempt=1,
        )
    )
    assert ok
    assert any("failure fingerprint repeated" in r for r in reasons)

    # 6. Attempt 5 veto: all triggers active, but attempt >= 5 vetoes slicing
    vetoed, veto_reasons = should_slice(
        SliceSignals(
            diff_lines=1200,
            elapsed_fraction=0.9,
            stub_findings_repeated=True,
            handoff_reports_truncation=True,
            fingerprint_repeats=3,
            attempt=5,
        ),
        diff_threshold=800,
    )
    assert not vetoed
    assert len(veto_reasons) == 0

    vetoed_6, _ = should_slice(
        SliceSignals(
            diff_lines=1200,
            elapsed_fraction=0.9,
            stub_findings_repeated=True,
            handoff_reports_truncation=True,
            fingerprint_repeats=3,
            attempt=6,
        )
    )
    assert not vetoed_6


def test_validate_slice_accepts_verbatim_and_compound_split() -> None:
    """validate_slice accepts a clean verbatim criteria split and compound split."""
    parent = _sample_parent_view()
    child1 = PlanModule(
        title="Child Module 1 Models",
        description="Defines data structures and model representations.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/models/**"],
        allowed_dependencies=["pydantic"],
    )
    child2 = PlanModule(
        title="Child Module 2 Token Auth",
        description="Handles authentication token verification.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/auth/**"],
        allowed_dependencies=["sqlalchemy"],
    )
    plan = SlicePlan(children=[child1, child2])
    problems = validate_slice(parent, plan)
    assert problems == []

    # Compound split: parent criterion split into 2 fragments across children
    compound_parent = _sample_parent_view(
        criteria=("Module parses incoming tokens securely and stores active session data",)
    )
    c_child1 = PlanModule(
        title="Child Module A Token Parser",
        description="Performs parsing of incoming tokens.",
        acceptance_criteria=["Module parses incoming tokens securely"],
        allowed_paths=["backend/app/**"],
    )
    c_child2 = PlanModule(
        title="Child Module B Session Store",
        description="Maintains active session storage state.",
        acceptance_criteria=["stores active session data"],
        allowed_paths=["backend/app/**"],
    )
    c_plan = SlicePlan(children=[c_child1, c_child2])
    c_problems = validate_slice(compound_parent, c_plan)
    assert c_problems == []


def test_validate_slice_rejects_dropped_criterion() -> None:
    """validate_slice rejects when a parent acceptance criterion is dropped."""
    parent = _sample_parent_view()
    child1 = PlanModule(
        title="Child Module 1 Models",
        description="Defines data structures and model representations.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    child2 = PlanModule(
        title="Child Module 2 Other",
        description="Also repeats the first criterion, omitting the second.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    plan = SlicePlan(children=[child1, child2])
    problems = validate_slice(parent, plan)
    assert len(problems) > 0
    assert any("dropped or missing" in p for p in problems)


def test_validate_slice_rejects_weakened_criterion_paraphrase() -> None:
    """validate_slice rejects when a criterion is paraphrased rather than kept verbatim/substring."""
    parent = _sample_parent_view()
    child1 = PlanModule(
        title="Child Module 1 Models",
        description="Defines data structures and model representations.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    child2 = PlanModule(
        title="Child Module 2 Token Auth",
        description="Provides paraphrased token criterion.",
        acceptance_criteria=["Module verifies access tokens cleanly"],  # Paraphrase!
        allowed_paths=["backend/app/**"],
    )
    plan = SlicePlan(children=[child1, child2])
    problems = validate_slice(parent, plan)
    assert len(problems) > 0
    assert any("is neither verbatim nor a substring" in p for p in problems)


def test_validate_slice_rejects_widened_allowed_paths() -> None:
    """validate_slice rejects when a child introduces paths outside parent's allowed_paths."""
    parent = _sample_parent_view(allowed_paths=("backend/app/**",))
    child1 = PlanModule(
        title="Child Module 1",
        description="Handles models within allowed path.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/models.py"],
    )
    child2 = PlanModule(
        title="Child Module 2",
        description="Tries to touch frontend files outside parent scope.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["frontend/src/auth.ts"],  # Widened!
    )
    plan = SlicePlan(children=[child1, child2])
    problems = validate_slice(parent, plan)
    assert len(problems) > 0
    assert any("has widened path" in p for p in problems)


def test_validate_slice_rejects_contract_child() -> None:
    """validate_slice rejects a child module whose kind is CONTRACT."""
    parent = _sample_parent_view()
    child1 = PlanModule(
        title="Child Module 1",
        description="Attempts to declare kind contract.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
        kind=ModuleKind.CONTRACT,
    )
    child2 = PlanModule(
        title="Child Module 2",
        description="Normal feature child.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/**"],
    )
    plan = SlicePlan(children=[child1, child2])
    problems = validate_slice(parent, plan)
    assert len(problems) > 0
    assert any("forbidden kind 'contract'" in p for p in problems)


def test_validate_slice_rejects_duplicate_or_parent_titles() -> None:
    """validate_slice rejects duplicate child titles or titles identical to parent."""
    parent = _sample_parent_view(title="Parent Feature Module")
    # Duplicate titles between children
    child1 = PlanModule(
        title="Duplicate Child Title",
        description="First child description here.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    child2 = PlanModule(
        title="Duplicate Child Title",
        description="Second child description here.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/**"],
    )
    plan = SlicePlan(children=[child1, child2])
    problems = validate_slice(parent, plan)
    assert any("Duplicate child module title" in p for p in problems)

    # Title identical to parent
    child_parent_title = PlanModule(
        title="Parent Feature Module",
        description="Matches parent title.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    plan2 = SlicePlan(children=[child_parent_title, child2])
    problems2 = validate_slice(parent, plan2)
    assert any("must be distinct from parent title" in p for p in problems2)


@pytest.mark.asyncio
async def test_propose_happy_path(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """propose generates a valid proposal on the happy path with fake router."""
    project_id = new_id()
    parent_id = new_id()
    with db_session_factory() as session:
        session.add(
            Project(
                id=project_id,
                name="Test Project",
                target_repo_path=str(tmp_path / "repo"),
            )
        )
        session.add(
            Module(
                id=parent_id,
                project_id=project_id,
                order_index=1,
                title="Core Service Module",
                description="Core database models and endpoints.",
                acceptance_criteria=[
                    "Module exports valid database models and types",
                    "Module provides authentication token handlers",
                ],
                allowed_paths=["backend/app/**"],
                allowed_dependencies=["pydantic", "sqlalchemy"],
                risk_tags=["logic"],
                status=ModuleStatus.READY,
                code_attempts=1,
            )
        )
        session.commit()

    child1 = PlanModule(
        title="Core Models and Schemas",
        description="Defines data structures and model representations.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/models/**"],
        allowed_dependencies=["pydantic"],
    )
    child2 = PlanModule(
        title="Core Token Authentication",
        description="Handles authentication token verification.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/auth/**"],
        allowed_dependencies=["sqlalchemy"],
    )
    router = FakeRouter([SlicePlan(children=[child1, child2])])
    slicer = Slicer(router=router, session_factory=db_session_factory)  # type: ignore[arg-type]  # type check workaround

    proposal = await slicer.propose(project_id, parent_id, "diff exceeded threshold")
    assert proposal.parent_id == parent_id
    assert len(proposal.children) == 2
    assert proposal.children[0].title == "Core Models and Schemas"
    assert proposal.children[1].title == "Core Token Authentication"
    assert proposal.reasons == ("diff exceeded threshold",)
    assert router.call_count == 1


@pytest.mark.asyncio
async def test_propose_one_repair_round(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """propose initiates a repair round when the first plan fails validation and succeeds on repair."""
    project_id = new_id()
    parent_id = new_id()
    with db_session_factory() as session:
        session.add(
            Project(
                id=project_id,
                name="Test Project",
                target_repo_path=str(tmp_path / "repo"),
            )
        )
        session.add(
            Module(
                id=parent_id,
                project_id=project_id,
                order_index=1,
                title="Service Implementation Module",
                description="Implementation description.",
                acceptance_criteria=[
                    "Module exports valid database models and types",
                    "Module provides authentication token handlers",
                ],
                allowed_paths=["backend/app/**"],
                allowed_dependencies=["pydantic"],
                status=ModuleStatus.READY,
                code_attempts=2,
            )
        )
        session.commit()

    # Invalid first plan (duplicate child title and dropped criterion)
    bad_child1 = PlanModule(
        title="Child Duplicate Title",
        description="First child description here.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    bad_child2 = PlanModule(
        title="Child Duplicate Title",
        description="Second child description here.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    bad_plan = SlicePlan(children=[bad_child1, bad_child2])

    # Valid repaired plan
    good_child1 = PlanModule(
        title="Child Repaired Models",
        description="First child repaired description.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    good_child2 = PlanModule(
        title="Child Repaired Auth",
        description="Second child repaired description.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/**"],
    )
    good_plan = SlicePlan(children=[good_child1, good_child2])

    router = FakeRouter([bad_plan, good_plan])
    slicer = Slicer(router=router, session_factory=db_session_factory)  # type: ignore[arg-type]  # type check workaround

    proposal = await slicer.propose(project_id, parent_id, "context truncation")
    assert proposal.parent_id == parent_id
    assert len(proposal.children) == 2
    assert proposal.children[0].title == "Child Repaired Models"
    assert router.call_count == 2


@pytest.mark.asyncio
async def test_propose_failure_after_repair(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """propose raises ValidationFailure if the plan remains invalid after the repair round."""
    project_id = new_id()
    parent_id = new_id()
    with db_session_factory() as session:
        session.add(
            Project(
                id=project_id,
                name="Test Project",
                target_repo_path=str(tmp_path / "repo"),
            )
        )
        session.add(
            Module(
                id=parent_id,
                project_id=project_id,
                order_index=1,
                title="Service Implementation Module",
                description="Implementation description.",
                acceptance_criteria=[
                    "Module exports valid database models and types",
                    "Module provides authentication token handlers",
                ],
                allowed_paths=["backend/app/**"],
                status=ModuleStatus.READY,
                code_attempts=2,
            )
        )
        session.commit()

    bad_child1 = PlanModule(
        title="Child Title One",
        description="Description one.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
        kind=ModuleKind.CONTRACT,  # Forbidden kind
    )
    bad_child2 = PlanModule(
        title="Child Title Two",
        description="Description two.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/**"],
    )
    bad_plan1 = SlicePlan(children=[bad_child1, bad_child2])
    bad_plan2 = SlicePlan(children=[bad_child1, bad_child2])

    router = FakeRouter([bad_plan1, bad_plan2])
    slicer = Slicer(router=router, session_factory=db_session_factory)  # type: ignore[arg-type]  # type check workaround

    with pytest.raises(ValidationFailure, match="Slice plan invalid after repair"):
        await slicer.propose(project_id, parent_id, "repeated stubs")


@pytest.mark.asyncio
async def test_propose_refused_for_already_sliced_module_and_attempt_5(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """propose raises PolicyViolation when attempt >= 5 or module has superseded/slice links."""
    project_id = new_id()
    parent_id = new_id()
    mod_att5_id = new_id()
    mod_superseded_id = new_id()
    mod_child_id = new_id()
    mod_has_child_id = new_id()

    with db_session_factory() as session:
        session.add(
            Project(
                id=project_id,
                name="Test Project",
                target_repo_path=str(tmp_path / "repo"),
            )
        )
        # Attempt 5 module
        session.add(
            Module(
                id=mod_att5_id,
                project_id=project_id,
                order_index=1,
                title="Max Attempt Module",
                description="Reached attempt 5.",
                acceptance_criteria=["Validates input tokens correctly"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.READY,
                code_attempts=5,
            )
        )
        # Superseded module
        session.add(
            Module(
                id=mod_superseded_id,
                project_id=project_id,
                order_index=2,
                title="Superseded Module",
                description="Already sliced earlier.",
                acceptance_criteria=["Validates input tokens correctly"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.SUPERSEDED,
                code_attempts=1,
            )
        )
        # Module with parent_id (child of a slice)
        session.add(
            Module(
                id=parent_id,
                project_id=project_id,
                order_index=3,
                title="Root Parent Module",
                description="Root description.",
                acceptance_criteria=["Validates input tokens correctly"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.READY,
                code_attempts=1,
            )
        )
        session.add(
            Module(
                id=mod_child_id,
                project_id=project_id,
                parent_id=parent_id,
                order_index=4,
                title="Slice Child Module",
                description="Child of root parent.",
                acceptance_criteria=["Validates input tokens correctly"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.READY,
                code_attempts=1,
            )
        )
        # Module with existing child pointing to it
        session.add(
            Module(
                id=mod_has_child_id,
                project_id=project_id,
                order_index=5,
                title="Module With Children",
                description="Has children.",
                acceptance_criteria=["Validates input tokens correctly"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.READY,
                code_attempts=1,
            )
        )
        session.add(
            Module(
                id=new_id(),
                project_id=project_id,
                parent_id=mod_has_child_id,
                order_index=6,
                title="Existing Child",
                description="Existing child.",
                acceptance_criteria=["Validates input tokens correctly"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.READY,
                code_attempts=1,
            )
        )
        session.commit()

    router = FakeRouter([])
    slicer = Slicer(router=router, session_factory=db_session_factory)  # type: ignore[arg-type]  # type check workaround

    # Attempt 5 check
    with pytest.raises(PolicyViolation, match="5 or more code attempts"):
        await slicer.propose(project_id, mod_att5_id, "diff high")

    # Superseded module check
    with pytest.raises(PolicyViolation, match="a module is sliced at most once"):
        await slicer.propose(project_id, mod_superseded_id, "diff high")

    # Child module (parent_id is set) check
    with pytest.raises(PolicyViolation, match="a module is sliced at most once"):
        await slicer.propose(project_id, mod_child_id, "diff high")

    # Module with existing children check
    with pytest.raises(PolicyViolation, match="a module is sliced at most once"):
        await slicer.propose(project_id, mod_has_child_id, "diff high")


def test_apply_without_actor_and_auto_slice_false_raises_auth_error(
    db_session_factory: sessionmaker[Session],
) -> None:
    """apply raises AuthError when actor is missing and auto_slice is False."""
    router = FakeRouter([])
    slicer = Slicer(router=router, session_factory=db_session_factory)  # type: ignore[arg-type]  # type check workaround

    child1 = PlanModule(
        title="Child 1",
        description="Child one.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    child2 = PlanModule(
        title="Child 2",
        description="Child two.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/**"],
    )
    proposal = SliceProposal(
        parent_id="mod-1",
        children=(child1, child2),
        reasons="diff threshold",
    )

    with pytest.raises(AuthError, match="requires an authenticated user actor"):
        slicer.apply("proj-1", proposal, actor=None, auto_slice=False)


def test_apply_with_actor_order_index_shift_dependency_rewiring_and_transaction_rollback(
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """apply creates children with order shift, rewires dependencies, and rolls back cleanly."""
    project_id = new_id()
    mod0_id = new_id()
    mod1_id = new_id()  # Parent
    mod2_id = new_id()  # Downstream depending on mod1
    mod3_id = new_id()  # Later module

    with db_session_factory() as session:
        session.add(
            Project(
                id=project_id,
                name="Test Project",
                target_repo_path=str(tmp_path / "repo"),
            )
        )
        session.add(
            Module(
                id=mod0_id,
                project_id=project_id,
                order_index=0,
                title="Upstream Module 0",
                description="Upstream module.",
                acceptance_criteria=["Module exports core constants"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.PASSED,
            )
        )
        session.add(
            Module(
                id=mod1_id,
                project_id=project_id,
                order_index=1,
                title="Parent Module 1",
                description="Parent module description.",
                acceptance_criteria=[
                    "Module exports valid database models and types",
                    "Module provides authentication token handlers",
                ],
                allowed_paths=["backend/app/**"],
                status=ModuleStatus.READY,
            )
        )
        session.add(
            Module(
                id=mod2_id,
                project_id=project_id,
                order_index=2,
                title="Downstream Module 2",
                description="Downstream depending on mod1.",
                acceptance_criteria=["Module integrates with user endpoints"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.PENDING,
            )
        )
        session.add(
            Module(
                id=mod3_id,
                project_id=project_id,
                order_index=3,
                title="Later Module 3",
                description="Independent later module.",
                acceptance_criteria=["Module renders summary dashboard"],
                allowed_paths=["backend/**"],
                status=ModuleStatus.PENDING,
            )
        )
        session.flush()
        # mod1 depends on mod0
        session.add(ModuleDependency(module_id=mod1_id, depends_on_module_id=mod0_id))
        # mod2 depends on mod1
        session.add(ModuleDependency(module_id=mod2_id, depends_on_module_id=mod1_id))
        session.commit()

    child1 = PlanModule(
        title="Child Module 1 Models",
        description="Defines data structures and model representations.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/models/**"],
    )
    child2 = PlanModule(
        title="Child Module 2 Token Auth",
        description="Handles authentication token verification.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/auth/**"],
    )
    proposal = SliceProposal(
        parent_id=mod1_id,
        children=(child1, child2),
        reasons="split needed",
    )
    actor = UserActor(name="test-developer", channel="api")
    router = FakeRouter([])
    slicer = Slicer(router=router, session_factory=db_session_factory)  # type: ignore[arg-type]  # type check workaround

    # --- Part 1: Simulate failure midway during child processing ---
    original_add = Session.add
    call_count = 0

    def failing_add(self: Session, instance: Any) -> None:
        nonlocal call_count
        call_count += 1
        # Fail when adding the second child module
        if isinstance(instance, Module) and instance.title == "Child Module 2 Token Auth":
            raise RuntimeError("Simulated DB error mid-transaction")
        original_add(self, instance)

    monkeypatch.setattr(Session, "add", failing_add)
    with pytest.raises(RuntimeError, match="Simulated DB error mid-transaction"):
        slicer.apply(project_id, proposal, actor=actor, auto_slice=False)

    monkeypatch.undo()

    # Verify atomic rollback: nothing changed in database
    with db_session_factory() as session:
        m1 = session.scalars(select(Module).where(Module.id == mod1_id)).one()
        assert m1.status == ModuleStatus.READY
        assert m1.order_index == 1

        m2 = session.scalars(select(Module).where(Module.id == mod2_id)).one()
        assert m2.order_index == 2

        m3 = session.scalars(select(Module).where(Module.id == mod3_id)).one()
        assert m3.order_index == 3

        # No slice modules exist
        slices = session.scalars(
            select(Module).where(
                Module.project_id == project_id,
                Module.kind == ModuleKind.SLICE,
            )
        ).all()
        assert len(slices) == 0

        # Downstream dependency still points to mod1
        dep = session.scalars(
            select(ModuleDependency).where(ModuleDependency.module_id == mod2_id)
        ).one()
        assert dep.depends_on_module_id == mod1_id

    # --- Part 2: Successful apply ---
    child_ids = slicer.apply(project_id, proposal, actor=actor, auto_slice=False)
    assert len(child_ids) == 2

    with db_session_factory() as session:
        # Parent is SUPERSEDED, order_index preserved
        m1 = session.scalars(select(Module).where(Module.id == mod1_id)).one()
        assert m1.status == ModuleStatus.SUPERSEDED
        assert m1.order_index == 1

        # Child 0 inserted right after parent
        c0 = session.scalars(select(Module).where(Module.id == child_ids[0])).one()
        assert c0.order_index == 2
        assert c0.kind == ModuleKind.SLICE
        assert c0.parent_id == mod1_id
        assert c0.status == ModuleStatus.READY
        assert c0.title == "Child Module 1 Models"

        # Child 1 inserted after Child 0
        c1 = session.scalars(select(Module).where(Module.id == child_ids[1])).one()
        assert c1.order_index == 3
        assert c1.kind == ModuleKind.SLICE
        assert c1.parent_id == mod1_id
        assert c1.status == ModuleStatus.READY
        assert c1.title == "Child Module 2 Token Auth"

        # Later modules shifted by 2 (number of children)
        m2 = session.scalars(select(Module).where(Module.id == mod2_id)).one()
        assert m2.order_index == 4  # was 2, now 2 + 2 = 4

        m3 = session.scalars(select(Module).where(Module.id == mod3_id)).one()
        assert m3.order_index == 5  # was 3, now 3 + 2 = 5

        # Dependencies check:
        # 1. Child 0 depends on parent's dependency (mod0)
        c0_deps = session.scalars(
            select(ModuleDependency.depends_on_module_id).where(
                ModuleDependency.module_id == c0.id
            )
        ).all()
        assert list(c0_deps) == [mod0_id]

        # 2. Child 1 depends on Child 0
        c1_deps = session.scalars(
            select(ModuleDependency.depends_on_module_id).where(
                ModuleDependency.module_id == c1.id
            )
        ).all()
        assert list(c1_deps) == [c0.id]

        # 3. mod2 now depends on LAST child (c1), NOT mod1
        m2_deps = session.scalars(
            select(ModuleDependency.depends_on_module_id).where(
                ModuleDependency.module_id == mod2_id
            )
        ).all()
        assert list(m2_deps) == [c1.id]


def test_apply_auto_slice_true_allowed_without_actor(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """apply succeeds without an actor when auto_slice=True."""
    project_id = new_id()
    parent_id = new_id()

    with db_session_factory() as session:
        session.add(
            Project(
                id=project_id,
                name="Test Project",
                target_repo_path=str(tmp_path / "repo"),
            )
        )
        session.add(
            Module(
                id=parent_id,
                project_id=project_id,
                order_index=1,
                title="Target Module",
                description="Target module to slice.",
                acceptance_criteria=[
                    "Module exports valid database models and types",
                    "Module provides authentication token handlers",
                ],
                allowed_paths=["backend/app/**"],
                status=ModuleStatus.READY,
            )
        )
        session.commit()

    child1 = PlanModule(
        title="Auto Child 1",
        description="Child one.",
        acceptance_criteria=["Module exports valid database models and types"],
        allowed_paths=["backend/app/**"],
    )
    child2 = PlanModule(
        title="Auto Child 2",
        description="Child two.",
        acceptance_criteria=["Module provides authentication token handlers"],
        allowed_paths=["backend/app/**"],
    )
    proposal = SliceProposal(
        parent_id=parent_id,
        children=(child1, child2),
        reasons="auto slice enabled",
    )
    router = FakeRouter([])
    slicer = Slicer(router=router, session_factory=db_session_factory)  # type: ignore[arg-type]  # type check workaround

    child_ids = slicer.apply(project_id, proposal, actor=None, auto_slice=True)
    assert len(child_ids) == 2

    with db_session_factory() as session:
        parent = session.scalars(select(Module).where(Module.id == parent_id)).one()
        assert parent.status == ModuleStatus.SUPERSEDED
