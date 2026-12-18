"""Tests for V7 Prompt 02A: Tier-0 Zero-Token Auto-Fixers & Dual-Gear Execution Router."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.deep_analyzer import DiscoveredVerifySuite
from app.core.dual_gear import (
    is_architectural_revision,
    select_cascade_plan,
    select_execution_gear,
)
from app.core.tier0_autofix import run_tier0_autofix

_RUFF_EXE = Path(__file__).resolve().parents[1] / ".venv" / "Scripts" / "ruff.exe"


@pytest.mark.asyncio
async def test_tier0_autofix_fixes_unused_import_with_ruff_at_zero_tokens(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    sample = repo / "sample.py"
    sample.write_text("import os\n\ndef add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    suites = (
        [
            DiscoveredVerifySuite(
                subproject_root=".",
                language="python",
                lint_cmds=[[str(_RUFF_EXE), "check"]],
            )
        ]
        if _RUFF_EXE.is_file()
        else []
    )
    res = await run_tier0_autofix(repo, ["sample.py"], suites=suites)
    if _RUFF_EXE.is_file():
        assert res.applied is True
        assert "ruff" in res.tools_run
        assert "sample.py" in res.files_modified
        assert "import os" not in sample.read_text(encoding="utf-8")


def test_dual_gear_routes_localized_retry_to_gear1_and_complex_task_to_gear2() -> None:
    g1 = select_execution_gear(
        prompt="Fix type error in calc.py",
        target_files=["calc.py"],
        attempt=2,
        failed_gate="stage_1_typecheck:mypy",
        has_direct_api=True,
    )
    assert g1.gear == "gear1_direct"
    assert g1.reasoning_effort == "low"
    assert g1.max_turns <= 2

    g2 = select_execution_gear(
        prompt="Refactor authentication architecture and migrate database schema across modules",
        target_files=["a.py", "b.py", "c.py", "d.py"],
        attempt=1,
        failed_gate=None,
        has_direct_api=True,
    )
    assert g2.gear == "gear2_cli"
    assert g2.reasoning_effort == "high"
    assert g2.max_turns >= 12


def test_cascade_plan_and_architectural_revision_classification() -> None:
    trivial = select_cascade_plan(
        prompt="Fix typo in banner text",
        target_files=["ui.py"],
        attempt=1,
    )
    assert trivial.run_t1 is False
    assert trivial.coder_tier == "tier4_fast"
    assert trivial.run_t3 is False

    complex_plan = select_cascade_plan(
        prompt="Refactor authentication architecture and migrate database schema",
        target_files=["a.py", "b.py", "c.py", "d.py"],
        attempt=1,
    )
    assert complex_plan.run_t1 is True
    assert complex_plan.coder_tier == "tier2_coder"
    assert complex_plan.run_t3 is True

    assert is_architectural_revision(["Missing null check in helper"], ["a.py"]) is False
    assert (
        is_architectural_revision(
            ["Multi-file schema redesign needed across auth modules"],
            ["a.py", "b.py", "c.py"],
        )
        is True
    )
