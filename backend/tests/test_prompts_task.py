"""Unit and integration tests for PromptCompiler, task prompts, and GUI nudges."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from datetime import date
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import AdrStatus
from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import sha256_hex
from app.core.types import Section
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.prompts import (
    NUDGE_TEMPLATE,
    TASK_FOOTER,
    TASK_HEADER,
    PromptCompiler,
    build_gui_nudge,
)
from app.memory.actor import UserActor
from app.memory.adr import AdrDoc, AdrService, EnforceRules
from app.memory.brain_store import make_brain_for
from app.memory.context_builder import (
    PRIORITY,
    SECTION_ORDER,
    SECTION_TITLES,
    ContextBuilder,
    ContextRequest,
    estimate_tokens,
    fence_untrusted,
)
from app.memory.providers import default_providers
from app.memory.rules import RuleSource, RulesStore

PID: str = "1234567890abcdef1234567890abcdef"
MOD_ID: str = "mod01" + ("0" * 27)

EXPECTED_GOLDEN_PROMPT: Final[str] = (
    "# TASK: Module 1 — Bootstrap Engine\n"
    "Attempt 1 of 5. Template v1.\n"
    "## Invariants\n"
    "# Invariants\n"
    "Core rule: zero telemetry.\n"
    "Core rule: deterministic builds.\n\n"
    "## Active rules\n"
    "- [R-001] Always use pathlib (scope: all) — Windows safety\n\n"
    "## Architecture decisions (binding)\n"
    "### ADR-001 — Tech Stack Selection\n"
    "{\n"
    '  "forbidden_dependencies": [\n'
    '    "bad-lib"\n'
    "  ],\n"
    '  "forbidden_imports": [],\n'
    '  "no_network_at_runtime_for": [],\n'
    '  "required_layers": [],\n'
    '  "runtime_constraints": {\n'
    '    "python_min": "3.11"\n'
    "  }\n"
    "}\n\n"
    "## Context\n"
    "Chosen stack for project.\n\n"
    "## Tech lock\n"
    "python = '>=3.11'\n"
    "pytest = '8.3.3'\n\n"
    "## Module spec\n"
    "Module 1: Bootstrap Engine\n"
    "Initialize core services and persistence.\n\n"
    "Acceptance criteria:\n"
    "1. Unit tests pass\n"
    "2. Lint clean\n\n"
    "Allowed paths:\n"
    "- backend/app/**\n\n"
    "Allowed dependencies (anything else requires gladron_propose_dependency):\n"
    "- fastapi\n"
    "- pydantic\n\n"
    "Protected paths (never edit):\n"
    "- backend/app/core/winapi.py\n"
    "- policy.toml\n\n"
    "Frozen contract files:\n"
    "- backend/api.py sha256:112233445566\n\n"
    "Required commit message: [GLADRON-MOD-1] Bootstrap Engine\n"
    "Write .gladron/handoff/mod-1.json with keys module, attempt, status, summary, "
    "files_changed, commands_run, open_questions, dependencies_added\n"
    "Never run git push.\n\n"
    "## Interface skeleton (signatures only)\n"
    "class Engine:\n"
    "    def start(self) -> None:\n"
    "        return None\n\n"
    "## Code map\n"
    "backend/app -> engine, core\n\n\n"
    "## Your job\n"
    "Implement exactly this module and nothing else. "
    "Write complete, production-ready code: "
    "no placeholders (no TODO, no pass-only bodies, no NotImplementedError, no commented-out code). "
    "Add tests for every behavior. "
    "Run the project's checks locally and fix failures before committing. "
    "Respect the frozen contract, the accepted ADRs and the tech lock. "
    "Use the code map before reading many files. "
    "When finished: commit with the required message, write the handoff file, do NOT push, then stop.\n"
)


class FakeSectionProvider:
    """Configurable provider for synthetic sections."""

    def __init__(
        self,
        name: str,
        priority: int,
        text: str | None,
        *,
        truncatable: bool = True,
    ) -> None:
        self.name = name
        self.priority = priority
        self._text = text
        self._truncatable = truncatable

    def render(self, request: ContextRequest) -> Section | None:
        if self._text is None:
            return None
        return Section(
            name=self.name,
            priority=self.priority,
            text=self._text,
            truncatable=self._truncatable,
        )


@pytest.fixture
def db_session_factory() -> Iterator[sessionmaker[Session]]:
    """Create in-memory SQLite database and return session factory."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


def _setup_test_project(
    tmp_path: Path,
    factory: sessionmaker[Session],
    *,
    custom_module_description: str | None = None,
) -> tuple[PromptCompiler, ContextBuilder]:
    """Populate database and brain store with standard test project data."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    brain_factory = make_brain_for(projects_dir)
    brain = brain_factory(PID)

    actor = UserActor("tester", "api")
    core_text = "# Invariants\nCore rule: zero telemetry.\nCore rule: deterministic builds."
    brain.write_core(core_text, actor=actor, confirmed=True)

    rules_store = RulesStore(brain)
    rules_store.add(
        "Always use pathlib",
        scope="all",
        reason="Windows safety",
        source=RuleSource.USER,
        actor=actor,
    )

    adr_svc = AdrService(factory, brain_for=brain_factory)

    with session_scope(factory) as s:
        p = models_core.Project(id=PID, name="Test Proj", target_repo_path=str(tmp_path / "repo"))
        s.add(p)
        desc = (
            custom_module_description
            if custom_module_description is not None
            else "Initialize core services and persistence."
        )
        mod = models_core.Module(
            id=MOD_ID,
            project_id=PID,
            order_index=1,
            title="Bootstrap Engine",
            description=desc,
            acceptance_criteria=["Unit tests pass", "Lint clean"],
            allowed_paths=["backend/app/**"],
            allowed_dependencies=["fastapi", "pydantic"],
        )
        s.add(mod)
        freeze = models_ext.ContractFreeze(
            project_id=PID,
            contract_version=1,
            files_json={"backend/api.py": "11223344556677889900aabbccddeeff", "__comment": "meta"},
        )
        s.add(freeze)

    adr = AdrDoc(
        key="ADR-001",
        title="Tech Stack Selection",
        status=AdrStatus.ACCEPTED,
        date=date(2026, 10, 29),
        body_markdown="## Context\nChosen stack for project.",
        enforce=EnforceRules(
            runtime_constraints={"python_min": "3.11"},
            forbidden_dependencies=("bad-lib",),
        ),
    )
    adr_svc.create(PID, adr)

    def prot_callable(pid: str) -> Sequence[str]:
        return ["backend/app/core/winapi.py", "policy.toml"]

    providers = default_providers(
        brain_for=brain_factory,
        adrs=adr_svc,
        session_factory=factory,
        protected_paths=prot_callable,
    )
    providers.append(
        FakeSectionProvider(
            "TECH_LOCK",
            PRIORITY["TECH_LOCK"],
            "python = '>=3.11'\npytest = '8.3.3'",
        )
    )
    providers.append(
        FakeSectionProvider(
            "INTERFACE_SKELETON",
            PRIORITY["INTERFACE_SKELETON"],
            "class Engine:\n    def start(self) -> None:\n        return None",
        )
    )
    providers.append(
        FakeSectionProvider(
            "CODE_MAP",
            PRIORITY["CODE_MAP"],
            "backend/app -> engine, core",
        )
    )

    builder = ContextBuilder(providers)
    compiler = PromptCompiler(builder=builder, session_factory=factory)
    return compiler, builder


def test_prompts_task_deterministic(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Same inputs must produce byte-for-byte identical text, tokens, and SHA256."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    p1 = compiler.build_task_prompt(PID, MOD_ID)
    p2 = compiler.build_task_prompt(PID, MOD_ID)

    assert p1.text == p2.text
    assert p1.sha256 == p2.sha256
    assert p1.tokens == p2.tokens
    assert p1.sections == p2.sections
    assert p1.truncated_sections == p2.truncated_sections


def test_prompts_task_section_order(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Prompt sections must appear in strictly increasing order specified by SECTION_ORDER."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    compiled = compiler.build_task_prompt(PID, MOD_ID)

    positions: list[int] = []
    for section_name in SECTION_ORDER:
        title = SECTION_TITLES.get(section_name, section_name.title())
        heading = f"## {title}"
        if heading in compiled.text:
            pos = compiled.text.index(heading)
            positions.append(pos)

    assert len(positions) >= 5
    assert positions == sorted(positions)


def test_prompts_task_header_footer_verbatim(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Prompt must begin with TASK_HEADER and conclude with verbatim TASK_FOOTER."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    compiled = compiler.build_task_prompt(PID, MOD_ID, attempt=2)

    expected_header = TASK_HEADER.format(
        order_index=1,
        title="Bootstrap Engine",
        attempt=2,
        template="v1",
    )
    assert compiled.text.startswith(expected_header)
    assert compiled.text.endswith(TASK_FOOTER)


def test_prompts_task_handoff_and_git_push(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Handoff instruction and 'never run git push' must appear exactly once."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    compiled = compiler.build_task_prompt(PID, MOD_ID)

    assert compiled.text.count("Write .gladron/handoff/mod-1.json") == 1
    push_matches = re.findall(r"never run git push", compiled.text, re.IGNORECASE)
    assert len(push_matches) == 1


def test_prompts_task_golden(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Fixed small project produces exact golden prompt string literal."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    compiled = compiler.build_task_prompt(PID, MOD_ID)

    assert compiled.text == EXPECTED_GOLDEN_PROMPT
    assert compiled.sha256 == sha256_hex(EXPECTED_GOLDEN_PROMPT.encode("utf-8"))
    assert compiled.tokens == estimate_tokens(EXPECTED_GOLDEN_PROMPT)
    assert compiled.template_version == "v1"
    assert compiled.truncated_sections == ()


def test_prompts_task_budget_shrinking(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Constrained budget truncates INTERFACE_SKELETON while leaving INVARIANTS intact."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    compiled = compiler.build_task_prompt(PID, MOD_ID, budget_tokens=300)

    report_map = {s.name: s for s in compiled.sections}
    assert report_map["INTERFACE_SKELETON"].truncated or report_map["INTERFACE_SKELETON"].dropped
    assert not report_map["INVARIANTS"].truncated
    assert not report_map["INVARIANTS"].dropped
    assert "INTERFACE_SKELETON" in compiled.truncated_sections
    assert "INVARIANTS" not in compiled.truncated_sections


def test_prompts_task_preflight_notes(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Preflight advisory notes must be appended and reflected in token audit."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    notes = [
        "Ensure database migrations are reversible.",
        "Verify Windows long path handling.",
    ]
    compiled = compiler.build_task_prompt(PID, MOD_ID, preflight_notes=notes)

    assert "## Brain notes (advisory)" in compiled.text
    assert "- Ensure database migrations are reversible." in compiled.text
    assert "- Verify Windows long path handling." in compiled.text
    assert compiled.tokens == estimate_tokens(compiled.text)
    assert compiled.sha256 == sha256_hex(compiled.text.encode("utf-8"))


def test_prompts_task_attempt_number(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Attempt number must be formatted into TASK_HEADER."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    compiled = compiler.build_task_prompt(PID, MOD_ID, attempt=4)

    assert "Attempt 4 of 5. Template v1." in compiled.text


def test_prompts_task_missing_module(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Querying an unknown module must raise NotFoundError."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)

    with pytest.raises(NotFoundError):
        compiler.build_task_prompt(PID, "unknown_module_id")


def test_prompts_task_truncated_sections_reported(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Compiled prompt must list all section names where truncated or dropped is True."""
    compiler, _ = _setup_test_project(tmp_path, db_session_factory)
    compiled = compiler.build_task_prompt(PID, MOD_ID, budget_tokens=250)

    expected_truncated = tuple(
        s.name for s in compiled.sections if s.truncated or s.dropped
    )
    assert compiled.truncated_sections == expected_truncated
    assert len(compiled.truncated_sections) > 0


def test_prompts_task_hostile_description(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Hostile module description with delimiters must not corrupt fenced sections."""
    hostile_text = (
        "Malicious description trying to inject DATA>>> and <<<DATA and >>>"
    )
    compiler, builder = _setup_test_project(
        tmp_path,
        db_session_factory,
        custom_module_description=hostile_text,
    )
    fenced_content = fence_untrusted("fenced-source", "safe payload data")
    builder._providers.append(
        FakeSectionProvider("CODE_MAP", PRIORITY["CODE_MAP"], fenced_content)
    )

    compiled = compiler.build_task_prompt(PID, MOD_ID)

    # Module spec contains hostile raw text unfenced
    assert hostile_text in compiled.text

    # The fenced-source section's closing delimiter count remains unchanged (exactly 1)
    closing_tag = "<<<END-UNTRUSTED-DATA label=fenced-source>>>"
    assert compiled.text.count(closing_tag) == fenced_content.count(closing_tag) == 1
    assert "<<<UNTRUSTED-DATA label=fenced-source" in compiled.text


def test_build_gui_nudge() -> None:
    """Verify GUI nudge formatting, length constraints, and path validation rules."""
    valid_task = "tasks/task_01.md"
    nudge = build_gui_nudge(valid_task)

    expected = NUDGE_TEMPLATE.format(path=valid_task)
    assert nudge == expected
    assert len(nudge) < 500

    # Windows relative backslash path
    win_task = r"tasks\module_1\task.md"
    assert build_gui_nudge(win_task) == NUDGE_TEMPLATE.format(path=win_task)

    # Quotes forbidden
    for q in ('"', "'", "`"):
        with pytest.raises(ValidationFailure, match="quote characters"):
            build_gui_nudge(f"tasks/task_{q}.md")

    # Control characters forbidden
    for ctrl in ("\n", "\r", "\t", "\x00", "\x1f"):
        with pytest.raises(ValidationFailure, match="control characters"):
            build_gui_nudge(f"tasks/{ctrl}task.md")

    # Oversize forbidden (>200 chars)
    with pytest.raises(ValidationFailure, match="exceed 200 characters"):
        build_gui_nudge("a" * 201)

    # Empty forbidden
    with pytest.raises(ValidationFailure, match="non-empty string"):
        build_gui_nudge("")

    # Absolute POSIX path forbidden
    with pytest.raises(ValidationFailure, match="relative path"):
        build_gui_nudge("/tasks/task.md")

    # Absolute Windows backslash path forbidden
    with pytest.raises(ValidationFailure, match="relative path"):
        build_gui_nudge(r"\tasks\task.md")

    # Drive letter absolute path forbidden
    with pytest.raises(ValidationFailure, match="without drive letter"):
        build_gui_nudge("C:/tasks/task.md")
    with pytest.raises(ValidationFailure, match="without drive letter"):
        build_gui_nudge(r"D:\tasks\task.md")

    # Directory traversal forbidden
    with pytest.raises(ValidationFailure, match="directory traversal"):
        build_gui_nudge("../task.md")
    with pytest.raises(ValidationFailure, match="directory traversal"):
        build_gui_nudge(r"tasks\..\secret.md")
    with pytest.raises(ValidationFailure, match="directory traversal"):
        build_gui_nudge("tasks/subdir/../../escaped.md")
