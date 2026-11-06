"""Unit tests for halt report generation, loop diagnostics, AI suggestions, and triage rendering."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import FailureClass, GateId, GateStatus, ModuleKind, ModuleStatus
from app.core.halt_report import (
    ALLOWED_SUGGESTION_PREFIXES,
    AttemptRow,
    collect_halt_data,
    default_suggestions_for,
    latest_halt_report,
    render_halt_report,
    suggest_next_steps,
    write_halt_report,
)
from app.db import models_core
from app.db.base import Base
from app.llm.types import LLMMessage
from app.memory.brain_store import BrainStore


class FakeLLMRouter:
    """Mock LLMRouter capturing calls and returning structured Suggestions."""

    def __init__(self, items: list[str] | None = None, *, should_fail: bool = False) -> None:
        self.items = items if items is not None else []
        self.should_fail = should_fail
        self.recorded_calls: list[dict[str, Any]] = []

    async def complete_structured(
        self,
        project_id: str,
        purpose: str,
        messages: Sequence[LLMMessage],
        schema_model: type[Any],
        **kwargs: Any,
    ) -> Any:
        self.recorded_calls.append(
            {
                "project_id": project_id,
                "purpose": purpose,
                "messages": list(messages),
                "schema_model": schema_model,
            }
        )
        if self.should_fail:
            raise RuntimeError("LLM provider unavailable")
        return schema_model(items=self.items)


def setup_test_db() -> tuple[sessionmaker[Session], str, str]:
    """Create in-memory SQLite database populated with project, module, and 5 attempts."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    project_id = "p-test"
    module_id = "m-test"

    with session_factory() as session:
        proj = models_core.Project(
            id=project_id,
            name="GladronCore",
            target_repo_path="/tmp/repo",
            base_branch="main",
            run_state="HALTED_MAX_ATTEMPTS",
            run_version=5,
        )
        session.add(proj)

        mod = models_core.Module(
            id=module_id,
            project_id=project_id,
            kind=ModuleKind.FEATURE,
            order_index=1,
            title="Authentication Middleware",
            description="Secure auth handler",
            acceptance_criteria=["Valid bearer token authentication"],
            allowed_paths=["backend/app/core/auth.py"],
            allowed_dependencies=[],
            risk_tags=["security"],
            status=ModuleStatus.HALTED,
            code_attempts=5,
            branch_name="gladron/mod-1",
            checkpoint_ref="gladron/checkpoint-1",
        )
        session.add(mod)

        # Create 5 attempts with various findings and fingerprints
        for att_num in range(1, 6):
            att = models_core.Attempt(
                id=f"att-{att_num}",
                module_id=module_id,
                number=att_num,
                ladder_level=att_num,
                worker_adapter="generic_cli",
                commit_sha=f"sha{att_num}" * 10,
                failure_fingerprint="fp-loop-1234" if att_num in (2, 3, 4) else f"fp-{att_num}",
                failure_class=FailureClass.CODE,
                passed=False,
            )
            session.add(att)

            # Add GateResults with diverse findings
            if att_num == 1:
                findings_1 = [
                    {"gate": "G0", "severity": "LOW", "rule_id": "STYLE", "file": "auth.py", "line": 10},
                    {"gate": "G2", "severity": "HIGH", "rule_id": "TEST", "file": "test_auth.py", "line": 42},
                    {
                        "gate": "G3",
                        "severity": "CRITICAL",
                        "rule_id": "SQL_INJ",
                        "file": "auth.py",
                        "line": 99,
                    },
                    {"gate": "G4", "severity": "INFO", "rule_id": "CLEAN"},
                ]
                gr1 = models_core.GateResult(
                    id=f"gr-{att_num}",
                    attempt_id=att.id,
                    gate=GateId.G2,
                    status=GateStatus.FAILED,
                    findings_json=findings_1,
                )
                session.add(gr1)
            elif att_num == 5:
                # Progress case: fewer findings on final attempt
                findings_5 = [
                    {"gate": "G2", "severity": "HIGH", "rule_id": "TEST", "file": "test_auth.py", "line": 42},
                ]
                gr5 = models_core.GateResult(
                    id=f"gr-{att_num}",
                    attempt_id=att.id,
                    gate=GateId.G2,
                    status=GateStatus.FAILED,
                    findings_json=findings_5,
                )
                session.add(gr5)
            else:
                findings_mid = [
                    {"gate": "G2", "severity": "HIGH", "rule_id": "TEST", "file": "test_auth.py", "line": 42},
                    {"gate": "G1", "severity": "MEDIUM", "rule_id": "BUILD", "file": "auth.py", "line": 5},
                ]
                grmid = models_core.GateResult(
                    id=f"gr-{att_num}",
                    attempt_id=att.id,
                    gate=GateId.G2,
                    status=GateStatus.FAILED,
                    findings_json=findings_mid,
                )
                session.add(grmid)

        session.commit()

    return session_factory, project_id, module_id


def fake_git_diff(base: str, head: str) -> list[str]:
    """Deterministic mock diff returning changed files based on commit sha."""
    if "sha1" in head:
        return ["backend/app/core/auth.py", "backend/tests/test_auth.py"]
    if "sha2" in head:
        return ["backend/app/core/auth.py"]
    if "sha3" in head:
        return ["backend/app/core/auth.py"]
    if "sha4" in head:
        return ["backend/app/core/auth.py"]
    return ["backend/app/core/auth.py", "backend/app/core/errors.py"]


def test_collect_halt_data_attempts_findings_and_inspect_commands() -> None:
    """collect_halt_data collects 5 ordered attempts, ranks top 3 findings, and builds exact commands."""
    session_factory, project_id, module_id = setup_test_db()

    data = collect_halt_data(
        session_factory,
        project_id,
        module_id,
        "max_attempts",
        git_changed_files=fake_git_diff,
        forensic="Root cause: missing token header validation in handler.",
    )

    assert data.project_name == "GladronCore"
    assert data.module_order == 1
    assert data.module_title == "Authentication Middleware"
    assert data.reason == "max_attempts"
    assert len(data.attempts) == 5

    # Check attempt ordering and attributes
    att1 = data.attempts[0]
    assert att1.number == 1
    assert att1.ladder_level == 1
    assert att1.adapter == "generic_cli"
    assert att1.commit_sha == "sha1" * 10
    assert att1.passed is False

    # Top findings ordered by severity: CRITICAL > HIGH > LOW (> INFO dropped since capped at 3)
    assert len(att1.top_findings) == 3
    assert "[G3 CRITICAL] SQL_INJ at auth.py:99" in att1.top_findings[0]
    assert "[G2 HIGH] TEST at test_auth.py:42" in att1.top_findings[1]
    assert "[G0 LOW] STYLE at auth.py:10" in att1.top_findings[2]

    # Verify changed files via fake callable
    assert att1.changed_files == ("backend/app/core/auth.py", "backend/tests/test_auth.py")

    # Verify exact inspect commands
    assert data.inspect_commands == (
        "git log --oneline gladron/checkpoint-1..gladron/mod-1",
        "git diff gladron/checkpoint-1..gladron/mod-1 --stat",
        "git checkout gladron/mod-1",
    )
    assert data.forensic == "Root cause: missing token header validation in handler."


def test_loop_analysis_texts_for_loops_progress_and_file_scoping() -> None:
    """loop_analysis accurately reports repeated fingerprints, progress reduction, and modified files."""
    session_factory, project_id, module_id = setup_test_db()

    data = collect_halt_data(
        session_factory,
        project_id,
        module_id,
        "max_attempts",
        git_changed_files=fake_git_diff,
    )

    # 1. Fingerprint loop detected in attempts 2, 3, 4
    assert "fingerprint fp-loop-1234 repeated in attempts 2, 3, 4" in data.loop_analysis

    # 2. Progress detected: attempt 1 had 3 top findings, attempt 5 had 1 top finding
    assert "progress: findings reduced from 3 to 1" in data.loop_analysis

    # 3. File scope: attempts 2-5 changed only specific files
    assert "attempts 2-5 changed only files" in data.loop_analysis
    assert "backend/app/core/auth.py" in data.loop_analysis


def test_loop_analysis_no_progress_case() -> None:
    """loop_analysis detects when findings remained static across attempts."""
    row1 = AttemptRow(
        number=1,
        ladder_level=1,
        adapter="cli",
        commit_sha="c1",
        fingerprint="fp1",
        failure_class="CODE",
        top_findings=("[G2 HIGH] T1", "[G2 HIGH] T2"),
        changed_files=("a.py",),
        passed=False,
    )
    row2 = AttemptRow(
        number=2,
        ladder_level=2,
        adapter="cli",
        commit_sha="c2",
        fingerprint="fp2",
        failure_class="CODE",
        top_findings=("[G2 HIGH] T1", "[G2 HIGH] T2"),
        changed_files=("a.py",),
        passed=False,
    )

    from app.core.halt_report import _build_deterministic_loop_analysis

    analysis = _build_deterministic_loop_analysis((row1, row2))
    assert "no progress: findings remained at 2" in analysis


@pytest.mark.anyio
async def test_suggest_next_steps_vocabulary_filter_and_fenced_prompt() -> None:
    """suggest_next_steps filters non-vocabulary suggestions and verifies prompt has data inside a fence."""
    session_factory, project_id, module_id = setup_test_db()
    data = collect_halt_data(
        session_factory,
        project_id,
        module_id,
        "max_attempts",
        git_changed_files=fake_git_diff,
    )

    raw_ai_suggestions = [
        "Whisper a hint about using dependency injection",
        "Some completely unauthorized hallucinated advice",
        "Retry from ladder level 3",
        "Invalid action prefix here",
        "Skip this module",
    ]

    router = FakeLLMRouter(items=raw_ai_suggestions)
    filtered = await suggest_next_steps(cast(Any, router), project_id, data)

    # Unauthorized advice dropped; only vocabulary-compliant items retained
    assert len(filtered) == 3
    assert filtered[0] == "Whisper a hint about using dependency injection"
    assert filtered[1] == "Retry from ladder level 3"
    assert filtered[2] == "Skip this module"

    for item in filtered:
        assert any(item.startswith(prefix) for prefix in ALLOWED_SUGGESTION_PREFIXES)

    # Verify router prompt has data inside a fence
    assert len(router.recorded_calls) == 1
    call = router.recorded_calls[0]
    prompt_text = call["messages"][0].content
    assert "```json\n" in prompt_text
    assert "```" in prompt_text
    assert '"project_name": "GladronCore"' in prompt_text


@pytest.mark.anyio
async def test_suggest_next_steps_fallback_on_failure_and_no_router() -> None:
    """suggest_next_steps falls back to deterministic suggestions when router fails or is None."""
    session_factory, project_id, module_id = setup_test_db()
    data = collect_halt_data(
        session_factory,
        project_id,
        module_id,
        "max_attempts",
        git_changed_files=fake_git_diff,
    )

    # 1. Router is None
    res_no_router = await suggest_next_steps(None, project_id, data)
    assert len(res_no_router) > 0
    # Data has loops (attempts 2, 3, 4), so expect loop breaking suggestion
    assert "Whisper a hint about breaking the repetitive failure loop" in res_no_router

    # 2. Router fails with exception
    failing_router = FakeLLMRouter(should_fail=True)
    res_failed = await suggest_next_steps(cast(Any, failing_router), project_id, data)
    assert res_failed == res_no_router


def test_render_halt_report_all_sections_and_secret_redaction() -> None:
    """render_halt_report renders every required section and redacts secrets (e.g. AWS keys)."""
    session_factory, project_id, module_id = setup_test_db()

    data = collect_halt_data(
        session_factory,
        project_id,
        module_id,
        "max_attempts",
        git_changed_files=fake_git_diff,
        forensic="Leaked key AKIAIOSFODNN7EXAMPLE in config line 10.",
    )

    rendered = render_halt_report(data)

    # 1. Verify every section is present
    assert "# Halt Report: Module 1" in rendered
    assert "## Attempts Table" in rendered
    assert "## Loop Analysis" in rendered
    assert "## Forensic Analysis" in rendered
    assert "## What Changed Between Attempts" in rendered
    assert "## Suggested Next Steps" in rendered
    assert "## How to Inspect" in rendered
    assert "## Actions Available" in rendered

    # 2. Verify triage commands listed in Actions Available
    assert "**Whisper**" in rendered
    assert "**Retry from Level**" in rendered
    assert "**Time Machine**" in rendered
    assert "**Manual Fix & Continue**" in rendered
    assert "**Force Pass**" in rendered

    # 3. Verify AWS secret was redacted by the redactor
    assert "AKIAIOSFODNN7EXAMPLE" not in rendered
    assert "[REDACTED_AWS_KEY]" in rendered or "[REDACTED" in rendered

    # 4. Verify character length cap
    assert len(rendered) <= 40_000

    # 5. Verify deterministic output
    rendered_again = render_halt_report(data)
    assert rendered == rendered_again


def test_write_and_latest_halt_report(tmp_path: Path) -> None:
    """write_halt_report stores reports atomically; latest_halt_report returns the most recent."""
    brain = BrainStore(tmp_path / "brain")
    session_factory, project_id, module_id = setup_test_db()

    data = collect_halt_data(
        session_factory,
        project_id,
        module_id,
        "max_attempts",
        git_changed_files=fake_git_diff,
    )

    # No report exists yet
    assert latest_halt_report(brain, 1) is None

    # Write report 1
    rel1 = write_halt_report(brain, data, "Content of report 1")
    assert rel1.startswith("halt-reports/mod-1-")
    assert rel1.endswith(".md")

    # Write report 2 slightly later
    rel2 = write_halt_report(brain, data, "Content of report 2")
    assert rel2.startswith("halt-reports/mod-1-")

    # Read latest
    latest = latest_halt_report(brain, 1)
    assert latest is not None
    assert latest[0] == rel2
    assert latest[1] == "Content of report 2"

    # Module 99 has no report
    assert latest_halt_report(brain, 99) is None


def test_reason_variants_stalled_policy_infra() -> None:
    """default_suggestions_for produces customized suggestions across reason variants."""
    s_stalled = default_suggestions_for("stalled", False)
    assert any("making incremental progress" in s for s in s_stalled)

    s_policy = default_suggestions_for("policy", False)
    assert any("Add a rule about adhering to security" in s for s in s_policy)

    s_infra = default_suggestions_for("infra", False)
    assert any("infrastructure setup" in s for s in s_infra)

    for group in (s_stalled, s_policy, s_infra):
        for item in group:
            assert any(item.startswith(prefix) for prefix in ALLOWED_SUGGESTION_PREFIXES)
