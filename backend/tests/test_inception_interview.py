"""Tests for inception interview forks, fact extraction, decision resolution, and persistence."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import AutonomyMode
from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import new_id
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.llm.inception_interview import (
    MANDATORY_ASK,
    Answer,
    DecisionStore,
    Fork,
    Option,
    SpecFacts,
    derive_forks,
    mandatory_forks,
    resolve_forks,
    spec_facts_from,
)
from app.llm.inception_stack import AxisAssessment, StackAssessment


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """Yield a SQLite sessionmaker with initialized tables for testing."""
    db_file = tmp_path / "interview_test.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


def _create_project(factory: sessionmaker[Session], project_id: str | None = None) -> str:
    """Create a minimal project record in the test database."""
    pid = project_id or new_id()
    with factory() as session:
        proj = Project(
            id=pid,
            name="Interview Test Project",
            target_repo_path=f"/repos/{pid}",
            base_branch="main",
            spec_markdown="# Spec",
            settings_json={},
        )
        session.add(proj)
        session.commit()
    return pid


def _dummy_axis(rating: str = "LOW") -> AxisAssessment:
    return AxisAssessment(rating=rating, rationale="test rationale", evidence=[])  # type: ignore[arg-type]  # type check workaround


def _make_assessment(
    name: str,
    recommendation: str = "keep",
    alternatives: list[str] | None = None,
) -> StackAssessment:
    return StackAssessment(
        name=name,
        kind="library",
        ops_overhead=_dummy_axis(),
        windows_compat=_dummy_axis(),
        attack_surface=_dummy_axis(),
        footprint=_dummy_axis(),
        recommendation=recommendation,  # type: ignore[arg-type]  # type check workaround
        alternatives=alternatives or [],
    )


def test_spec_facts_from_keyword_matrix() -> None:
    """Verify keyword extraction rules across all six architectural dimensions."""
    # 1. Async keywords
    assert spec_facts_from("We use an async event handler.").mentions_async is True
    assert spec_facts_from("Integrated with asyncio queues.").mentions_async is True
    assert spec_facts_from("Synchronous blocking execution only.").mentions_async is False

    # 2. Threads keyword
    assert spec_facts_from("Worker thread manages filesystem sync.").mentions_threads is True
    assert spec_facts_from("Multi-threaded computation pool.").mentions_threads is True
    assert spec_facts_from("Single process model.").mentions_threads is False

    # 3. Persistence keywords
    assert spec_facts_from("Stores data in a database.").stores_user_data is True
    assert spec_facts_from("Local sqlite database for settings.").stores_user_data is True
    assert spec_facts_from("Key-value store interface.").stores_user_data is True
    assert spec_facts_from("Persist user workspace preferences.").stores_user_data is True
    assert spec_facts_from("Records session logs to disk.").stores_user_data is True
    assert spec_facts_from("Stateless compute pipeline.").stores_user_data is False

    # 4. Packaging keywords
    assert spec_facts_from("Build an installer for users.").mentions_packaging is True
    assert spec_facts_from("Compiled as a standalone exe.").mentions_packaging is True
    assert spec_facts_from("Package for distribution.").mentions_packaging is True
    assert spec_facts_from("Deploy with pyinstaller bundle.").mentions_packaging is True
    assert spec_facts_from("Distribute via nuitka compiler.").mentions_packaging is True
    assert spec_facts_from("Built on electron shell.").mentions_packaging is True
    assert spec_facts_from("Desktop UI with tauri.").mentions_packaging is True
    assert spec_facts_from("Execute test runner script.").mentions_packaging is False

    # 5. Desktop app keywords
    assert spec_facts_from("Targeting Windows 11 systems.").desktop_app is True
    assert spec_facts_from("Rich desktop application experience.").desktop_app is True
    assert spec_facts_from("Cloud-hosted serverless container.").desktop_app is False

    # 6. I/O heavy keywords
    assert spec_facts_from("High throughput i/o pipeline.").io_heavy is True
    assert spec_facts_from("Disk IO operations.").io_heavy is True
    assert spec_facts_from("Data processing pipeline.").io_heavy is True
    assert spec_facts_from("Real-time telemetry stream.").io_heavy is True
    assert spec_facts_from("Message queue ingestion.").io_heavy is True
    assert spec_facts_from("Pure mathematical algorithms.").io_heavy is False

    # Combined clean spec: all False
    clean = spec_facts_from("Minimal core library with no dependencies.")
    assert not any([
        clean.mentions_async,
        clean.mentions_threads,
        clean.stores_user_data,
        clean.mentions_packaging,
        clean.desktop_app,
        clean.io_heavy,
    ])


def test_derive_forks_ordering_cap_and_tradeoff_checks() -> None:
    """Verify fork priority ordering, capping at 4, stable IDs, and clean tradeoff texts."""
    assessments = [
        _make_assessment("redis-server", recommendation="replace", alternatives=["valkey"]),
        _make_assessment("native-crypto", recommendation="replace", alternatives=["pure-crypto"]),
        _make_assessment("fastapi", recommendation="keep"),
    ]
    facts = SpecFacts(
        mentions_async=True,
        mentions_threads=False,
        stores_user_data=True,
        mentions_packaging=True,
        desktop_app=True,
        io_heavy=True,
    )

    forks = derive_forks(assessments=assessments, spec_facts=facts, max_forks=4)

    # Must be capped at 4
    assert len(forks) == 4

    # Priority order: replace forks first, then packaging, then persistence
    ids = [f.id for f in forks]
    assert ids == ["replace-redis-server", "replace-native-crypto", "packaging", "persistence"]

    # Exactly one recommended option per fork
    for f in forks:
        rec_count = sum(1 for o in f.options if o.recommended)
        assert rec_count == 1
        assert 2 <= len(f.options) <= 4

    # No numeric performance claims in tradeoff texts:
    # Assert no "%" characters and no digits followed by "x" (e.g. "10x", "2x")
    for f in forks:
        for opt in f.options:
            assert "%" not in opt.tradeoffs
            assert not re.search(r"\d+x\b", opt.tradeoffs)
            assert not re.search(r"\d+%", opt.tradeoffs)


def test_derive_forks_concurrency_and_autonomy_when_uncapped() -> None:
    """Verify concurrency and autonomy forks appear in expected priority when cap allows."""
    facts = SpecFacts(
        mentions_async=True,
        mentions_threads=True,
        stores_user_data=False,
        mentions_packaging=False,
        desktop_app=False,
        io_heavy=True,
    )
    forks = derive_forks(assessments=[], spec_facts=facts, max_forks=10)

    ids = [f.id for f in forks]
    assert ids == ["concurrency", "autonomy"]

    # Concurrency fork has asyncio recommended when io_heavy or mentions_async
    concurrency_fork = forks[0]
    rec_opt = next(o for o in concurrency_fork.options if o.recommended)
    assert rec_opt.id == "asyncio"

    # Autonomy fork has collaborative_partner recommended
    autonomy_fork = forks[1]
    rec_opt_auto = next(o for o in autonomy_fork.options if o.recommended)
    assert rec_opt_auto.id == "collaborative_partner"


@pytest.mark.parametrize(
    "mode",
    [
        AutonomyMode.STRICT_ARCHITECT,
        AutonomyMode.COLLABORATIVE_PARTNER,
        AutonomyMode.SILENT_AUTOPILOT,
    ],
)
def test_mandatory_forks_always_pending_and_exempt_from_cap(mode: AutonomyMode) -> None:
    """Mandatory forks are always pending in all 3 modes and do not count toward max_forks cap."""
    assert len(MANDATORY_ASK) == 5
    assert "license_conflict" in MANDATORY_ASK

    mand_reasons = ["license_conflict", "unsafe_vulnerability_dead_end", "unknown_ignored"]
    m_forks = mandatory_forks(mand_reasons)

    # Only valid MANDATORY_ASK reasons generate forks
    assert len(m_forks) == 2
    assert [f.reason_mandatory for f in m_forks] == [
        "license_conflict",
        "unsafe_vulnerability_dead_end",
    ]
    for f in m_forks:
        assert f.blocking is True
        assert f.id.startswith("mandatory-")
        rec_opt = next(o for o in f.options if o.recommended)
        assert rec_opt.id == "choose_alternative"
        for opt in f.options:
            assert "%" not in opt.tradeoffs
            assert not re.search(r"\d+x\b", opt.tradeoffs)

    # Combine with normal forks capped at 4
    normal_forks = derive_forks(
        assessments=[_make_assessment("pkg1", recommendation="replace")],
        spec_facts=SpecFacts(
            mentions_async=True,
            mentions_threads=False,
            stores_user_data=True,
            mentions_packaging=True,
            desktop_app=True,
            io_heavy=False,
        ),
        max_forks=4,
    )
    assert len(normal_forks) == 4

    all_forks = list(m_forks) + normal_forks
    # Total count is 6 (mandatory forks did not count toward the max_forks cap of 4)
    assert len(all_forks) == 6

    # Test resolution across all 3 modes: mandatory forks must always be in pending
    status = resolve_forks(all_forks, answers=[], mode=mode)
    pending_ids = [p.id for p in status.pending]
    assert "mandatory-license-conflict" in pending_ids
    assert "mandatory-unsafe-vulnerability-dead-end" in pending_ids
    assert status.state == "needs_decision"


def test_strict_mode_answers_non_mandatory_except_autonomy() -> None:
    """Strict architect auto-answers non-mandatory forks with recommended defaults except autonomy."""
    forks = [
        Fork(
            id="replace-dep",
            question="Replace dep?",
            options=[
                Option(id="keep", label="Keep", tradeoffs="keep", recommended=False),
                Option(id="alt", label="Alt", tradeoffs="alt", recommended=True),
            ],
            blocking=True,
        ),
        Fork(
            id="packaging",
            question="Packaging?",
            options=[
                Option(id="webview", label="Webview", tradeoffs="web", recommended=True),
                Option(id="nuitka", label="Nuitka", tradeoffs="nuitka", recommended=False),
            ],
            blocking=False,
        ),
        Fork(
            id="autonomy",
            question="Autonomy?",
            options=[
                Option(id="strict", label="Strict", tradeoffs="strict", recommended=False),
                Option(id="collab", label="Collab", tradeoffs="collab", recommended=True),
            ],
            blocking=False,
        ),
    ]

    status = resolve_forks(forks, answers=[], mode=AutonomyMode.STRICT_ARCHITECT)

    # Autonomy stays pending
    assert len(status.pending) == 1
    assert status.pending[0].id == "autonomy"
    assert status.state == "needs_decision"

    # Other forks are auto-answered
    decision_map = {d.fork_id: d for d in status.decisions}
    assert decision_map["replace-dep"].option_id == "alt"
    assert decision_map["replace-dep"].answered_by == "auto"
    assert decision_map["replace-dep"].note == "strict architect default"

    assert decision_map["packaging"].option_id == "webview"
    assert decision_map["packaging"].answered_by == "auto"
    assert decision_map["packaging"].note == "strict architect default"


def test_collaborative_mode_leaves_blocking_forks_pending() -> None:
    """Collaborative partner leaves blocking forks pending and auto-answers non-blocking ones."""
    forks = [
        Fork(
            id="replace-dep",
            question="Replace dep?",
            options=[
                Option(id="keep", label="Keep", tradeoffs="keep", recommended=False),
                Option(id="alt", label="Alt", tradeoffs="alt", recommended=True),
            ],
            blocking=True,
        ),
        Fork(
            id="autonomy",
            question="Autonomy?",
            options=[
                Option(id="strict", label="Strict", tradeoffs="strict", recommended=False),
                Option(id="collab", label="Collab", tradeoffs="collab", recommended=True),
            ],
            blocking=False,
        ),
    ]

    status = resolve_forks(forks, answers=[], mode=AutonomyMode.COLLABORATIVE_PARTNER)

    # replace-dep is blocking -> stays pending
    assert len(status.pending) == 1
    assert status.pending[0].id == "replace-dep"
    assert status.state == "needs_decision"

    # autonomy is non-blocking -> auto-answered
    assert len(status.decisions) == 1
    assert status.decisions[0].fork_id == "autonomy"
    assert status.decisions[0].option_id == "collab"
    assert status.decisions[0].answered_by == "auto"


def test_silent_autopilot_answers_all_non_mandatory() -> None:
    """Silent autopilot auto-answers all non-mandatory forks and becomes ready if no mandatory forks."""
    forks = [
        Fork(
            id="replace-dep",
            question="Replace dep?",
            options=[
                Option(id="keep", label="Keep", tradeoffs="keep", recommended=False),
                Option(id="alt", label="Alt", tradeoffs="alt", recommended=True),
            ],
            blocking=True,
        ),
        Fork(
            id="autonomy",
            question="Autonomy?",
            options=[
                Option(id="strict", label="Strict", tradeoffs="strict", recommended=False),
                Option(id="collab", label="Collab", tradeoffs="collab", recommended=True),
            ],
            blocking=False,
        ),
    ]

    status = resolve_forks(forks, answers=[], mode=AutonomyMode.SILENT_AUTOPILOT)

    assert len(status.pending) == 0
    assert status.state == "ready"
    assert len(status.decisions) == 2
    d_map = {d.fork_id: d for d in status.decisions}
    assert d_map["replace-dep"].option_id == "alt"
    assert d_map["autonomy"].option_id == "collab"


def test_user_answers_preserved_and_invalid_option_rejected() -> None:
    """User answers are validated, preserved over defaults, and invalid option ids are rejected."""
    forks = [
        Fork(
            id="autonomy",
            question="Autonomy?",
            options=[
                Option(id="strict", label="Strict", tradeoffs="strict", recommended=False),
                Option(id="collab", label="Collab", tradeoffs="collab", recommended=True),
            ],
            blocking=False,
        ),
        Fork(
            id="packaging",
            question="Packaging?",
            options=[
                Option(id="webview", label="Webview", tradeoffs="web", recommended=True),
                Option(id="nuitka", label="Nuitka", tradeoffs="nuitka", recommended=False),
            ],
            blocking=False,
        ),
    ]

    # Valid user answer for autonomy (selecting non-recommended 'strict')
    user_answer = Answer(
        fork_id="autonomy",
        option_id="strict",
        answered_by="user",
        note="User explicitly wants strict",
    )
    status = resolve_forks(forks, answers=[user_answer], mode=AutonomyMode.SILENT_AUTOPILOT)

    d_map = {d.fork_id: d for d in status.decisions}
    assert d_map["autonomy"].option_id == "strict"
    assert d_map["autonomy"].answered_by == "user"
    assert d_map["autonomy"].note == "User explicitly wants strict"
    assert status.state == "ready"

    # Invalid option_id raises ValidationFailure
    invalid_option_answer = Answer(
        fork_id="autonomy",
        option_id="nonexistent_option",
        answered_by="user",
    )
    with pytest.raises(ValidationFailure, match="Invalid option 'nonexistent_option'"):
        resolve_forks(forks, answers=[invalid_option_answer], mode=AutonomyMode.SILENT_AUTOPILOT)

    # Unknown fork_id raises ValidationFailure
    unknown_fork_answer = Answer(
        fork_id="unknown_fork_123",
        option_id="opt",
        answered_by="user",
    )
    with pytest.raises(ValidationFailure, match="Answer references unknown fork"):
        resolve_forks(forks, answers=[unknown_fork_answer], mode=AutonomyMode.SILENT_AUTOPILOT)


def test_decision_store_round_trip_and_user_overrides_auto(
    db_session_factory: sessionmaker[Session],
) -> None:
    """DecisionStore round-trips forks and answers, and enforces user answer precedence over auto."""
    store = DecisionStore(db_session_factory)
    project_id = _create_project(db_session_factory)

    sample_forks = [
        Fork(
            id="f1",
            question="Question 1?",
            options=[
                Option(id="o1", label="Opt 1", tradeoffs="t1", recommended=True),
                Option(id="o2", label="Opt 2", tradeoffs="t2", recommended=False),
            ],
            blocking=False,
        ),
        Fork(
            id="f2",
            question="Question 2?",
            options=[
                Option(id="o3", label="Opt 3", tradeoffs="t3", recommended=True),
                Option(id="o4", label="Opt 4", tradeoffs="t4", recommended=False),
            ],
            blocking=True,
        ),
    ]

    # Save and load forks round trip
    store.save_forks(project_id, sample_forks)
    loaded_forks = store.load_forks(project_id)
    assert len(loaded_forks) == 2
    assert loaded_forks[0].id == "f1"
    assert loaded_forks[1].id == "f2"
    assert loaded_forks[0].options[0].label == "Opt 1"

    # Save initial auto answer
    auto_ans = Answer(fork_id="f1", option_id="o1", answered_by="auto", note="auto default")
    store.save_answers(project_id, [auto_ans])
    loaded_ans = store.load_answers(project_id)
    assert len(loaded_ans) == 1
    assert loaded_ans[0].option_id == "o1"
    assert loaded_ans[0].answered_by == "auto"

    # User answer overrides auto answer
    user_ans = Answer(fork_id="f1", option_id="o2", answered_by="user", note="user choice")
    store.save_answers(project_id, [user_ans])
    loaded_ans2 = store.load_answers(project_id)
    assert len(loaded_ans2) == 1
    assert loaded_ans2[0].option_id == "o2"
    assert loaded_ans2[0].answered_by == "user"
    assert loaded_ans2[0].note == "user choice"

    # Subsequent auto answer CANNOT override user answer
    later_auto = Answer(fork_id="f1", option_id="o1", answered_by="auto", note="attempted override")
    store.save_answers(project_id, [later_auto])
    loaded_ans3 = store.load_answers(project_id)
    assert len(loaded_ans3) == 1
    assert loaded_ans3[0].option_id == "o2"
    assert loaded_ans3[0].answered_by == "user"

    # Nonexistent project raises NotFoundError
    missing_id = new_id()
    with pytest.raises(NotFoundError, match="not found"):
        store.load_forks(missing_id)
    with pytest.raises(NotFoundError, match="not found"):
        store.save_forks(missing_id, sample_forks)
    with pytest.raises(NotFoundError, match="not found"):
        store.load_answers(missing_id)
    with pytest.raises(NotFoundError, match="not found"):
        store.save_answers(missing_id, [user_ans])


def test_fork_validation_and_edge_cases() -> None:
    """Verify validation boundaries on Fork model and alternative-less replacements."""
    # < 2 options
    with pytest.raises(ValueError, match="between 2 and 4 options"):
        Fork(
            id="f_invalid",
            question="Q?",
            options=[Option(id="o1", label="Opt1", tradeoffs="t1", recommended=True)],
            blocking=False,
        )

    # > 4 options
    with pytest.raises(ValueError, match="between 2 and 4 options"):
        Fork(
            id="f_invalid",
            question="Q?",
            options=[
                Option(id="o1", label="Opt1", tradeoffs="t1", recommended=True),
                Option(id="o2", label="Opt2", tradeoffs="t2", recommended=False),
                Option(id="o3", label="Opt3", tradeoffs="t3", recommended=False),
                Option(id="o4", label="Opt4", tradeoffs="t4", recommended=False),
                Option(id="o5", label="Opt5", tradeoffs="t5", recommended=False),
            ],
            blocking=False,
        )

    # 0 recommended
    with pytest.raises(ValueError, match="exactly one recommended"):
        Fork(
            id="f_invalid",
            question="Q?",
            options=[
                Option(id="o1", label="Opt1", tradeoffs="t1", recommended=False),
                Option(id="o2", label="Opt2", tradeoffs="t2", recommended=False),
            ],
            blocking=False,
        )

    # 2 recommended
    with pytest.raises(ValueError, match="exactly one recommended"):
        Fork(
            id="f_invalid",
            question="Q?",
            options=[
                Option(id="o1", label="Opt1", tradeoffs="t1", recommended=True),
                Option(id="o2", label="Opt2", tradeoffs="t2", recommended=True),
            ],
            blocking=False,
        )

    # derive_forks when replace assessment has no alternatives
    assessments = [_make_assessment("unknown-tool", recommendation="replace", alternatives=[])]
    facts = SpecFacts(
        mentions_async=False,
        mentions_threads=True,
        stores_user_data=False,
        mentions_packaging=False,
        desktop_app=False,
        io_heavy=False,
    )
    forks = derive_forks(assessments=assessments, spec_facts=facts, max_forks=10)
    assert len(forks) == 3  # replace, concurrency, autonomy
    rep_fork = forks[0]
    assert rep_fork.id == "replace-unknown-tool"
    alt_opt = rep_fork.options[1]
    assert alt_opt.id == "alternative"
    assert "verified alternative" in alt_opt.label

    # concurrency fork when not io_heavy and mentions_threads is True -> threads is recommended
    conc_fork = forks[1]
    rec_opt = next(o for o in conc_fork.options if o.recommended)
    assert rec_opt.id == "threads"

