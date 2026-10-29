"""Tests for MirrorWriter, block rendering, and repository agents.md synchronization."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import AdrStatus
from app.core.errors import (
    ConfigError,
    NotFoundError,
    PathEscapeError,
    ValidationFailure,
)
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.memory.actor import UserActor
from app.memory.adr import AdrDoc, AdrService
from app.memory.brain_store import make_brain_for
from app.memory.context_builder import TRUNCATION_MARKER
from app.memory.mirror import (
    BLOCK_NOTE,
    MARKER_BEGIN,
    MARKER_END,
    MirrorInputs,
    MirrorWriter,
    merge_block,
    render_block,
)
from app.memory.rules import Rule, RuleSource, RulesStore

logger = logging.getLogger(__name__)

PID: str = "1234567890abcdef1234567890abcdef"

REAL_AGENTS_MD: str = (
    "# AGENTS.md — router for `gladron_core` (v4)\n\n"
    "This file is a router plus the non-negotiable working rules. "
    "Read it fully at the start of every task.\n\n"
    "## A. Read order (only what the current micro-prompt lists under \"Read first\", plus these)\n"
    "1. `GLADRON_MASTER_SPEC.md` — the single source of truth. If a prompt conflicts with it, "
    "the spec wins: log the conflict in `docs/DECISIONS.md` and continue with the spec.\n"
    "2. `docs/INTERFACES.md` — exact names, signatures and shared types. "
    "Never rename or redesign anything defined there.\n"
    "3. `spikes/REPORT.md` and `tech-lock.json` (once they exist). `tech-lock.json` is the ONLY authority on "
    "versions of libraries, tools, runtimes and models. Never choose a version from memory. "
    "A library that is not in the lock is not added silently.\n"
    "4. `.gladron_brain/Rules.md`, `docs/PROGRESS.md`, `docs/DECISIONS.md`, `docs/adr/` (those that exist). "
    "Do not contradict an accepted ADR.\n"
    "5. A code map (`graphify-out/`, once the Brain publishes one) may be consulted "
    "before reading many files. "
    "It is read-only and uncommitted. Never run `graphify install`, `graphify hook install` or any command "
    "that writes agent configuration or git hooks.\n\n"
    "## B. FLASH PROTOCOL (full text: section 26 of the master spec) \u2014 rules F1\u2013F14\n"
    "- **F1** One micro-prompt, one task. Never start the next one.\n"
    "- **F2 ANTI-STUB = INSTANT FAILURE:** `TODO`, `FIXME`, `XXX`, `HACK`, `pass`/`...` as a function body, "
    "`raise NotImplementedError`, docstring-only functions, silent `except: pass`, commented-out code, "
    "placeholder text, \"implement later\". Exemptions only for "
    "`Protocol`/`ABC`/`@abstractmethod`/`@overload` "
    "and the pragma `# stubcheck: allow(<reason \u2265 10 chars>)` where the prompt expressly permits. "
    "Run `python scripts/check_stubs.py` before claiming completion; it must print `STUBCHECK OK`.\n"
    "- **F3** Touch only the listed Target Files (max 3 plus empty `__init__.py`). "
    "Need another file? STOP and report.\n"
    "- **F4 Windows:** `pathlib`, explicit `encoding=\"utf-8\"`, `\\n` newlines in generated text, "
    "no `shell=True`, no `os.system`, no POSIX-only APIs, `datetime.now(UTC)` (never `utcnow`), "
    "case-insensitive paths, reserved device names, long paths.\n"
    "- **F5 Typing:** `mypy --strict` clean, full annotations, `from __future__ import annotations`, "
    "no unjustified `Any`, no bare `# type: ignore`. All Windows API calls live only in "
    "`backend/app/core/winapi.py`.\n"
    "- **F6** No bare/silent `except`; every external call has a timeout; raise typed `GladronError` "
    "subclasses; never put secrets in messages.\n"
    "- **F7** Every implementation file ships with real, deterministic tests (no `assert True`, "
    "no skip/xfail, no real network).\n"
    "- **F8** Run the exact VERIFY command(s); paste real output; at most 3 fix cycles, "
    "then STOP and report. **Never weaken tests, ruff, mypy or config to pass.**\n"
    "- **F9** Use exact names and signatures from the prompt and `docs/INTERFACES.md`. "
    "Ambiguity \u2192 STOP and ask. Never \"improve\" the design.\n"
    "- **F10** Versions only from `tech-lock.json` (spike tooling in Module 0 is exempt "
    "until the lock exists).\n"
    "- **F11** No secrets in output; no real network in tests; **never push**; "
    "no installs outside the project venv or an isolated tool environment.\n"
    "- **F12** After green verification: `git add` only the target files; commit `[BOOT M<id>] <title>`; "
    "no push.\n"
    "- **F13** End with the CHECKPOINT REPORT (format in spec 26.2) and STOP.\n"
    "- **F14** Read only the listed files; do not scan the repository; "
    "do not paste whole files into the chat.\n\n"
    "## C. Conduct\n"
    "- Never invent facts about tools, APIs, flags, paths, schemas or versions. If it cannot be verified "
    "in this session, write `UNVERIFIED`, state the safest assumption in `docs/DECISIONS.md`, "
    "and make it a configuration value.\n"
    "- Do not claim success without evidence: real commands, real output.\n"
    "- Never push to any remote. The Brain pushes after verification.\n\n"
    "<!-- GLADRON:BEGIN generated-rules -->\n"
    "<!-- Gladron Core regenerates this block (rules, code-map instructions, tech-lock summary). "
    "Do not edit between the markers. -->\n"
    "<!-- GLADRON:END generated-rules -->\n"
)


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """In-memory SQLite database session factory."""
    db_file = tmp_path / "test_mirror.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        p = models_core.Project(
            id=PID,
            name="Mirror Project",
            target_repo_path=str(tmp_path / "repo"),
        )
        s.add(p)
    yield factory
    engine.dispose()


def test_render_block_golden_and_empty() -> None:
    """Verify golden rendering for populated inputs and for the empty case."""
    r1 = Rule(
        rule_id="R-001",
        text="Always use pathlib",
        reason="Windows safety",
        scope="all",
        source=RuleSource.USER,
        added=date(2026, 10, 28),
    )
    r2 = Rule(
        rule_id="R-002",
        text="Validate input bounds",
        reason="",
        scope="all",
        source=RuleSource.APPROVED_PROPOSAL,
        added=date(2026, 10, 29),
    )
    inputs = MirrorInputs(
        rules=[r1, r2],
        codemap_text="Code map text goes here.",
        techlock_text="Tech lock summary goes here.",
        adr_lines=["ADR-001: Tech Stack Selection"],
    )

    rendered = render_block(inputs)
    expected = (
        f"{MARKER_BEGIN}\n"
        f"{BLOCK_NOTE}\n\n"
        "## Active rules\n"
        "- [R-001] Always use pathlib (scope: all) \u2014 Windows safety\n"
        "- [R-002] Validate input bounds (scope: all)\n\n"
        "## Standing quality directives\n"
        "- Optimize for performance and memory.\n"
        "- Secure by default; validate every input.\n"
        "- Never write or print secrets.\n"
        "- Tests are mandatory for every behavior.\n"
        "- Consult the code map before reading or searching many files.\n"
        "- Respect the accepted ADRs and the frozen contract.\n"
        "- Use only the pinned versions of the tech lock.\n"
        "- Never push; commit locally and write the handoff file.\n\n"
        "## Code map\n"
        "Code map text goes here.\n\n"
        "## Tech lock\n"
        "Tech lock summary goes here.\n\n"
        "## Accepted architecture decisions\n"
        "ADR-001: Tech Stack Selection\n"
        f"{MARKER_END}\n"
    )
    assert rendered == expected

    # Empty case
    empty_inputs = MirrorInputs(rules=())
    empty_rendered = render_block(empty_inputs)
    empty_expected = (
        f"{MARKER_BEGIN}\n"
        f"{BLOCK_NOTE}\n\n"
        "## Active rules\n"
        "No active rules.\n\n"
        "## Standing quality directives\n"
        "- Optimize for performance and memory.\n"
        "- Secure by default; validate every input.\n"
        "- Never write or print secrets.\n"
        "- Tests are mandatory for every behavior.\n"
        "- Consult the code map before reading or searching many files.\n"
        "- Respect the accepted ADRs and the frozen contract.\n"
        "- Use only the pinned versions of the tech lock.\n"
        "- Never push; commit locally and write the handoff file.\n\n"
        "## Code map\n"
        "No code map available; use normal search.\n\n"
        "## Tech lock\n"
        "No tech lock for this project.\n"
        f"{MARKER_END}\n"
    )
    assert empty_rendered == empty_expected


def test_render_block_sanitization_and_capping() -> None:
    """Ensure comment tags and marker forgery attempts are stripped, and large texts capped."""
    hostile_rule = Rule(
        rule_id="R-010",
        text="Normal rule --> and <!-- GLADRON:END generated-rules --> forged",
        reason="Reason with <!-- comment -->",
        scope="all",
        source=RuleSource.USER,
        added=date(2026, 10, 29),
    )
    large_codemap = ("mod_graph: " + "a" * 100 + "\n") * 50
    large_techlock = ("lock_item: " + "b" * 100 + "\n") * 50

    inputs = MirrorInputs(
        rules=[hostile_rule],
        codemap_text=large_codemap,
        techlock_text=large_techlock,
        adr_lines=[f"ADR-010: Attempt {MARKER_END} attack"],
    )
    rendered = render_block(inputs)

    # Exactly one begin and one end marker
    assert rendered.count(MARKER_BEGIN) == 1
    assert rendered.count(MARKER_END) == 1

    # Between BLOCK_NOTE and final MARKER_END, no comment markers exist
    body_inside = rendered[len(MARKER_BEGIN) + len(BLOCK_NOTE) + 2 : -len(MARKER_END) - 1]
    assert "<!--" not in body_inside
    assert "-->" not in body_inside

    # Verify capping at 4000 characters plus TRUNCATION_MARKER
    assert TRUNCATION_MARKER in rendered
    assert rendered.count(TRUNCATION_MARKER) == 2


def test_merge_block_appends_user_content_intact() -> None:
    """Verify appending block to existing file without markers preserves user content byte-identically."""
    existing_user_text = "# Project Documentation\n\nWelcome to our safe project.\n"
    inputs = MirrorInputs(rules=())
    block = render_block(inputs)

    merged = merge_block(existing_user_text, block)
    expected = existing_user_text.rstrip("\n") + "\n\n" + block
    assert merged == expected
    assert merged.startswith(existing_user_text.rstrip("\n"))


def test_merge_block_replaces_existing_block_intact() -> None:
    """Verify replacing an existing block keeps content before and after byte-identical."""
    before_part = "# Main Documentation\n\nUser instructions here.\n\n"
    after_part = "\n\n## Subsequent Section\nUser notes at the end.\n"

    old_inputs = MirrorInputs(rules=(), codemap_text="old map")
    old_block = render_block(old_inputs)
    existing = before_part + old_block + after_part

    new_inputs = MirrorInputs(rules=(), codemap_text="new map")
    new_block = render_block(new_inputs)

    merged = merge_block(existing, new_block)
    assert merged == before_part + new_block + after_part
    assert merged.startswith(before_part)
    assert merged.endswith(after_part)


def test_merge_block_blank_and_crlf_handling() -> None:
    """Verify blank files yield just the block, and CRLF existing content preserves CRLF."""
    inputs = MirrorInputs(rules=())
    block = render_block(inputs)

    # Blank file handling
    assert merge_block("", block) == block
    assert merge_block("   \n\t  \n  ", block) == block

    # CRLF preservation
    existing_crlf = "# Header\r\n\r\nParagraph 1\r\n"
    merged_crlf = merge_block(existing_crlf, block)
    assert "\r\n" in merged_crlf
    assert "\r\n\r\n" in merged_crlf
    # Check that no standalone LF remains (all newlines are CRLF)
    assert merged_crlf.replace("\r\n", "").count("\n") == 0


def test_merge_block_malformed_markers_fail() -> None:
    """Verify malformed marker pairs raise ValidationFailure."""
    block = render_block(MirrorInputs(rules=()))

    # BEGIN without END
    with pytest.raises(ValidationFailure, match="malformed marker block"):
        merge_block("some text\n" + MARKER_BEGIN + "\nmore text", block)

    # END without BEGIN
    with pytest.raises(ValidationFailure, match="malformed marker block"):
        merge_block("some text\n" + MARKER_END + "\nmore text", block)

    # END before BEGIN
    with pytest.raises(ValidationFailure, match="MARKER_END appears before MARKER_BEGIN"):
        merge_block("text\n" + MARKER_END + "\n" + MARKER_BEGIN + "\nmore", block)

    # Multiple pairs
    two_pairs = f"text\n{MARKER_BEGIN}\n{MARKER_END}\n{MARKER_BEGIN}\n{MARKER_END}\n"
    with pytest.raises(ValidationFailure, match="malformed marker block"):
        merge_block(two_pairs, block)


def test_mirror_writer_idempotent_and_user_edits(tmp_path: Path) -> None:
    """Verify write is idempotent and user edits outside the block survive subsequent writes."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    brain_factory = make_brain_for(tmp_path / "brains")

    writer = MirrorWriter(
        repo_for=lambda _: repo,
        brain_for=brain_factory,
        targets=["AGENTS.md"],
    )
    inputs = MirrorInputs(rules=(), codemap_text="Initial map")

    # First write creates AGENTS.md
    res1 = writer.write(PID, inputs)
    assert res1 == ["AGENTS.md"]
    agents_path = repo / "AGENTS.md"
    assert agents_path.exists()
    content_after_first = agents_path.read_text(encoding="utf-8")

    # Second identical write should be a no-op (idempotent)
    res2 = writer.write(PID, inputs)
    assert res2 == []
    assert agents_path.read_text(encoding="utf-8") == content_after_first

    # User edits file outside generated block
    custom_header = "# Developer Handbook\n\nCustom team rules.\n\n"
    agents_path.write_text(custom_header + content_after_first, encoding="utf-8")

    # Third write with new inputs updates the block while preserving the user's header
    new_inputs = MirrorInputs(rules=(), codemap_text="Updated map v2")
    res3 = writer.write(PID, new_inputs)
    assert res3 == ["AGENTS.md"]
    updated_content = agents_path.read_text(encoding="utf-8")
    assert updated_content.startswith(custom_header)
    assert "Updated map v2" in updated_content


def test_mirror_writer_agents_rules_target_creation(tmp_path: Path) -> None:
    """Verify writing .agents/rules/gladron-rules.md creates parents and contains only the block."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    brain_factory = make_brain_for(tmp_path / "brains")

    target_name = ".agents/rules/gladron-rules.md"
    writer = MirrorWriter(
        repo_for=lambda _: repo,
        brain_for=brain_factory,
        targets=[target_name],
    )
    inputs = MirrorInputs(rules=(), codemap_text="Standalone block")
    res = writer.write(PID, inputs)
    assert res == [target_name]

    created_path = repo / target_name
    assert created_path.exists()
    assert created_path.read_text(encoding="utf-8") == render_block(inputs)


def test_mirror_writer_invalid_target_and_missing_repo(tmp_path: Path) -> None:
    """Verify invalid targets raise ConfigError and non-existent repos raise NotFoundError."""
    brain_factory = make_brain_for(tmp_path / "brains")

    # Invalid target
    with pytest.raises(ConfigError, match="not in ALLOWED_TARGETS"):
        MirrorWriter(
            repo_for=lambda _: tmp_path / "nonexistent",
            brain_for=brain_factory,
            targets=["README.md"],
        )

    # Missing repo
    writer = MirrorWriter(
        repo_for=lambda _: tmp_path / "missing_repo",
        brain_for=brain_factory,
        targets=["AGENTS.md"],
    )
    with pytest.raises(NotFoundError, match="Repository root does not exist"):
        writer.write(PID, MirrorInputs(rules=()))


def test_mirror_writer_path_escape_rejected(tmp_path: Path) -> None:
    """Verify path escape outside repo is rejected via resolve_within."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)

    agents_dir = repo / ".agents"
    junction_created = False
    try:
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(agents_dir), str(outside)],
            check=True,
            capture_output=True,
        )
        junction_created = True
    except (subprocess.CalledProcessError, OSError) as err:
        logger.debug("Junction creation not available on this environment: %s", err)

    brain_factory = make_brain_for(tmp_path / "brains")

    if junction_created:
        writer = MirrorWriter(
            repo_for=lambda _: repo,
            brain_for=brain_factory,
            targets=[".agents/rules/gladron-rules.md"],
        )
        inputs = MirrorInputs(rules=())
        with pytest.raises(PathEscapeError):
            writer.write(PID, inputs)
    else:
        writer = MirrorWriter(
            repo_for=lambda _: repo,
            brain_for=brain_factory,
        )
        object.__setattr__(writer, "_targets", ("../escape.md",))
        inputs = MirrorInputs(rules=())
        with pytest.raises(PathEscapeError):
            writer.write(PID, inputs)


def test_mirror_writer_build_inputs_filtering(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify build_inputs filters for scope='all' rules and ACCEPTED ADRs only."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)
    actor = UserActor(name="Alice", channel="api")
    brain.write_core("# Invariants", actor=actor, confirmed=True)

    rules_store = RulesStore(brain)
    rules_store.add(
        "Rule for all",
        reason="Global reason",
        scope="all",
        source=RuleSource.USER,
        actor=actor,
    )
    rules_store.add(
        "Rule for backend",
        reason="BE reason",
        scope="backend",
        source=RuleSource.USER,
        actor=actor,
    )

    adr_svc = AdrService(db_session_factory, brain_for=brain_factory)
    doc1 = AdrDoc(key="ADR-001", title="Accepted Arch", status=AdrStatus.ACCEPTED, date=date(2026, 10, 28))
    doc2 = AdrDoc(key="ADR-002", title="Proposed Arch", status=AdrStatus.PROPOSED, date=date(2026, 10, 29))
    adr_svc.create(PID, doc1)
    adr_svc.create(PID, doc2)

    writer = MirrorWriter(
        repo_for=lambda _: tmp_path / "repo",
        brain_for=brain_factory,
        adrs=adr_svc,
    )

    inputs = writer.build_inputs(PID, codemap_text="CodeMap 1.0", techlock_text="Lock 1.0")

    # Rules: only scope=='all'
    assert len(inputs.rules) == 1
    assert inputs.rules[0].text == "Rule for all"
    assert inputs.rules[0].scope == "all"

    # ADRs: only ACCEPTED
    assert len(inputs.adr_lines) == 1
    assert inputs.adr_lines[0] == "ADR-001: Accepted Arch"
    assert inputs.codemap_text == "CodeMap 1.0"
    assert inputs.techlock_text == "Lock 1.0"


def test_real_agents_md_round_trips() -> None:
    """Verify real repository AGENTS.md round-trips with generated block replaced and rest unchanged."""
    inputs = MirrorInputs(
        rules=[
            Rule(
                rule_id="R-001",
                text="Always use pathlib",
                reason="Windows safety",
                scope="all",
                source=RuleSource.USER,
                added=date(2026, 10, 28),
            )
        ],
        codemap_text="Current map",
    )
    new_block = render_block(inputs)

    # First merge replaces existing empty generated block
    merged = merge_block(REAL_AGENTS_MD, new_block)

    begin_idx = REAL_AGENTS_MD.find(MARKER_BEGIN)
    assert begin_idx != -1
    # Everything before MARKER_BEGIN is byte-identical
    assert merged[:begin_idx] == REAL_AGENTS_MD[:begin_idx]
    assert new_block in merged

    # Second merge on the result round-trips idempotently
    merged_again = merge_block(merged, new_block)
    assert merged_again == merged
