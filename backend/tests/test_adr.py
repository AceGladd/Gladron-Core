"""Comprehensive test suite for ADR domain model, parser, and service."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import AdrStatus
from app.core.errors import (
    AuthError,
    NotFoundError,
    PolicyViolation,
    ValidationFailure,
)
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.memory.actor import UserActor
from app.memory.adr import (
    ADR_TRANSITIONS,
    AdrDoc,
    AdrService,
    EnforceRules,
    adr_filename,
    apply_polished_body,
    draft_from_facts,
    merge_enforce,
    parse_adr,
    render_adr,
    slugify,
)
from app.memory.brain_store import BrainStore, make_brain_for

PID: str = "1234567890abcdef1234567890abcdef"


@pytest.fixture
def db_session_factory() -> Iterator[sessionmaker[Session]]:
    """Provide clean in-memory database with metadata created."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def adr_env(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]]:
    """Provide configured AdrService, BrainStore, UserActor, and Project."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    brain_factory = make_brain_for(projects_dir)

    with session_scope(db_session_factory) as s:
        p = models_core.Project(
            id=PID,
            name="Alpha Project",
            target_repo_path=str(tmp_path / "repo"),
        )
        s.add(p)

    service = AdrService(db_session_factory, brain_for=brain_factory)
    brain = brain_factory(PID)
    actor = UserActor("tester", "api")
    return service, brain, actor, db_session_factory


M023_SAMPLE: str = """---
id: ADR-001
title: "Tech stack selection"
status: ACCEPTED
date: 2026-10-28
enforce:
  forbidden_dependencies: ["graphify", "graphify-cli"]
  runtime_constraints: {python_min: "3.11"}
  no_network_at_runtime_for: ["codemap"]
---

# ADR-001: Tech Stack Selection and Dependency Governance

## Context
Gladron Core requires a hardened, modern, zero-telemetry technology foundation.

## Decision
The authoritative technology stack is defined in tech-lock.json.
"""


def test_parse_m023_sample() -> None:
    """Verify that M0.23 sample parses exactly into AdrDoc."""
    doc = parse_adr(M023_SAMPLE)
    assert doc.key == "ADR-001"
    assert doc.title == "Tech stack selection"
    assert doc.status == AdrStatus.ACCEPTED
    assert doc.date == date(2026, 10, 28)
    assert doc.supersedes is None
    assert doc.enforce.forbidden_dependencies == ("graphify", "graphify-cli")
    assert doc.enforce.runtime_constraints == {"python_min": "3.11"}
    assert doc.enforce.no_network_at_runtime_for == ("codemap",)
    assert "## Context" in doc.body_markdown
    assert "## Decision" in doc.body_markdown


def test_render_parse_render_fixed_point() -> None:
    """Verify render_adr(parse_adr(x)) is a fixed point after one round."""
    parsed = parse_adr(M023_SAMPLE)
    rendered_1 = render_adr(parsed)
    parsed_2 = parse_adr(rendered_1)
    rendered_2 = render_adr(parsed_2)
    assert rendered_1 == rendered_2
    assert parsed == parsed_2

    # Test with supersedes and full enforce fields
    doc_full = AdrDoc(
        key="ADR-042",
        title="Microservice Partitioning",
        status=AdrStatus.PROPOSED,
        date=date(2026, 11, 15),
        supersedes="ADR-010",
        enforce=EnforceRules(
            forbidden_dependencies=("bad-dep", "legacy-pkg"),
            required_layers=("app/core->app/db",),
            forbidden_imports=("os.system",),
            runtime_constraints={"timeout": "30", "workers": "4"},
            no_network_at_runtime_for=("worker", "gate"),
        ),
        body_markdown="## Context\nDetailed context here.\n\n## Decision\nMicroservices partitioned.",
    )
    rendered_full_1 = render_adr(doc_full)
    parsed_full_1 = parse_adr(rendered_full_1)
    rendered_full_2 = render_adr(parsed_full_1)
    assert rendered_full_1 == rendered_full_2
    assert parsed_full_1 == doc_full

    # Test with empty enforce and empty body
    doc_empty = AdrDoc(
        key="ADR-099",
        title="Empty Enforce",
        status=AdrStatus.PROPOSED,
        date=date(2026, 1, 1),
    )
    rendered_empty_1 = render_adr(doc_empty)
    parsed_empty_1 = parse_adr(rendered_empty_1)
    rendered_empty_2 = render_adr(parsed_empty_1)
    assert rendered_empty_1 == rendered_empty_2


def test_malformed_inputs_rejected_with_line_numbers() -> None:
    """Verify each malformed input is rejected with line number in ValidationFailure."""
    # 1. Tab indent
    tab_md = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n\tforbidden_dependencies: [\"a\"]\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*tab"):
        parse_adr(tab_md)

    # 2. &anchor
    anchor_md = (
        "---\nid: &anc ADR-001\ntitle: \"T\"\nstatus: PROPOSED\n"
        "date: 2026-10-28\nenforce: {}\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 2.*anchor"):
        parse_adr(anchor_md)

    # 3. Duplicate key
    dup_md = (
        "---\nid: ADR-001\nid: ADR-002\ntitle: \"T\"\nstatus: PROPOSED\n"
        "date: 2026-10-28\nenforce: {}\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 3.*duplicate key 'id'"):
        parse_adr(dup_md)

    # 4. Unknown enforce key 'evil'
    evil_md = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  evil: [\"bad\"]\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*unknown enforce key 'evil'"):
        parse_adr(evil_md)

    # 5. Missing status
    missing_status_md = "---\nid: ADR-001\ntitle: \"T\"\ndate: 2026-10-28\nenforce: {}\n---\nBody"
    with pytest.raises(ValidationFailure, match=r"line 5.*missing required field 'status'"):
        parse_adr(missing_status_md)

    # 6. Bad date
    bad_date_md = "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-02-31\nenforce: {}\n---\nBody"
    with pytest.raises(ValidationFailure, match=r"line 5.*invalid date"):
        parse_adr(bad_date_md)

    # 7. Bad status
    bad_status_md = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: UNKNOWN_STATUS\ndate: 2026-10-28\n"
        "enforce: {}\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 4.*invalid status"):
        parse_adr(bad_status_md)

    # 8. 3-level nesting
    nesting_md = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n   forbidden_dependencies: [\"a\"]\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*nested blocks deeper than two levels"):
        parse_adr(nesting_md)

    # 9. Flow list with unterminated bracket
    unterminated_list_md = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: [\"a\", \"b\"\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*flow list"):
        parse_adr(unterminated_list_md)

    # 10. Plain item containing semicolon
    semicolon_md = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: [item;bad]\n---\nBody"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*invalid characters"):
        parse_adr(semicolon_md)

    # 11. Document does not start with ---
    with pytest.raises(ValidationFailure, match=r"line 1.*must start with"):
        parse_adr("id: ADR-001\n---\n")

    # 12. Unclosed front matter
    with pytest.raises(ValidationFailure, match=r"unclosed front matter"):
        parse_adr("---\nid: ADR-001\n")


def test_title_fallback_to_body_heading() -> None:
    """Verify fallback to first # <heading> in body when title is omitted from front matter."""
    md_with_heading = """---
id: ADR-005
status: PROPOSED
date: 2026-10-29
enforce: {}
---

# ADR-005: Architecture Decoupling Plan

Detailed body text.
"""
    doc = parse_adr(md_with_heading)
    assert doc.title == "Architecture Decoupling Plan"

    # Heading without ADR prefix
    md_plain_heading = """---
id: ADR-006
status: PROPOSED
date: 2026-10-29
enforce: {}
---

# Clean Architecture Strategy
"""
    doc_plain = parse_adr(md_plain_heading)
    assert doc_plain.title == "Clean Architecture Strategy"

    # Missing from both raises ValidationFailure
    md_no_title = """---
id: ADR-007
status: PROPOSED
date: 2026-10-29
enforce: {}
---

Just body text without any heading.
"""
    with pytest.raises(ValidationFailure, match=r"missing title"):
        parse_adr(md_no_title)


def test_unicode_title_roundtrip() -> None:
    """Verify Unicode title round-trip through render and parse."""
    doc = AdrDoc(
        key="ADR-012",
        title="Geli\u015ftirme Raporu: \xdcr\xfcn & \xd6zellikler (\u4e2d\u6587 \U0001f680)",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        enforce=EnforceRules(),
        body_markdown="## Context\nTest Unicode support.",
    )
    rendered = render_adr(doc)
    parsed = parse_adr(rendered)
    assert parsed.title == doc.title


def test_merge_enforce() -> None:
    """Verify merge_enforce ordering, deduplication, and later-wins runtime constraints."""
    r1 = EnforceRules(
        forbidden_dependencies=("dep-a", "dep-b"),
        required_layers=("app/core->app/db",),
        forbidden_imports=("imp-1",),
        runtime_constraints={"python_min": "3.11", "workers": "2"},
        no_network_at_runtime_for=("codemap",),
    )
    r2 = EnforceRules(
        forbidden_dependencies=("dep-b", "dep-c"),
        required_layers=("app/api->app/core",),
        forbidden_imports=("imp-2", "imp-1"),
        runtime_constraints={"python_min": "3.12", "timeout": "60"},
        no_network_at_runtime_for=("worker",),
    )

    merged = merge_enforce([r1, r2])
    assert merged.forbidden_dependencies == ("dep-a", "dep-b", "dep-c")
    assert merged.required_layers == ("app/core->app/db", "app/api->app/core")
    assert merged.forbidden_imports == ("imp-1", "imp-2")
    assert merged.runtime_constraints == {
        "python_min": "3.12",  # later wins
        "workers": "2",
        "timeout": "60",
    }
    assert merged.no_network_at_runtime_for == ("codemap", "worker")


def test_slugify_cases() -> None:
    """Verify slugify handling of Turkish chars, empty strings, and 50 char cap."""
    # Turkish characters
    assert slugify("T\xfcrk\xe7e Ba\u015fl\u0131k ve I\u015f\u0131k") == "turkce-baslik-ve-isik"

    # Empty / non-alphanumeric fallback to untitled
    assert slugify("") == "untitled"
    assert slugify("---") == "untitled"
    assert slugify("   \t  ") == "untitled"
    assert slugify("!@#$%^&*()") == "untitled"

    # 50 character cap
    long_title = "a" * 80
    assert len(slugify(long_title)) == 50
    assert slugify(long_title) == "a" * 50

    hyphen_edge = ("word-" * 20)[:55]
    slug = slugify(hyphen_edge)
    assert len(slug) <= 50
    assert not slug.endswith("-")


def test_draft_from_facts() -> None:
    """Verify draft_from_facts produces deterministic golden body and redacts secrets."""
    doc = draft_from_facts(
        key="ADR-003",
        module_order=2,
        module_title="Database Layer",
        diff_stat="+ 120 lines in backend/app/db/session.py",
        decisions=["Use SQLAlchemy async session", "Store events in SQLite WAL mode"],
        findings_summary=["Gate security check passed", "No unpinned dependencies"],
        new_dependencies=["sqlalchemy", "aiosqlite"],
        on=date(2026, 10, 29),
    )

    assert doc.key == "ADR-003"
    assert doc.title == "Module 2: Database Layer"
    assert doc.status == AdrStatus.PROPOSED
    assert doc.date == date(2026, 10, 29)
    assert doc.enforce.is_empty()

    expected_body = """## Context
Diff stat: + 120 lines in backend/app/db/session.py

## Decision
- Use SQLAlchemy async session
- Store events in SQLite WAL mode

## Alternatives rejected
None recorded.

## Consequences
- sqlalchemy
- aiosqlite

## Security implications
- Gate security check passed
- No unpinned dependencies"""

    assert doc.body_markdown == expected_body

    # Determinism
    doc_repeat = draft_from_facts(
        key="ADR-003",
        module_order=2,
        module_title="Database Layer",
        diff_stat="+ 120 lines in backend/app/db/session.py",
        decisions=["Use SQLAlchemy async session", "Store events in SQLite WAL mode"],
        findings_summary=["Gate security check passed", "No unpinned dependencies"],
        new_dependencies=["sqlalchemy", "aiosqlite"],
        on=date(2026, 10, 29),
    )
    assert doc == doc_repeat

    # Redaction of fake AWS key in diff_stat
    fake_key = "AKIA" + "0000111122223333"
    doc_secret = draft_from_facts(
        key="ADR-004",
        module_order=3,
        module_title="Auth Setup",
        diff_stat=f"+ KEY = '{fake_key}' in config.py",
        decisions=[],
        findings_summary=[],
        new_dependencies=[],
        on=date(2026, 10, 29),
    )
    assert fake_key not in doc_secret.body_markdown
    assert "[REDACTED]" in doc_secret.body_markdown
    assert "No new dependencies." in doc_secret.body_markdown
    assert "None recorded." in doc_secret.body_markdown


def test_apply_polished_body() -> None:
    """Verify apply_polished_body replaces body while preserving fields and blocking smuggling."""
    doc = AdrDoc(
        key="ADR-010",
        title="Original Title",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        enforce=EnforceRules(forbidden_dependencies=("dep-1",)),
        body_markdown="Original body",
    )

    polished = "## Refined Context\nPolished content."
    new_doc = apply_polished_body(doc, polished)
    assert new_doc.body_markdown == polished
    assert new_doc.key == doc.key
    assert new_doc.title == doc.title
    assert new_doc.status == doc.status
    assert new_doc.date == doc.date
    assert new_doc.enforce == doc.enforce

    # Empty text rejected
    with pytest.raises(ValidationFailure, match="empty"):
        apply_polished_body(doc, "   \n  ")

    # Starting with --- rejected
    with pytest.raises(ValidationFailure, match="front matter marker"):
        apply_polished_body(doc, "---\nSneak in")

    # Smuggling enforce block within 3 lines of --- rejected
    smuggle = "Text line\n---\nforbidden: evil\nenforce:\n  forbidden_dependencies: ['smuggled']\n"
    with pytest.raises(ValidationFailure, match="smuggling"):
        apply_polished_body(doc, smuggle)

    # Oversize body (> 60000 chars)
    with pytest.raises(ValidationFailure, match="exceeds maximum length"):
        apply_polished_body(doc, "x" * 60001)


def test_adr_service_next_key_and_crud(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Verify next_key sequence and full create/get/list round trip with brain mirror file."""
    service, brain, _, _ = adr_env

    # next_key starts at ADR-001
    assert service.next_key(PID) == "ADR-001"

    doc = AdrDoc(
        key="ADR-001",
        title="Architecture Foundation",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        enforce=EnforceRules(forbidden_dependencies=("forbidden-pkg",)),
        body_markdown="## Context\nInitial setup.",
    )

    created = service.create(PID, doc)
    assert created.key == "ADR-001"

    # Mirror file exists in brain
    mirror_filename = adr_filename(doc)
    rel_path = f"knowledge/adr/{mirror_filename}"
    assert brain.exists(rel_path)
    assert "Architecture Foundation" in brain.read_text(rel_path)

    # get preserves original doc.date
    fetched = service.get(PID, "ADR-001")
    assert fetched.key == "ADR-001"
    assert fetched.title == "Architecture Foundation"
    assert fetched.date == date(2026, 10, 29)
    assert fetched.status == AdrStatus.PROPOSED
    assert fetched.enforce.forbidden_dependencies == ("forbidden-pkg",)

    # next_key increments to ADR-002
    assert service.next_key(PID) == "ADR-002"

    # Duplicate key creation rejected
    with pytest.raises(ValidationFailure, match="already exists"):
        service.create(PID, doc)

    # Status SUPERSEDED or REJECTED not allowed at creation
    doc_superseded = doc.model_copy(update={"key": "ADR-002", "status": AdrStatus.SUPERSEDED})
    with pytest.raises(ValidationFailure, match="not allowed at creation"):
        service.create(PID, doc_superseded)

    doc_rejected = doc.model_copy(update={"key": "ADR-003", "status": AdrStatus.REJECTED})
    with pytest.raises(ValidationFailure, match="not allowed at creation"):
        service.create(PID, doc_rejected)

    # List all
    all_adrs = service.list(PID)
    assert len(all_adrs) == 1
    assert all_adrs[0].key == "ADR-001"


def test_adr_service_transitions_and_actor_requirements(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Verify state transitions and strict UserActor authentication requirements."""
    service, brain, actor, _ = adr_env

    doc1 = AdrDoc(
        key="ADR-001",
        title="Decision One",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        body_markdown="Body 1",
    )
    doc2 = AdrDoc(
        key="ADR-002",
        title="Decision Two",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        body_markdown="Body 2",
    )
    service.create(PID, doc1)
    service.create(PID, doc2)

    # Auth checks with misuse
    with pytest.raises(AuthError):
        service.accept(PID, "ADR-001", actor="not-an-actor")  # type: ignore[arg-type]  # intentional misuse test
    with pytest.raises(AuthError):
        service.reject(PID, "ADR-002", actor=None)  # type: ignore[arg-type]  # intentional misuse test

    # Accept ADR-001
    accepted = service.accept(PID, "ADR-001", actor=actor)
    assert accepted.status == AdrStatus.ACCEPTED
    assert service.get(PID, "ADR-001").status == AdrStatus.ACCEPTED
    assert "status: ACCEPTED" in brain.read_text(f"knowledge/adr/{adr_filename(accepted)}")

    # Illegal transition: cannot accept already accepted ADR
    with pytest.raises(ValidationFailure, match="cannot transition"):
        service.accept(PID, "ADR-001", actor=actor)

    # Reject ADR-002
    rejected = service.reject(PID, "ADR-002", actor=actor)
    assert rejected.status == AdrStatus.REJECTED
    assert service.get(PID, "ADR-002").status == AdrStatus.REJECTED
    assert "status: REJECTED" in brain.read_text(f"knowledge/adr/{adr_filename(rejected)}")

    # Illegal transition: cannot reject already rejected ADR
    with pytest.raises(ValidationFailure, match="cannot transition"):
        service.reject(PID, "ADR-002", actor=actor)


def test_adr_service_update_draft(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Verify update_draft updates PROPOSED draft and rejects mutation on ACCEPTED ADR."""
    service, brain, actor, _ = adr_env

    doc = AdrDoc(
        key="ADR-001",
        title="Initial Draft Title",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        body_markdown="Old body",
    )
    service.create(PID, doc)

    old_filename = adr_filename(doc)
    assert brain.exists(f"knowledge/adr/{old_filename}")

    # Update draft title, body, and enforce
    updated = service.update_draft(
        PID,
        "ADR-001",
        actor=actor,
        title="Renamed Draft Title",
        body_markdown="New updated body",
        enforce=EnforceRules(forbidden_dependencies=("dep-x",)),
    )

    assert updated.title == "Renamed Draft Title"
    assert updated.body_markdown == "New updated body"
    assert updated.enforce.forbidden_dependencies == ("dep-x",)

    # Old mirror file deleted, new mirror file created
    new_filename = adr_filename(updated)
    assert not brain.exists(f"knowledge/adr/{old_filename}")
    assert brain.exists(f"knowledge/adr/{new_filename}")

    # Accept the ADR
    service.accept(PID, "ADR-001", actor=actor)

    # Mutation on ACCEPTED ADR raises PolicyViolation
    with pytest.raises(PolicyViolation, match="accepted ADRs are immutable"):
        service.update_draft(PID, "ADR-001", actor=actor, title="Try to mutate")


def test_adr_service_supersede_chain(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Verify supersede chain: ADR-001 ACCEPTED, ADR-002 PROPOSED.

    After supersede ADR-001 is SUPERSEDED, and ADR-002 links to it.
    """
    service, brain, actor, _ = adr_env

    doc1 = AdrDoc(
        key="ADR-001",
        title="Monolith Architecture",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 28),
        body_markdown="Monolith design",
    )
    doc2 = AdrDoc(
        key="ADR-002",
        title="Modular Architecture",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        body_markdown="Modular design",
    )
    service.create(PID, doc1)
    service.create(PID, doc2)

    # Superseding non-ACCEPTED ADR-001 fails
    with pytest.raises(ValidationFailure, match=r"cannot supersede.*expected ACCEPTED"):
        service.supersede(PID, "ADR-001", "ADR-002", actor=actor)

    # Accept ADR-001 first
    service.accept(PID, "ADR-001", actor=actor)

    # Now supersede
    new_doc = service.supersede(PID, "ADR-001", "ADR-002", actor=actor)
    assert new_doc.key == "ADR-002"
    assert new_doc.supersedes == "ADR-001"

    old_doc = service.get(PID, "ADR-001")
    assert old_doc.status == AdrStatus.SUPERSEDED

    # Check mirror files re-rendered
    assert "status: SUPERSEDED" in brain.read_text(f"knowledge/adr/{adr_filename(old_doc)}")
    assert "supersedes: ADR-001" in brain.read_text(f"knowledge/adr/{adr_filename(new_doc)}")


def test_adr_service_enforce_rules_for_and_import(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Verify enforce_rules_for unions ACCEPTED ADRs and import_from_markdown incorporates M0.23 sample."""
    service, _, actor, _ = adr_env

    # 1. Import M0.23 sample
    doc_imported = service.import_from_markdown(PID, M023_SAMPLE)
    assert doc_imported.key == "ADR-001"
    assert doc_imported.status == AdrStatus.ACCEPTED

    # Verify enforce_rules_for contains graphify and graphify-cli
    rules = service.enforce_rules_for(PID)
    assert "graphify" in rules.forbidden_dependencies
    assert "graphify-cli" in rules.forbidden_dependencies
    assert rules.runtime_constraints.get("python_min") == "3.11"
    assert "codemap" in rules.no_network_at_runtime_for

    # 2. Add second proposed ADR (should NOT be included in enforce_rules_for)
    doc_prop = AdrDoc(
        key="ADR-002",
        title="Proposed Guard",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        enforce=EnforceRules(forbidden_dependencies=("proposed-dep",)),
    )
    service.create(PID, doc_prop)
    rules_still_1 = service.enforce_rules_for(PID)
    assert "proposed-dep" not in rules_still_1.forbidden_dependencies

    # 3. Accept second ADR -> now both are unioned
    service.accept(PID, "ADR-002", actor=actor)
    rules_both = service.enforce_rules_for(PID)
    assert "graphify" in rules_both.forbidden_dependencies
    assert "proposed-dep" in rules_both.forbidden_dependencies


def test_adr_service_repo_files(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Verify repo_files returns docs/adr/<filename> with rendered markdown."""
    service, _, _, _ = adr_env

    doc = AdrDoc(
        key="ADR-001",
        title="Repository Governance",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        body_markdown="## Context\nGovernance rule.",
    )
    service.create(PID, doc)

    repo_map = service.repo_files(PID, "ADR-001")
    expected_path = f"docs/adr/{adr_filename(doc)}"
    assert expected_path in repo_map
    assert "Repository Governance" in repo_map[expected_path]
    assert "---" in repo_map[expected_path]


def test_fake_aws_key_redacted_in_mirror_file(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Verify body containing fake AWS key is redacted in brain mirror file."""
    service, brain, _, _ = adr_env

    fake_key = "AKIA" + "0000111122223333"
    doc = AdrDoc(
        key="ADR-001",
        title="Secret Handling",
        status=AdrStatus.PROPOSED,
        date=date(2026, 10, 29),
        body_markdown=f"Sensitive key: {fake_key}",
    )
    service.create(PID, doc)

    mirror_path = f"knowledge/adr/{adr_filename(doc)}"
    mirror_content = brain.read_text(mirror_path)
    assert fake_key not in mirror_content
    assert "[REDACTED]" in mirror_content


def test_adr_transitions_map() -> None:
    """Verify exact transition constraints defined in ADR_TRANSITIONS."""
    assert ADR_TRANSITIONS[AdrStatus.PROPOSED] == frozenset({AdrStatus.ACCEPTED, AdrStatus.REJECTED})
    assert ADR_TRANSITIONS[AdrStatus.ACCEPTED] == frozenset({AdrStatus.SUPERSEDED})
    assert ADR_TRANSITIONS[AdrStatus.SUPERSEDED] == frozenset()
    assert ADR_TRANSITIONS[AdrStatus.REJECTED] == frozenset()


def test_enforce_rules_validators_and_empty() -> None:
    """Verify EnforceRules field validators and is_empty helper."""
    assert EnforceRules().is_empty() is True
    assert EnforceRules(forbidden_dependencies=("a",)).is_empty() is False

    with pytest.raises(ValueError, match="at most 100 entries"):
        EnforceRules(forbidden_dependencies=tuple(f"d{i}" for i in range(101)))

    with pytest.raises(ValueError, match="at most 200 characters"):
        EnforceRules(forbidden_dependencies=("x" * 201,))

    with pytest.raises(ValueError, match="at most 100 entries"):
        EnforceRules(required_layers=tuple(f"a->b{i}" for i in range(101)))

    with pytest.raises(ValueError, match="at most 200 characters"):
        EnforceRules(required_layers=("a->" + ("b" * 200),))

    with pytest.raises(ValueError, match="must match pattern"):
        EnforceRules(required_layers=("invalid_layer_without_arrow",))


def test_parser_edge_cases_and_error_branches() -> None:
    """Exercise parser branches: json decode errors, empty items, anchors, and missing fields."""
    # JSON decode error in scalar
    bad_json_scalar = (
        "---\nid: ADR-001\ntitle: \"broken json\nstatus: PROPOSED\n"
        "date: 2026-10-28\nenforce: {}\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 3.*invalid JSON string"):
        parse_adr(bad_json_scalar)

    # Flow list unterminated quote
    bad_json_flow = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: [\"broken]\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*unterminated quote in flow list"):
        parse_adr(bad_json_flow)

    # Flow list empty item
    empty_item_flow = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: [a, , b]\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*empty item in flow"):
        parse_adr(empty_item_flow)

    # Flow list trailing comma
    trailing_comma_flow = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: [a, ]\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*trailing comma or empty item in flow list"):
        parse_adr(trailing_comma_flow)

    # Flow list anchor item
    anchor_item_flow = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: [&anc a]\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*anchors are not allowed"):
        parse_adr(anchor_item_flow)

    # Flow list nested collection
    nested_list_flow = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: [[nested]]\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*nested collections not allowed in flow list"):
        parse_adr(nested_list_flow)

    # Flow mapping missing colon
    bad_mapping_entry = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  runtime_constraints: {bad_entry}\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*invalid mapping entry"):
        parse_adr(bad_mapping_entry)

    # Flow mapping duplicate key
    dup_mapping_key = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  runtime_constraints: {k: v1, k: v2}\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*duplicate mapping key"):
        parse_adr(dup_mapping_key)

    # Flow mapping nested collection
    nested_mapping_flow = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  runtime_constraints: {k: {nested: 1}}\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*nested collections not allowed in flow mapping"):
        parse_adr(nested_mapping_flow)

    # Flow mapping unterminated quote
    unterminated_mapping_flow = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  runtime_constraints: {\"unterminated: 1}\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*unterminated quote in flow mapping"):
        parse_adr(unterminated_mapping_flow)

    # Flow mapping not enclosed in braces
    not_enclosed_mapping = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  runtime_constraints: not_mapping\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*flow mapping must be enclosed"):
        parse_adr(not_enclosed_mapping)

    # Flow mapping anchor
    anchor_mapping = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  runtime_constraints: &anc {k: v}\n---\n"
    )
    with pytest.raises(ValidationFailure, match=r"line 7.*anchors are not allowed"):
        parse_adr(anchor_mapping)

    # Missing id
    with pytest.raises(ValidationFailure, match="missing required field 'id'"):
        parse_adr("---\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\nenforce: {}\n---\n")

    # Missing date
    with pytest.raises(ValidationFailure, match="missing required field 'date'"):
        parse_adr("---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\nenforce: {}\n---\n")

    # Invalid supersedes pattern
    bad_supersedes = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "supersedes: bad_key\nenforce: {}\n---\n"
    )
    with pytest.raises(ValidationFailure, match="invalid supersedes key"):
        parse_adr(bad_supersedes)

    # Empty key at top-level
    empty_key_top = (
        "---\n: value\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\n"
        "date: 2026-10-28\nenforce: {}\n---\n"
    )
    with pytest.raises(ValidationFailure, match="empty key"):
        parse_adr(empty_key_top)

    # Empty enforce key
    empty_key_enforce = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  : [val]\n---\n"
    )
    with pytest.raises(ValidationFailure, match="empty enforce key"):
        parse_adr(empty_key_enforce)

    # Duplicate enforce key
    dup_enforce_key = (
        "---\nid: ADR-001\ntitle: \"T\"\nstatus: PROPOSED\ndate: 2026-10-28\n"
        "enforce:\n  forbidden_dependencies: []\n  forbidden_dependencies: []\n---\n"
    )
    with pytest.raises(ValidationFailure, match="duplicate enforce key"):
        parse_adr(dup_enforce_key)

    # Empty line in front matter
    empty_line_fm = (
        "---\nid: ADR-001\n\ntitle: \"T\"\nstatus: PROPOSED\n"
        "date: 2026-10-28\nenforce: {}\n---\n"
    )
    with pytest.raises(ValidationFailure, match="unexpected empty line"):
        parse_adr(empty_line_fm)

    # Title length > 300
    long_t = "x" * 301
    overlong_title = (
        f"---\nid: ADR-001\ntitle: \"{long_t}\"\nstatus: PROPOSED\n"
        "date: 2026-10-28\nenforce: {}\n---\n"
    )
    with pytest.raises(ValidationFailure, match="title length must be between 1 and 300"):
        parse_adr(overlong_title)

    # Fallback heading title length > 300
    overlong_heading = (
        "---\nid: ADR-001\nstatus: PROPOSED\ndate: 2026-10-28\nenforce: {}\n---\n\n"
        f"# {long_t}\n"
    )
    with pytest.raises(ValidationFailure, match="title length must be between 1 and 300"):
        parse_adr(overlong_heading)


def test_adr_service_error_handling(
    adr_env: tuple[AdrService, BrainStore, UserActor, sessionmaker[Session]],
) -> None:
    """Exercise AdrService error branches: missing project, missing ADR, invalid transitions."""
    service, brain, actor, _ = adr_env
    bad_pid = "0" * 32

    # Missing project
    with pytest.raises(NotFoundError):
        service.next_key(bad_pid)

    dummy_doc = AdrDoc(key="ADR-001", title="Title", date=date(2026, 10, 29))
    with pytest.raises(NotFoundError):
        service.create(bad_pid, dummy_doc)

    with pytest.raises(NotFoundError):
        service.get(bad_pid, "ADR-001")

    with pytest.raises(NotFoundError):
        service.list(bad_pid)

    with pytest.raises(NotFoundError):
        service.accept(bad_pid, "ADR-001", actor=actor)

    with pytest.raises(NotFoundError):
        service.reject(bad_pid, "ADR-001", actor=actor)

    with pytest.raises(NotFoundError):
        service.update_draft(bad_pid, "ADR-001", actor=actor)

    with pytest.raises(NotFoundError):
        service.supersede(bad_pid, "ADR-001", "ADR-002", actor=actor)

    with pytest.raises(NotFoundError):
        service.enforce_rules_for(bad_pid)

    # Missing ADR in existing project
    with pytest.raises(NotFoundError):
        service.get(PID, "ADR-999")

    with pytest.raises(NotFoundError):
        service.accept(PID, "ADR-999", actor=actor)

    with pytest.raises(NotFoundError):
        service.reject(PID, "ADR-999", actor=actor)

    with pytest.raises(NotFoundError):
        service.update_draft(PID, "ADR-999", actor=actor)

    # update_draft validation errors
    service.create(PID, dummy_doc)
    with pytest.raises(ValidationFailure, match="title length"):
        service.update_draft(PID, "ADR-001", actor=actor, title="x" * 301)

    with pytest.raises(ValidationFailure, match="body markdown exceeds"):
        service.update_draft(PID, "ADR-001", actor=actor, body_markdown="x" * 60001)

    # supersede error branches
    with pytest.raises(NotFoundError):
        service.supersede(PID, "ADR-999", "ADR-001", actor=actor)

    service.accept(PID, "ADR-001", actor=actor)
    with pytest.raises(NotFoundError):
        service.supersede(PID, "ADR-001", "ADR-999", actor=actor)

    # supersede target with invalid status
    rejected_doc = AdrDoc(key="ADR-002", title="Rejected", date=date(2026, 10, 29))
    service.create(PID, rejected_doc)
    service.reject(PID, "ADR-002", actor=actor)
    with pytest.raises(ValidationFailure, match="cannot supersede with ADR 'ADR-002': status is REJECTED"):
        service.supersede(PID, "ADR-001", "ADR-002", actor=actor)

    # Corrupted brain mirror file falls back to row.created_at.date() in get()
    brain.write_text("knowledge/adr/ADR-001-title.md", "corrupted front matter")
    fetched = service.get(PID, "ADR-001")
    assert fetched.date == datetime.now(UTC).date()

