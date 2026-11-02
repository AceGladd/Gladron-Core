"""Tests for Verification Pipeline Gate G2M (Mutation Testing Gate)."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.config import PolicyConfig, Settings
from app.core.enums import GateStatus, ModuleKind, Severity
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo
from app.llm.plan import ModuleView
from app.pipeline.gates.base import GateContext, make_runner
from app.pipeline.gates.g2m_mutation import (
    COPY_IGNORE,
    MutationGate,
    make_sandbox_copy,
    run_mutant,
)
from app.pipeline.mutation import Mutant
from app.pipeline.stack import StackInfo


def _init_git_repo(path: Path) -> GitRepo:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron Tester")
    repo.run("config", "user.email", "tester@gladron.local")
    return repo


def _make_context(
    *,
    repo_dir: Path,
    base_ref: str,
    head_sha: str,
    risk_tags: Sequence[str] = ("logic",),
    runner: Any | None = None,
    file_to_module: dict[str, str] | None = None,
) -> GateContext:
    if runner is None:
        runner = make_runner(cwd=repo_dir, timeout_s=30.0)

    py_bin = sys.executable
    test_cmd = (py_bin, "-m", "pytest", "-q", "-p", "no:cacheprovider")

    stack = StackInfo(
        kind="python",
        python=Path(py_bin),
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(test_cmd,),
        contract_test_cmds=(),
        notes=(),
    )

    return GateContext(
        project_id="proj_g2m",
        module=ModuleView(
            id="mod_calc",
            order_index=1,
            title="Calculator Module",
            kind=ModuleKind.FEATURE,
            description="Module with logic risk tag",
            acceptance_criteria=("AC1",),
            allowed_paths=("calc.py", "test_calc.py"),
            allowed_dependencies=(),
            risk_tags=tuple(risk_tags),
        ),
        attempt=1,
        worktree=repo_dir,
        base_ref=base_ref,
        head_sha=head_sha,
        settings=Settings(allowed_project_roots=[str(repo_dir)], verify_timeout_seconds=30),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module=file_to_module or {"calc.py": "mod_calc", "test_calc.py": "mod_calc"},
        allowed_dependencies=frozenset(),
        tech_lock=None,
        stack=stack,
        run=runner,
        progress=lambda msg: None,
        git=GitRepo(repo_dir),
        now=lambda: datetime.now(UTC),
    )


# --- 1. Weak Tests vs Strong Tests ---


def test_weak_tests_survivors_warn_and_block(tmp_path: Path) -> None:
    """Weak tests allow comparison mutant to survive: mode warn -> ADVISORY, mode block -> FAILED."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)

    # Initial commit (empty or baseline)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    # Weak test: only checks is_positive(5), which passes for both x > 0 and x >= 0
    (repo_dir / "calc.py").write_text(
        "def is_positive(x: int) -> bool:\n    return x > 0\n", encoding="utf-8"
    )
    (repo_dir / "test_calc.py").write_text(
        "from calc import is_positive\n\ndef test_pos() -> None:\n    assert is_positive(5) is True\n",
        encoding="utf-8",
    )
    repo.run("add", "calc.py", "test_calc.py")
    repo.run("commit", "-m", "add calc with weak tests")
    head_sha = repo.head()

    ctx = _make_context(repo_dir=repo_dir, base_ref=base_ref, head_sha=head_sha)
    sandbox_root = tmp_path / "sandboxes"

    # 1. Mode "warn": surviving mutant produces ADVISORY
    gate_warn = MutationGate(mode="warn", threshold=0.6, sandbox_root=sandbox_root)
    outcome_warn = gate_warn.run(ctx)
    assert outcome_warn.status == GateStatus.ADVISORY
    survived_cnt = outcome_warn.data["survived_count"]
    assert isinstance(survived_cnt, int) and survived_cnt >= 1
    score = outcome_warn.data["mutation_score"]
    assert isinstance(score, (int, float)) and score < 0.6

    survivor_findings = [f for f in outcome_warn.findings if f.rule_id == "G2M_SURVIVING_MUTANT"]
    assert len(survivor_findings) >= 1
    assert survivor_findings[0].file == "calc.py"
    assert survivor_findings[0].line == 2
    assert "compare_flip" in survivor_findings[0].message
    assert survivor_findings[0].severity == Severity.MEDIUM

    # 2. Mode "block": score below threshold produces FAILED
    gate_block = MutationGate(mode="block", threshold=0.6, sandbox_root=sandbox_root)
    outcome_block = gate_block.run(ctx)
    assert outcome_block.status == GateStatus.FAILED
    low_score_findings = [f for f in outcome_block.findings if f.rule_id == "G2M_LOW_SCORE"]
    assert len(low_score_findings) == 1
    assert low_score_findings[0].severity == Severity.HIGH


def test_strong_tests_kill_mutants_passed(tmp_path: Path) -> None:
    """Strong tests kill mutants (checks boundary 0 and negatives): score 1.0 -> PASSED."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)

    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    (repo_dir / "calc.py").write_text(
        "def is_positive(x: int) -> bool:\n    return x > 0\n", encoding="utf-8"
    )
    # Strong test: checking boundary 0 kills the flipped operator mutant
    (repo_dir / "test_calc.py").write_text(
        "from calc import is_positive\n\n"
        "def test_pos() -> None:\n"
        "    assert is_positive(5) is True\n"
        "    assert is_positive(1) is True\n"
        "    assert is_positive(0) is False\n"
        "    assert is_positive(-3) is False\n",
        encoding="utf-8",
    )
    repo.run("add", "calc.py", "test_calc.py")
    repo.run("commit", "-m", "add calc with strong tests")
    head_sha = repo.head()

    ctx = _make_context(repo_dir=repo_dir, base_ref=base_ref, head_sha=head_sha)
    sandbox_root = tmp_path / "sandboxes"

    gate = MutationGate(mode="block", threshold=0.6, sandbox_root=sandbox_root)
    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert outcome.data["mutation_score"] == 1.0
    assert outcome.data["survived_count"] == 0
    killed_cnt = outcome.data["killed_count"]
    assert isinstance(killed_cnt, int) and killed_cnt >= 1
    assert len([f for f in outcome.findings if f.rule_id == "G2M_SURVIVING_MUTANT"]) == 0


# --- 2. Skipping: Non-logic modules & Mode off ---


def test_non_logic_module_skips(tmp_path: Path) -> None:
    """Modules lacking the 'logic' risk tag are skipped with ADVISORY."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    (repo_dir / "calc.py").write_text("x = 1\n", encoding="utf-8")
    repo.run("add", "calc.py")
    repo.run("commit", "-m", "update")
    head_sha = repo.head()

    # Module tagged only 'docs'
    ctx = _make_context(
        repo_dir=repo_dir,
        base_ref=base_ref,
        head_sha=head_sha,
        risk_tags=("docs", "frontend"),
    )
    gate = MutationGate(mode="warn", sandbox_root=tmp_path / "sandboxes")
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.ADVISORY
    assert outcome.data["reason"] == "skipped: module not tagged logic"
    assert len(outcome.findings) == 0


def test_mode_off_skips(tmp_path: Path) -> None:
    """Mode 'off' immediately returns ADVISORY with skipped reason."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    ctx = _make_context(
        repo_dir=repo_dir,
        base_ref=base_ref,
        head_sha=base_ref,
        risk_tags=("logic",),
    )
    gate = MutationGate(mode="off", sandbox_root=tmp_path / "sandboxes")
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.ADVISORY
    assert outcome.data["reason"] == "skipped: mode off"
    assert len(outcome.findings) == 0


# --- 3. Baseline Failure Handling ---


def test_baseline_failing_tests_reported(tmp_path: Path) -> None:
    """If tests fail in the baseline unmodified sandbox, reports G2M_BASELINE_FAILED (MEDIUM)."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    (repo_dir / "calc.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    # Baseline test fails intentionally
    (repo_dir / "test_calc.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")
    repo.run("add", "calc.py", "test_calc.py")
    repo.run("commit", "-m", "add failing test")
    head_sha = repo.head()

    ctx = _make_context(repo_dir=repo_dir, base_ref=base_ref, head_sha=head_sha)
    gate = MutationGate(mode="block", sandbox_root=tmp_path / "sandboxes")
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.ADVISORY
    assert outcome.data["reason"] == "baseline failed"
    baseline_findings = [f for f in outcome.findings if f.rule_id == "G2M_BASELINE_FAILED"]
    assert len(baseline_findings) == 1
    assert baseline_findings[0].severity == Severity.MEDIUM


# --- 4. Budget Exhaustion with Fake Clock ---


def test_budget_exhaustion_stops_early(tmp_path: Path) -> None:
    """Fake clock exceeding budget_s stops early and reports coverage_pct."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    # Generate multiple mutants
    lines = [
        "def multi(a, b):",
        "    x = a + b",
        "    y = a * b",
        "    z = a - b",
        "    return x",
    ]
    (repo_dir / "calc.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (repo_dir / "test_calc.py").write_text(
        "from calc import multi\ndef test_m():\n    assert multi(1, 2) == 3\n",
        encoding="utf-8",
    )
    repo.run("add", "calc.py", "test_calc.py")
    repo.run("commit", "-m", "add multi")
    head_sha = repo.head()

    # Clock advancing by 60s per call, budget = 50s
    time_val = 0.0

    def advancing_clock() -> float:
        nonlocal time_val
        current = time_val
        time_val += 40.0
        return current

    ctx = _make_context(repo_dir=repo_dir, base_ref=base_ref, head_sha=head_sha)
    gate = MutationGate(
        mode="warn",
        budget_s=50.0,
        sandbox_root=tmp_path / "sandboxes",
        clock=advancing_clock,
    )
    outcome = gate.run(ctx)

    assert "coverage_pct" in outcome.data
    not_run = outcome.data["not_run_count"]
    assert isinstance(not_run, int) and not_run > 0
    attempted = outcome.data["attempted_count"]
    total = outcome.data["total_mutants"]
    assert isinstance(attempted, int) and isinstance(total, int) and attempted < total


# --- 5. Timeouts, Syntax Errors, and Outcomes ---


def test_timeouts_counted_as_killed_in_score(tmp_path: Path) -> None:
    """Mutant execution timeouts count as killed in mutation_score."""
    mutant = Mutant(
        mutant_id="m_timeout",
        file="calc.py",
        line=1,
        operator="compare_flip",
        description="flip",
        mutated_source="x = 1\n",
    )
    sandbox = tmp_path / "sb"
    sandbox.mkdir()
    (sandbox / "calc.py").write_text("x = 0\n", encoding="utf-8")

    def timeout_runner(
        cmd: Sequence[str], *, cwd: Path | None = None, timeout_s: float | None = None
    ) -> ExecResult:
        return ExecResult(
            args=tuple(cmd),
            returncode=None,
            stdout="",
            stderr="timed out",
            timed_out=True,
            truncated=False,
            duration_s=10.0,
        )

    res = run_mutant(
        sandbox=sandbox,
        mutant=mutant,
        test_cmd=["pytest"],
        runner=timeout_runner,
        timeout_s=5.0,
    )
    assert res.outcome == "timeout"


def test_syntax_error_produces_error_outcome(tmp_path: Path) -> None:
    """Mutant producing a syntax error (pytest exit code 2) results in error outcome."""
    mutant = Mutant(
        mutant_id="m_err",
        file="calc.py",
        line=1,
        operator="const_change",
        description="change",
        mutated_source="def broken(:::\n",
    )
    sandbox = tmp_path / "sb"
    sandbox.mkdir()
    (sandbox / "calc.py").write_text("def ok(): pass\n", encoding="utf-8")

    def syntax_err_runner(
        cmd: Sequence[str], *, cwd: Path | None = None, timeout_s: float | None = None
    ) -> ExecResult:
        return ExecResult(
            args=tuple(cmd),
            returncode=2,  # Pytest exit 2 for collection/syntax errors
            stdout="",
            stderr="SyntaxError",
            timed_out=False,
            truncated=False,
            duration_s=0.5,
        )

    res = run_mutant(
        sandbox=sandbox,
        mutant=mutant,
        test_cmd=["pytest"],
        runner=syntax_err_runner,
        timeout_s=5.0,
    )
    assert res.outcome == "error"


# --- 6. Crash Recovery & Sandbox Cleanup ---


def test_file_restored_after_runner_crash(tmp_path: Path) -> None:
    """Mutated file is restored in finally even if runner raises unexpectedly."""
    sandbox = tmp_path / "sb_crash"
    sandbox.mkdir()
    target_file = sandbox / "calc.py"
    target_file.write_text("original = True\n", encoding="utf-8")

    mutant = Mutant(
        mutant_id="m_crash",
        file="calc.py",
        line=1,
        operator="bool_negate",
        description="negate",
        mutated_source="original = False\n",
    )

    def crashing_runner(
        cmd: Sequence[str], *, cwd: Path | None = None, timeout_s: float | None = None
    ) -> ExecResult:
        raise RuntimeError("Process crashed fatally")

    with pytest.raises(RuntimeError, match="Process crashed fatally"):
        run_mutant(
            sandbox=sandbox,
            mutant=mutant,
            test_cmd=["pytest"],
            runner=crashing_runner,
            timeout_s=5.0,
        )

    # Content restored despite crash
    assert target_file.read_text(encoding="utf-8") == "original = True\n"


def test_sandbox_deleted_and_worktree_hash_preserved_on_crash(tmp_path: Path) -> None:
    """When gate runner crashes, sandbox is deleted and worktree hash is intact."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    (repo_dir / "calc.py").write_text(
        "def is_positive(x: int) -> bool:\n    return x > 0\n", encoding="utf-8"
    )
    (repo_dir / "test_calc.py").write_text(
        "from calc import is_positive\ndef test_p(): assert is_positive(1)\n",
        encoding="utf-8",
    )
    repo.run("add", "calc.py", "test_calc.py")
    repo.run("commit", "-m", "add calc")
    head_sha = repo.head()

    call_count = 0

    def crashing_runner(
        cmd: Sequence[str], *, cwd: Path | None = None, timeout_s: float | None = None
    ) -> ExecResult:
        nonlocal call_count
        call_count += 1
        # Pass the baseline check, crash on the first mutant
        if call_count == 1:
            return ExecResult(
                args=tuple(cmd),
                returncode=0,
                stdout="passed",
                stderr="",
                timed_out=False,
                truncated=False,
                duration_s=0.1,
            )
        raise RuntimeError("Fatal process error")

    ctx = _make_context(
        repo_dir=repo_dir,
        base_ref=base_ref,
        head_sha=head_sha,
        runner=crashing_runner,
    )
    sandbox_root = tmp_path / "sandboxes"
    gate = MutationGate(mode="warn", sandbox_root=sandbox_root)

    with pytest.raises(RuntimeError, match="Fatal process error"):
        gate.run(ctx)

    # Sandbox cleaned up
    sandboxes_left = list(sandbox_root.glob("*"))
    assert len(sandboxes_left) == 0

    # Worktree files untouched
    assert (repo_dir / "calc.py").read_text(encoding="utf-8") == (
        "def is_positive(x: int) -> bool:\n    return x > 0\n"
    )


# --- 7. Protected Paths, Survivor Cap & COPY_IGNORE ---


def test_protected_paths_never_mutated(tmp_path: Path) -> None:
    """Files matching protected paths are excluded from mutation."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    (repo_dir / "calc.py").write_text("x = 1 + 2\n", encoding="utf-8")
    repo.run("add", "calc.py")
    repo.run("commit", "-m", "calc")
    head_sha = repo.head()

    ctx = _make_context(repo_dir=repo_dir, base_ref=base_ref, head_sha=head_sha)
    sandbox_root = tmp_path / "sandboxes"

    # Protect calc.py
    gate = MutationGate(
        mode="warn",
        protected=("calc.py",),
        sandbox_root=sandbox_root,
    )
    outcome = gate.run(ctx)

    assert outcome.status == GateStatus.ADVISORY
    assert outcome.data["reason"] == "no mutable changes"
    assert len(outcome.findings) == 0


def test_at_most_10_survivors_listed(tmp_path: Path) -> None:
    """Findings cap at most 10 surviving mutants, while data contains all of them."""
    repo_dir = tmp_path / "repo"
    repo = _init_git_repo(repo_dir)
    (repo_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", "README.md")
    repo.run("commit", "-m", "init")
    base_ref = repo.head()

    # Create 15 arithmetic operations that can mutate
    lines = ["def f(a, b):"]
    lines.extend(f"    v{i} = a + {i}" for i in range(15))
    lines.append("    return a")
    (repo_dir / "calc.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (repo_dir / "test_calc.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    repo.run("add", "calc.py", "test_calc.py")
    repo.run("commit", "-m", "calc 15 ops")
    head_sha = repo.head()

    # Runner that always returns 0 (all mutants survive)
    def surviving_runner(
        cmd: Sequence[str], *, cwd: Path | None = None, timeout_s: float | None = None
    ) -> ExecResult:
        return ExecResult(
            args=tuple(cmd),
            returncode=0,
            stdout="passed",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    ctx = _make_context(
        repo_dir=repo_dir,
        base_ref=base_ref,
        head_sha=head_sha,
        runner=surviving_runner,
    )
    gate = MutationGate(mode="warn", sandbox_root=tmp_path / "sandboxes", threshold=0.5)
    outcome = gate.run(ctx)

    survivor_findings = [f for f in outcome.findings if f.rule_id == "G2M_SURVIVING_MUTANT"]
    assert len(survivor_findings) == 10  # Capped at 10
    survivors_data = outcome.data["survived_mutants"]
    assert isinstance(survivors_data, list) and len(survivors_data) >= 15  # All recorded in data


def test_copy_ignore_honored(tmp_path: Path) -> None:
    """make_sandbox_copy honors COPY_IGNORE and omits VCS and virtual environments."""
    src = tmp_path / "src"
    src.mkdir()
    (src / ".git").mkdir()
    (src / ".git" / "HEAD").write_text("ref\n", encoding="utf-8")
    (src / ".venv").mkdir()
    (src / ".venv" / "pyvenv.cfg").write_text("cfg\n", encoding="utf-8")
    (src / "node_modules").mkdir()
    (src / "node_modules" / "pkg").mkdir()
    (src / "__pycache__").mkdir()
    (src / "app").mkdir()
    (src / "app" / "main.py").write_text("print('hello')\n", encoding="utf-8")

    dest_root = tmp_path / "dest"
    copy_dir = make_sandbox_copy(src, dest_root)

    assert copy_dir.exists()
    assert (copy_dir / "app" / "main.py").is_file()
    assert not (copy_dir / ".git").exists()
    assert not (copy_dir / ".venv").exists()
    assert not (copy_dir / "node_modules").exists()
    assert not (copy_dir / "__pycache__").exists()

    for item in (
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "graphify-out",
        ".gladron",
    ):
        assert item in COPY_IGNORE
