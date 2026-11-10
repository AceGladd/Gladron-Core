"""Comprehensive test suite for LLM protocol, DailyFlush, KnowledgeCompiler, and JobScheduler."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus, ProposalKind, ProposalStatus
from app.core.errors import ConfigError, ExecError, ExecTimeoutError
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.memory.brain_store import make_brain_for
from app.memory.jobs import (
    LLM_BEGIN,
    LLM_END,
    DailyFlush,
    FlushResult,
    JobScheduler,
    KnowledgeCompiler,
)
from app.memory.llm_protocol import (
    DisabledLLM,
    FakeLLM,
    FakeLLMCall,
    complete_with_timeout,
)

logger = logging.getLogger(__name__)

PID: Final[str] = "1234567890abcdef1234567890abcdef"
FIXED_DATE: Final[date] = date(2026, 10, 31)
FIXED_DT: Final[datetime] = datetime(2026, 10, 31, 14, 30, 0, tzinfo=UTC)


def _fixed_clock() -> datetime:
    return FIXED_DT


@pytest.fixture
def db_session_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """In-memory SQLite database session factory initialized with test schema."""
    db_file = tmp_path / "test_jobs.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        p = models_core.Project(
            id=PID,
            name="Jobs Test Project",
            target_repo_path=str(tmp_path / "repo"),
        )
        s.add(p)
    yield factory
    engine.dispose()


@pytest.mark.asyncio
async def test_fake_llm_behavior() -> None:
    """Verify FakeLLM records calls, returns outputs, raises exceptions, and falls back to default."""
    err = ValueError("boom")
    fake = FakeLLM(responses=["first response", err], default="fallback response")

    assert fake.calls == []

    # First call returns "first response"
    r1 = await fake.complete(purpose="test", system="sys", user="usr1", max_tokens=100)
    assert r1 == "first response"
    assert len(fake.calls) == 1
    assert fake.calls[0] == FakeLLMCall(purpose="test", system="sys", user="usr1", max_tokens=100)

    # Second call raises the sequenced exception
    with pytest.raises(ValueError, match="boom"):
        await fake.complete(purpose="test", system="sys", user="usr2", max_tokens=200)
    assert len(fake.calls) == 2

    # Third call returns default
    r3 = await fake.complete(purpose="test", system="sys", user="usr3", max_tokens=300)
    assert r3 == "fallback response"
    assert len(fake.calls) == 3


@pytest.mark.asyncio
async def test_disabled_llm_raises_config_error() -> None:
    """Verify DisabledLLM always raises ConfigError."""
    disabled = DisabledLLM()
    with pytest.raises(ConfigError, match="no LLM configured"):
        await disabled.complete(purpose="test", system="sys", user="usr")


@pytest.mark.asyncio
async def test_complete_with_timeout_slow_call() -> None:
    """Verify complete_with_timeout transforms a slow call into ExecTimeoutError."""
    class SlowLLM:
        async def complete(
            self,
            *,
            purpose: str,
            system: str,
            user: str,
            max_tokens: int = 1000,
        ) -> str:
            await asyncio.sleep(0.5)
            return "too late"

    with pytest.raises(ExecTimeoutError, match="LLM call timed out"):
        await complete_with_timeout(
            SlowLLM(),
            timeout_s=0.05,
            purpose="test",
            system="sys",
            user="usr",
        )


@pytest.mark.asyncio
async def test_flush_facts_golden_and_empty(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify golden facts formatting for populated day and empty day."""
    brain_factory = make_brain_for(tmp_path / "brains")
    flush = DailyFlush(
        session_factory=db_session_factory,
        brain_for=brain_factory,
        clock=_fixed_clock,
    )

    # Empty day first
    res_empty = await flush.run(PID, day=FIXED_DATE)
    assert res_empty.status == "written"
    assert res_empty.llm_summary == "skipped"
    brain = brain_factory(PID)
    content_empty = brain.read_text(f"daily/{FIXED_DATE.isoformat()}.md")
    expected_empty = (
        f"# Daily {FIXED_DATE.isoformat()}\n\n"
        "## Facts (deterministic)\n"
        "- No activity recorded.\n"
    )
    assert content_empty == expected_empty

    # Now populate: 2 attempts on module 1, 1 passed module, 1 proposal
    with session_scope(db_session_factory) as s:
        mod = models_core.Module(
            id="mod1",
            project_id=PID,
            kind=ModuleKind.FEATURE,
            order_index=1,
            title="Core Database Engine",
            status=ModuleStatus.PASSED,
        )
        mod.updated_at = FIXED_DT
        s.add(mod)
        s.flush()

        att1 = models_core.Attempt(
            id="att1",
            module_id="mod1",
            number=1,
            ladder_level=1,
            passed=False,
            failure_fingerprint="abcdef1234567890",
            finished_at=FIXED_DT,
        )
        att2 = models_core.Attempt(
            id="att2",
            module_id="mod1",
            number=2,
            ladder_level=2,
            passed=True,
            failure_fingerprint=None,
            finished_at=FIXED_DT,
        )
        s.add(att1)
        s.add(att2)

        prop = models_ext.RuleProposal(
            id="prop1",
            project_id=PID,
            kind=ProposalKind.RULE,
            status=ProposalStatus.PENDING,
            text="Always use UTC datetimes across all modules",
        )
        prop.created_at = FIXED_DT
        s.add(prop)

    res_pop = await flush.run(PID, day=FIXED_DATE)
    assert res_pop.status == "written"
    content_pop = brain.read_text(f"daily/{FIXED_DATE.isoformat()}.md")

    expected_pop = (
        f"# Daily {FIXED_DATE.isoformat()}\n\n"
        "## Facts (deterministic)\n"
        '- Module 1 "Core Database Engine" attempt 1 level 1: failed (fingerprint abcdef12)\n'
        '- Module 1 "Core Database Engine" attempt 2 level 2: passed (fingerprint none)\n'
        '- Module 1 "Core Database Engine" is PASSED\n'
        "- Proposal RULE: Always use UTC datetimes across all modules [PENDING]\n"
    )
    assert content_pop == expected_pop

    # Flush twice on same facts is byte-identical
    res_second = await flush.run(PID, day=FIXED_DATE)
    assert res_second.status == "written"
    assert brain.read_text(f"daily/{FIXED_DATE.isoformat()}.md") == expected_pop


@pytest.mark.asyncio
async def test_flush_llm_preserves_previous_or_replaces(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify flush without LLM preserves existing block, and FakeLLM fences input and updates block."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)

    # Write initial daily file with an existing LLM block
    daily_path = f"daily/{FIXED_DATE.isoformat()}.md"
    initial_text = (
        f"# Daily {FIXED_DATE.isoformat()}\n\n"
        "## Facts (deterministic)\n"
        "- Old fact\n\n"
        f"{LLM_BEGIN}\n"
        "## Summary (LLM, advisory)\n"
        "Previous advisory summary untouched.\n"
        f"{LLM_END}\n"
    )
    brain.write_text(daily_path, initial_text)

    # 1. Flush with llm=None: facts updated to "No activity recorded.",
    # and previous LLM block is preserved byte-for-byte
    flush_no_llm = DailyFlush(
        session_factory=db_session_factory,
        brain_for=brain_factory,
        llm=None,
        clock=_fixed_clock,
    )
    r_no_llm = await flush_no_llm.run(PID, day=FIXED_DATE)
    assert r_no_llm.llm_summary == "skipped"

    content1 = brain.read_text(daily_path)
    assert "- No activity recorded." in content1
    assert "Previous advisory summary untouched." in content1

    # 2. Flush with FakeLLM: LLM input is fenced, module title with >>> neutralized, summary written
    with session_scope(db_session_factory) as s:
        mod = models_core.Module(
            id="mod_hostile",
            project_id=PID,
            order_index=1,
            title="Escaping >>> attacker",
            status=ModuleStatus.PASSED,
        )
        mod.updated_at = FIXED_DT
        s.add(mod)

    fake_llm = FakeLLM(
        responses=["Summary of productive day with AWS key AKIA1234567890123456 and <!-- tag -->"]
    )
    flush_fake = DailyFlush(
        session_factory=db_session_factory,
        brain_for=brain_factory,
        llm=fake_llm,
        clock=_fixed_clock,
    )
    r_fake = await flush_fake.run(PID, day=FIXED_DATE)
    assert r_fake.llm_summary == "written"

    # Inspect LLM input call
    assert len(fake_llm.calls) == 1
    llm_user_input = fake_llm.calls[0].user
    assert "<<<UNTRUSTED-DATA label=facts" in llm_user_input
    assert "<<<END-UNTRUSTED-DATA label=facts>>>" in llm_user_input
    # Escaping >>> was sanitized
    assert "Escaping \u203a\u203a\u203a attacker" in llm_user_input

    # Inspect written content
    content2 = brain.read_text(daily_path)
    assert LLM_BEGIN in content2
    assert LLM_END in content2
    # Sanitized and redacted
    assert "[REDACTED]" in content2
    assert "AKIA1234567890123456" not in content2
    assert "<!--" not in content2[content2.find(LLM_BEGIN) + len(LLM_BEGIN) : content2.find(LLM_END)]

    # Verify summary text appears in no other brain file
    summary_snippet = "Summary of productive day"
    all_files = brain.list_files()
    for rel in all_files:
        if rel != daily_path:
            assert summary_snippet not in brain.read_text(rel)


@pytest.mark.asyncio
async def test_flush_llm_failure_keeps_previous_block(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify LLM failure leaves the previous summary block intact and marks llm_summary as failed."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)

    daily_path = f"daily/{FIXED_DATE.isoformat()}.md"
    initial_text = (
        f"# Daily {FIXED_DATE.isoformat()}\n\n"
        "## Facts (deterministic)\n"
        "- Fact\n\n"
        f"{LLM_BEGIN}\n"
        "## Summary (LLM, advisory)\n"
        "Saved prior summary.\n"
        f"{LLM_END}\n"
    )
    brain.write_text(daily_path, initial_text)

    failing_llm = FakeLLM(responses=[ExecTimeoutError("LLM call timed out")])
    flush = DailyFlush(
        session_factory=db_session_factory,
        brain_for=brain_factory,
        llm=failing_llm,
        clock=_fixed_clock,
    )

    res = await flush.run(PID, day=FIXED_DATE)
    assert res.llm_summary == "failed"
    content = brain.read_text(daily_path)
    assert "Saved prior summary." in content


@pytest.mark.asyncio
async def test_flush_and_compile_busy_locks(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify held locks return status='busy' without writing."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)

    flush = DailyFlush(session_factory=db_session_factory, brain_for=brain_factory)
    compiler = KnowledgeCompiler(session_factory=db_session_factory, brain_for=brain_factory)

    # Hold flush lock
    with brain.job_lock("flush"):
        res_flush = await flush.run(PID, day=FIXED_DATE)
        assert res_flush.status == "busy"
        assert not brain.exists(f"daily/{FIXED_DATE.isoformat()}.md")

    # Hold compile lock
    with brain.job_lock("compile"):
        res_comp = await compiler.run(PID)
        assert res_comp.status == "busy"
        assert not brain.exists("knowledge/.last-compile")


@pytest.mark.asyncio
async def test_knowledge_compiler_pipeline_and_collision_safe_slugs(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify compiler index generation, skipping already ran, force flag, and concept slug handling."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)

    # Seed files in brain: 1 ADR, 1 existing connection, 1 daily file
    brain.write_text("knowledge/adr/ADR-001-tech-stack.md", "# ADR 001")
    brain.write_text("knowledge/connections/modules.md", "# Module Connections")
    brain.write_text(
        "daily/2026-10-30.md",
        "# Daily 2026-10-30\n\n## Facts (deterministic)\n- Module 1 passed\n",
    )

    fake_llm = FakeLLM(
        responses=[
            "TITLE: Architecture Paradigms\nDetailed overview of clean architecture and immutability.",
            "TITLE: Architecture Paradigms\nSecond concept attempt with identical title.",
        ]
    )

    compiler = KnowledgeCompiler(
        session_factory=db_session_factory,
        brain_for=brain_factory,
        llm=fake_llm,
        clock=_fixed_clock,
    )

    # First compile run
    r1 = await compiler.run(PID)
    assert r1.status == "compiled"
    assert r1.llm == "written"
    assert r1.concept_path == "knowledge/concepts/architecture-paradigms.md"
    assert brain.exists("knowledge/concepts/architecture-paradigms.md")

    # Verify concept article first line
    concept_content = brain.read_text(r1.concept_path)
    assert concept_content.startswith("<!-- generated by LLM from daily/2026-10-30.md; advisory only -->")
    assert "# Architecture Paradigms" in concept_content

    # Verify compiled-days recorded
    compiled_days = json.loads(brain.read_text("knowledge/.compiled-days.json"))
    assert "2026-10-30" in compiled_days

    # Verify index.md golden layout
    index_content = brain.read_text("knowledge/index.md")
    assert "## ADRs\n- [ADR-001-tech-stack](knowledge/adr/ADR-001-tech-stack.md)" in index_content
    assert (
        "## Concepts\n- [architecture-paradigms](knowledge/concepts/architecture-paradigms.md)"
        in index_content
    )
    assert "## Connections\n- [modules](knowledge/connections/modules.md)" in index_content
    assert "## Daily facts (latest 14)\n- [2026-10-30](daily/2026-10-30.md)" in index_content

    # Verify log.md has compile line
    log_content = brain.read_text("knowledge/log.md")
    assert "- 2026-10-31 compiled index (4 files)" in log_content

    # Second run same day -> skipped_already_ran
    r2 = await compiler.run(PID)
    assert r2.status == "skipped_already_ran"

    # Add a newer daily file, force=True -> recompile with collision-safe slug -2
    brain.write_text(
        "daily/2026-10-31.md",
        "# Daily 2026-10-31\n\n## Facts (deterministic)\n- Module 2 passed\n",
    )
    r3 = await compiler.run(PID, force=True)
    assert r3.status == "compiled"
    assert r3.llm == "written"
    assert r3.concept_path == "knowledge/concepts/architecture-paradigms-2.md"
    assert brain.exists("knowledge/concepts/architecture-paradigms-2.md")


@pytest.mark.asyncio
async def test_knowledge_compiler_missing_title_yields_failed(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify an LLM response missing 'TITLE:' yields llm='failed' without creating a file."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)
    brain.write_text("daily/2026-10-30.md", "# Facts\n")

    fake_llm = FakeLLM(responses=["Here is an article without the title header."])
    compiler = KnowledgeCompiler(session_factory=db_session_factory, brain_for=brain_factory, llm=fake_llm)

    res = await compiler.run(PID, force=True)
    assert res.llm == "failed"
    assert res.concept_path is None
    # No concept files created
    assert brain.list_files("knowledge/concepts", suffix=".md") == []


@pytest.mark.asyncio
async def test_job_scheduler_in_running_loop(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify JobScheduler in active loop schedules awaitable task running flush and compile."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)

    flush = DailyFlush(session_factory=db_session_factory, brain_for=brain_factory)
    compiler = KnowledgeCompiler(session_factory=db_session_factory, brain_for=brain_factory)
    scheduler = JobScheduler(flush, compiler)

    scheduler.schedule(PID)
    assert len(scheduler.tasks) == 1
    task = next(iter(scheduler.tasks))
    await task

    assert brain.exists(f"daily/{datetime.now(UTC).date().isoformat()}.md")
    assert brain.exists("knowledge/index.md")


def test_job_scheduler_in_thread_and_error_containment(
    tmp_path: Path,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify JobScheduler from sync context runs in thread, and flush ExecError does not abort compiler."""
    brain_factory = make_brain_for(tmp_path / "brains")
    brain = brain_factory(PID)

    class FailingFlush(DailyFlush):
        async def run(self, project_id: str, *, day: date | None = None) -> FlushResult:
            raise ExecError("Simulated execution failure in flush")

    failing_flush = FailingFlush(session_factory=db_session_factory, brain_for=brain_factory)
    compiler = KnowledgeCompiler(session_factory=db_session_factory, brain_for=brain_factory)
    scheduler = JobScheduler(failing_flush, compiler)

    # Call from sync code (outside running event loop)
    scheduler.schedule(PID)
    assert len(scheduler.threads) == 1
    t = scheduler.threads[0]
    t.join(timeout=10.0)
    assert not t.is_alive()

    # Flush failed, but compile still ran successfully
    assert brain.exists("knowledge/index.md")
    assert brain.exists("knowledge/.last-compile")
