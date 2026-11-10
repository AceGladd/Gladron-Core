"""Tests for inception pipeline, footprint report, ADR creation, and lock generation."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import LicensePolicy, SupplyChainPolicy
from app.core.enums import AdrStatus, AutonomyMode
from app.core.errors import AuthError, NotFoundError, ValidationFailure
from app.core.ids import new_id
from app.db.base import Base
from app.db.models_core import Module, Project
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.inception import (
    FootprintReport,
    InceptionPipeline,
    adr_from_decision,
    build_footprint,
    build_project_lock,
)
from app.llm.inception_interview import Answer, DecisionStore, Fork, Option
from app.llm.inception_stack import (
    AxisAssessment,
    Evidence,
    StackAssessment,
    StackChallengeReport,
    TechMention,
)
from app.memory.actor import UserActor
from app.memory.adr import AdrService
from app.memory.brain_store import make_brain_for
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.npm import NpmPackage
from app.techintel.registries.pypi import PypiFile, PypiProject, PypiRelease
from app.techintel.resolver import Candidate, ResolveContext, Selection


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """Yield an in-memory SQLite sessionmaker with initialized schema."""
    db_file = tmp_path / "inception_test.db"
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
    with session_scope(factory) as session:
        proj = Project(
            id=pid,
            name="Inception Test Project",
            target_repo_path=f"/repos/{pid}",
            base_branch="main",
            spec_markdown="# Spec",
            settings_json={},
        )
        session.add(proj)
    return pid


def _dummy_axis(
    rating: str = "LOW",
    rationale: str = "ok",
    evidence: list[Evidence] | None = None,
) -> AxisAssessment:
    return AxisAssessment(
        rating=rating,  # type: ignore[arg-type]  # type check workaround
        rationale=rationale,
        evidence=evidence or [],
    )


def _make_assessment(
    name: str,
    recommendation: str = "keep",
    alternatives: list[str] | None = None,
    attack_rating: str = "LOW",
    attack_evidence: list[Evidence] | None = None,
    footprint_evidence: list[Evidence] | None = None,
) -> StackAssessment:
    return StackAssessment(
        name=name,
        kind="library",
        ops_overhead=_dummy_axis(),
        windows_compat=_dummy_axis(),
        attack_surface=_dummy_axis(rating=attack_rating, evidence=attack_evidence),
        footprint=_dummy_axis(evidence=footprint_evidence),
        recommendation=recommendation,  # type: ignore[arg-type]  # type check workaround
        alternatives=alternatives or [],
    )


class FakeMetadata:
    """In-memory registry and advisory data source."""

    def __init__(self) -> None:
        self.pypi_store: dict[str, PypiProject] = {}
        self.npm_store: dict[str, NpmPackage] = {}
        self.osv_store: dict[tuple[str, str, str], list[OsvVuln]] = {}

    def pypi(self, name: str) -> PypiProject | None:
        return self.pypi_store.get(name.lower())

    def npm(self, name: str) -> NpmPackage | None:
        return self.npm_store.get(name.lower())

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        return list(self.osv_store.get((ecosystem, name.lower(), version), []))

    def repo_for(self, urls: Mapping[str, str | None]) -> RepoInfo | None:
        return RepoInfo(
            full_name="org/repo",
            stars=100,
            archived=False,
            pushed_at=datetime(2026, 1, 1, tzinfo=UTC),
            default_branch="main",
            license_spdx="MIT",
        )

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        return 2


def _make_pypi_pure_project(name: str, version: str = "1.0.0") -> PypiProject:
    wheel_file = PypiFile(
        filename=f"{name}-{version}-py3-none-any.whl",
        packagetype="bdist_wheel",
        upload_time=datetime(2026, 1, 1, tzinfo=UTC),
        yanked=False,
    )
    rel = PypiRelease(version=version, files=[wheel_file])
    return PypiProject(
        name=name,
        summary=f"Package {name}",
        license="MIT",
        releases={version: rel},
        latest=version,
    )


class FakeChallenger:
    """Deterministic challenger fake recording invocation counts."""

    def __init__(self, report: StackChallengeReport) -> None:
        self.report = report
        self.call_count = 0

    async def challenge(
        self,
        project_id: str,
        spec: str,
        *,
        deep: bool = False,
    ) -> StackChallengeReport:
        self.call_count += 1
        return self.report


def test_build_footprint_labels_and_totals() -> None:
    """Verify build_footprint computes totals, labels accurately, and keeps packaging ESTIMATE."""
    assessments = [
        _make_assessment("lib-a"),
        _make_assessment("lib-b"),
        _make_assessment("lib-c"),
    ]
    quarantine_sizes = {
        "lib-a": 5 * 1024 * 1024,
        "lib-b": None,
    }

    report: FootprintReport = build_footprint(assessments, quarantine_sizes)

    row_map = {r.component: r for r in report.rows}
    assert row_map["lib-a"].label == "MEASURED"
    assert row_map["lib-a"].size_bytes == 5 * 1024 * 1024
    assert row_map["lib-a"].source == "quarantine"

    assert row_map["lib-b"].label == "UNKNOWN"
    assert row_map["lib-b"].size_bytes is None

    assert row_map["lib-c"].label == "UNKNOWN"
    assert row_map["lib-c"].size_bytes is None

    assert report.total_measured_bytes == 5 * 1024 * 1024

    assert len(report.packaging) == 4
    for opt in report.packaging:
        assert opt.label == "ESTIMATE"
        assert opt.size_note == "not measured; build a trial package to know"
        assert not re.search(r"\d", opt.size_note)


def test_adr_from_decision_enforce_and_body() -> None:
    """Verify adr_from_decision enforce rules and standard markdown sections."""
    # 1. replace-<slug> fork: chosen option is alternative -> forbidden_dependencies has slug
    fork_replace = Fork(
        id="replace-native-crypto",
        question="Replace native crypto?",
        options=[
            Option(id="keep", label="Keep as specified", tradeoffs="keep", recommended=False),
            Option(
                id="alternative",
                label="Use verified alternative (pure-crypto)",
                tradeoffs="alt",
                recommended=True,
            ),
        ],
        blocking=True,
    )
    ans_replace = Answer(fork_id="replace-native-crypto", option_id="alternative", answered_by="user")
    doc_replace = adr_from_decision(
        key="ADR-002",
        fork=fork_replace,
        answer=ans_replace,
        chosen=fork_replace.options[1],
        alternatives_rejected=[fork_replace.options[0]],
        evidence_summary=["quarantine build failed"],
        on=date(2026, 11, 1),
    )
    assert doc_replace.status == AdrStatus.PROPOSED
    assert doc_replace.enforce.forbidden_dependencies == ("native-crypto",)
    assert "## Context" in doc_replace.body_markdown
    assert "## Decision" in doc_replace.body_markdown
    assert "## Alternatives rejected" in doc_replace.body_markdown
    assert "## Consequences" in doc_replace.body_markdown
    assert "## Security implications" in doc_replace.body_markdown

    # If keep was chosen, forbidden_dependencies should be empty
    ans_keep = Answer(fork_id="replace-native-crypto", option_id="keep", answered_by="user")
    doc_keep = adr_from_decision(
        key="ADR-002",
        fork=fork_replace,
        answer=ans_keep,
        chosen=fork_replace.options[0],
        alternatives_rejected=[fork_replace.options[1]],
        evidence_summary=[],
        on=date(2026, 11, 1),
    )
    assert doc_keep.enforce.forbidden_dependencies == ()

    # 2. persistence fork: choosing sqlite forbids mentioned DB services
    fork_persistence = Fork(
        id="persistence",
        question="Select storage?",
        options=[
            Option(id="sqlite_wal", label="SQLite WAL", tradeoffs="wal", recommended=True),
            Option(id="external_db", label="Postgres service", tradeoffs="pg", recommended=False),
        ],
        blocking=False,
    )
    ans_persistence = Answer(fork_id="persistence", option_id="sqlite_wal", answered_by="user")
    doc_pers = adr_from_decision(
        key="ADR-003",
        fork=fork_persistence,
        answer=ans_persistence,
        chosen=fork_persistence.options[0],
        alternatives_rejected=[fork_persistence.options[1]],
        evidence_summary=[],
        mentioned=["redis", "psycopg2", "requests"],
        on=date(2026, 11, 1),
    )
    assert doc_pers.enforce.forbidden_dependencies == ("psycopg2", "redis")

    # 3. packaging fork: runtime_constraints["packaging"] set
    fork_pkg = Fork(
        id="packaging",
        question="Select packaging?",
        options=[
            Option(id="webview", label="Webview", tradeoffs="web", recommended=True),
            Option(id="nuitka", label="Nuitka", tradeoffs="nuitka", recommended=False),
        ],
        blocking=False,
    )
    doc_pkg = adr_from_decision(
        key="ADR-004",
        fork=fork_pkg,
        answer=Answer(fork_id="packaging", option_id="webview", answered_by="user"),
        chosen=fork_pkg.options[0],
        alternatives_rejected=[fork_pkg.options[1]],
        evidence_summary=[],
        on=date(2026, 11, 1),
    )
    assert doc_pkg.enforce.runtime_constraints == {"packaging": "webview"}


def test_build_project_lock_and_omitted_mentions() -> None:
    """Verify build_project_lock pins valid selections and reports unpinnable mentions in notes."""
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    mentions = [
        TechMention(name="pydantic", kind="library", ecosystem="pypi", source_quote="pydantic"),
        TechMention(name="missing-lib", kind="library", ecosystem="pypi", source_quote="missing-lib"),
    ]

    cand = Candidate(
        version="2.5.0",
        released_at=datetime(2026, 1, 1, tzinfo=UTC),
        yanked=False,
        has_windows_artifact=True,
        native_build_required=False,
        license="MIT",
    )
    selections = {
        "pydantic": Selection(
            pinned=cand,
            latest_stable=cand,
            rejected_newer=(),
            status="pinned",
        ),
        "missing-lib": Selection(
            pinned=None,
            latest_stable=None,
            rejected_newer=(("3.0.0", "rejected"),),
            status="no pinnable release",
        ),
    }

    lock, notes = build_project_lock(
        mentions=mentions,
        selections=selections,
        now=now,
        policy_sha256="0" * 64,
    )

    assert len(lock.components) == 1
    comp = lock.components[0]
    assert comp.id == "pydantic"
    assert comp.pinned == "2.5.0"
    assert comp.decision == "selected during inception"
    assert len(comp.sources) == 1
    assert comp.sources[0].url == "https://pypi.org/pypi/pydantic/json"

    assert len(notes) == 1
    assert "missing-lib" in notes[0]


@pytest.mark.asyncio
async def test_pipeline_lifecycle_pending_answer_and_approval(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Pipeline: first run yields needs_decision; answering then re-running produces lock and ADRs."""
    project_id = _create_project(db_session_factory)
    lock_file = tmp_path / "locks" / f"tech-lock-{project_id}.json"

    metadata = FakeMetadata()
    metadata.pypi_store["pure-lib"] = _make_pypi_pure_project("pure-lib")

    rep = StackChallengeReport(
        assessments=[
            _make_assessment(
                "native-lib",
                recommendation="replace",
                alternatives=["pure-lib"],
                footprint_evidence=[Evidence(kind="quarantine_size", detail="2097152 bytes")],
            ),
            _make_assessment(
                "pure-lib",
                recommendation="keep",
                footprint_evidence=[Evidence(kind="quarantine_size", detail="1048576 bytes")],
            ),
        ],
        generated_at="2026-11-01T12:00:00Z",
        notes=["Stack challenge complete"],
    )
    fake_challenger = FakeChallenger(rep)

    brain_dir = tmp_path / "brains"
    brain_dir.mkdir(parents=True, exist_ok=True)
    brain_factory = make_brain_for(brain_dir)
    adr_service = AdrService(db_session_factory, brain_for=brain_factory)
    decisions_store = DecisionStore(db_session_factory)

    def context_for(_: str | None) -> ResolveContext:
        return ResolveContext(
            policy=SupplyChainPolicy(min_release_age_days=0),
            licenses=LicensePolicy(allowed=["MIT"], review=[]),
            python_version="3.11",
        )

    pipeline = InceptionPipeline(
        challenger=fake_challenger,  # type: ignore[arg-type]  # type check workaround
        decisions=decisions_store,
        adrs=adr_service,
        metadata=metadata,
        lock_path_for=lambda _: lock_file,
        context_for=context_for,
        policy_sha256="0" * 64,
        session_factory=db_session_factory,
    )

    spec = "We need native-lib and pure-lib for desktop execution on windows with sqlite database."

    # 1. First run: collaborative mode leaves replace-native-lib (blocking) pending
    res1 = await pipeline.run(project_id, spec, mode=AutonomyMode.COLLABORATIVE_PARTNER)
    assert res1.status == "needs_decision"
    assert len(res1.pending_forks) > 0
    assert any(f.id == "replace-native-lib" for f in res1.pending_forks)
    assert res1.lock_path is None
    assert not lock_file.exists()

    # 2. Answer the blocking fork
    actor = UserActor(name="tester", channel="api")
    pipeline.answer(project_id, "replace-native-lib", "alternative", actor=actor, note="replace with pure")

    # 3. Second run: now ready, generates lock and ADRs
    res2 = await pipeline.run(project_id, spec, mode=AutonomyMode.COLLABORATIVE_PARTNER)
    assert res2.status == "awaiting_plan_approval"
    assert len(res2.pending_forks) == 0
    assert res2.lock_path == lock_file
    assert lock_file.is_file()

    # ADRs created: ADR-001 (tech stack) plus answered non-autonomy forks
    assert "ADR-001" in res2.adr_keys
    adr1 = adr_service.get(project_id, "ADR-001")
    assert adr1.status == AdrStatus.PROPOSED
    assert adr1.title == "Tech Stack Selection"

    assert len(res2.adr_keys) >= 2
    # Verify footprint report is populated
    assert res2.footprint is not None
    assert res2.footprint.total_measured_bytes > 0

    # Ensure no modules were created in the database during inception
    with session_scope(db_session_factory) as s:
        mods = s.scalars(select(Module).where(Module.project_id == project_id)).all()
        assert len(mods) == 0


@pytest.mark.asyncio
async def test_resumability_and_spec_change(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Pipeline reuses saved challenge report when spec hash matches, re-runs on spec change."""
    project_id = _create_project(db_session_factory)
    lock_file = tmp_path / "lock.json"

    rep = StackChallengeReport(
        assessments=[_make_assessment("pure-lib")],
        generated_at="2026-11-01T12:00:00Z",
        notes=[],
    )
    fake_challenger = FakeChallenger(rep)

    brain_dir = tmp_path / "brains"
    brain_factory = make_brain_for(brain_dir)
    adr_service = AdrService(db_session_factory, brain_for=brain_factory)
    decisions_store = DecisionStore(db_session_factory)

    pipeline = InceptionPipeline(
        challenger=fake_challenger,  # type: ignore[arg-type]  # type check workaround
        decisions=decisions_store,
        adrs=adr_service,
        metadata=FakeMetadata(),
        lock_path_for=lambda _: lock_file,
        context_for=lambda _: ResolveContext(
            policy=SupplyChainPolicy(min_release_age_days=0),
            licenses=LicensePolicy(allowed=["MIT"], review=[]),
        ),
        policy_sha256="0" * 64,
        session_factory=db_session_factory,
    )

    spec_a = "Architecture version A."
    await pipeline.run(project_id, spec_a, mode=AutonomyMode.SILENT_AUTOPILOT)
    assert fake_challenger.call_count == 1

    # Second run with same spec -> reused, call_count stays 1
    await pipeline.run(project_id, spec_a, mode=AutonomyMode.SILENT_AUTOPILOT)
    assert fake_challenger.call_count == 1

    # Third run with modified spec -> re-runs challenge, call_count increments to 2
    spec_b = "Architecture version B modified."
    await pipeline.run(project_id, spec_b, mode=AutonomyMode.SILENT_AUTOPILOT)
    assert fake_challenger.call_count == 2


@pytest.mark.asyncio
async def test_silent_autopilot_pends_on_copyleft_mention(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Silent autopilot auto-answers standard forks but still pends on mandatory copyleft conflicts."""
    project_id = _create_project(db_session_factory)
    lock_file = tmp_path / "lock.json"

    # Assessment with copyleft rationale
    rep = StackChallengeReport(
        assessments=[
            _make_assessment(
                "gpl-tool",
                recommendation="replace",
                attack_rating="HIGH",
                attack_evidence=[Evidence(kind="license", detail="copyleft GPL-3.0 license conflict")],
            )
        ],
        generated_at="2026-11-01T12:00:00Z",
        notes=[],
    )
    fake_challenger = FakeChallenger(rep)

    brain_dir = tmp_path / "brains"
    brain_factory = make_brain_for(brain_dir)
    adr_service = AdrService(db_session_factory, brain_for=brain_factory)
    decisions_store = DecisionStore(db_session_factory)

    pipeline = InceptionPipeline(
        challenger=fake_challenger,  # type: ignore[arg-type]  # type check workaround
        decisions=decisions_store,
        adrs=adr_service,
        metadata=FakeMetadata(),
        lock_path_for=lambda _: lock_file,
        context_for=lambda _: ResolveContext(
            policy=SupplyChainPolicy(min_release_age_days=0),
            licenses=LicensePolicy(allowed=["MIT"], review=[]),
        ),
        policy_sha256="0" * 64,
        session_factory=db_session_factory,
    )

    spec = "Spec with copyleft dependency."
    res = await pipeline.run(project_id, spec, mode=AutonomyMode.SILENT_AUTOPILOT)

    # Must pend on mandatory license conflict
    assert res.status == "needs_decision"
    pending_ids = [f.id for f in res.pending_forks]
    assert "mandatory-license-conflict" in pending_ids


@pytest.mark.asyncio
async def test_strict_mode_answers_non_mandatory_except_autonomy(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Strict architect answers non-mandatory forks with defaults while leaving autonomy pending."""
    project_id = _create_project(db_session_factory)
    lock_file = tmp_path / "lock.json"

    rep = StackChallengeReport(
        assessments=[_make_assessment("pure-lib", recommendation="keep")],
        generated_at="2026-11-01T12:00:00Z",
        notes=[],
    )
    fake_challenger = FakeChallenger(rep)

    brain_dir = tmp_path / "brains"
    brain_factory = make_brain_for(brain_dir)
    adr_service = AdrService(db_session_factory, brain_for=brain_factory)
    decisions_store = DecisionStore(db_session_factory)

    pipeline = InceptionPipeline(
        challenger=fake_challenger,  # type: ignore[arg-type]  # type check workaround
        decisions=decisions_store,
        adrs=adr_service,
        metadata=FakeMetadata(),
        lock_path_for=lambda _: lock_file,
        context_for=lambda _: ResolveContext(
            policy=SupplyChainPolicy(min_release_age_days=0),
            licenses=LicensePolicy(allowed=["MIT"], review=[]),
        ),
        policy_sha256="0" * 64,
        session_factory=db_session_factory,
    )

    spec = "Spec for desktop with sqlite."
    res = await pipeline.run(project_id, spec, mode=AutonomyMode.STRICT_ARCHITECT)

    # In strict mode, packaging and persistence are auto-answered, but autonomy stays pending
    assert res.status == "needs_decision"
    pending_ids = [f.id for f in res.pending_forks]
    assert pending_ids == ["autonomy"]


def test_answer_validation_and_actor_requirements(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """pipeline.answer requires a valid UserActor and validates fork and option identifiers."""
    project_id = _create_project(db_session_factory)
    decisions_store = DecisionStore(db_session_factory)

    decisions_store.save_forks(
        project_id,
        [
            Fork(
                id="f1",
                question="Q1?",
                options=[
                    Option(id="opt1", label="Opt 1", tradeoffs="t1", recommended=True),
                    Option(id="opt2", label="Opt 2", tradeoffs="t2", recommended=False),
                ],
                blocking=False,
            )
        ],
    )

    brain_dir = tmp_path / "brains"
    brain_factory = make_brain_for(brain_dir)
    adr_service = AdrService(db_session_factory, brain_for=brain_factory)

    pipeline = InceptionPipeline(
        challenger=FakeChallenger(StackChallengeReport(assessments=[], generated_at="now")),  # type: ignore[arg-type]  # type check workaround
        decisions=decisions_store,
        adrs=adr_service,
        metadata=FakeMetadata(),
        lock_path_for=lambda pid: tmp_path / "lock.json",
        context_for=lambda _: ResolveContext(
            policy=SupplyChainPolicy(),
            licenses=LicensePolicy(allowed=["MIT"], review=[]),
        ),
        policy_sha256="0" * 64,
        session_factory=db_session_factory,
    )

    # 1. Non-UserActor raises AuthError
    with pytest.raises(AuthError, match="requires an authenticated user"):
        pipeline.answer(project_id, "f1", "opt1", actor="system")  # type: ignore[arg-type]  # type check workaround

    # 2. Invalid fork id raises ValidationFailure
    user = UserActor(name="alice", channel="api")
    with pytest.raises(ValidationFailure, match="Fork 'unknown_fork' not found"):
        pipeline.answer(project_id, "unknown_fork", "opt1", actor=user)

    # 3. Invalid option id raises ValidationFailure
    with pytest.raises(ValidationFailure, match="Invalid option 'opt_bad'"):
        pipeline.answer(project_id, "f1", "opt_bad", actor=user)

    # 4. Valid answer succeeds
    pipeline.answer(project_id, "f1", "opt1", actor=user, note="approved")
    answers = decisions_store.load_answers(project_id)
    assert len(answers) == 1
    assert answers[0].fork_id == "f1"
    assert answers[0].option_id == "opt1"
    assert answers[0].note == "approved"

    # 5. Nonexistent project in answer raises NotFoundError
    missing_id = new_id()
    with pytest.raises(NotFoundError, match="not found"):
        pipeline.answer(missing_id, "f1", "opt1", actor=user)
