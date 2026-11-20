"""Deterministic offline tests for the CPAC benchmark harness."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.benchmark.cli import main as benchmark_cli_main
from app.benchmark.metrics import (
    compare_runs,
    compute_net_cost_usd,
    compute_percentile,
    summarize_suite,
)
from app.benchmark.runner import (
    BenchmarkRunner,
    import_external_baseline,
    load_run_artifact,
    load_suite,
    render_comparison_markdown,
    write_results,
)
from app.benchmark.schema import (
    BenchmarkSuite,
    BenchmarkTask,
    ExecutionTrace,
    ModelPricing,
    TaskRunResult,
    TokenBreakdown,
)
from app.core.errors import ValidationFailure


def _init_temp_git_repo(repo_dir: Path) -> str:
    """Create a clean local git repository with one failing test and return HEAD SHA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8", newline="\n")

    for argv in (
        ["git", "init"],
        ["git", "config", "user.email", "bench@example.invalid"],
        ["git", "config", "user.name", "Bench Bot"],
        ["git", "add", "."],
        ["git", "commit", "-m", "Initial broken repo"],
    ):
        proc = subprocess.run(
            argv,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
            shell=False,
        )
        assert proc.returncode == 0, f"git command failed: {argv} -> {proc.stderr}"

    sha_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
        shell=False,
    )
    return sha_proc.stdout.strip()


def _make_result(
    task_id: str,
    runner_name: str,
    *,
    accepted: bool,
    cost_usd: float,
    attempts: int = 1,
    cache_read: int = 0,
    tokens_in: int = 1000,
    tokens_out: int = 200,
    wall_clock_s: float = 5.0,
) -> TaskRunResult:
    return TaskRunResult(
        task_id=task_id,
        runner_name=runner_name,
        model_id="claude-sonnet-test",
        accepted=accepted,
        first_pass_accepted=accepted and attempts == 1,
        attempts=attempts,
        wall_clock_s=wall_clock_s,
        tokens=TokenBreakdown(
            tokens_in=tokens_in,
            tokens_cache_read=cache_read,
            tokens_cache_write=0,
            tokens_out=tokens_out,
        ),
        net_cost_usd=cost_usd,
        executed_at_utc="2026-11-20T12:00:00Z",
    )


def test_compute_net_cost_usd_with_cache_discounts() -> None:
    """Verify exact USD arithmetic across uncached, cache read, cache write, and output tokens."""
    pricing = ModelPricing(
        model_id="claude-sonnet-test",
        input_per_mtok_usd=3.0,
        cache_read_per_mtok_usd=0.30,
        cache_write_per_mtok_usd=3.75,
        output_per_mtok_usd=15.0,
    )
    tokens = TokenBreakdown(
        tokens_in=100_000,
        tokens_cache_read=500_000,
        tokens_cache_write=200_000,
        tokens_out=50_000,
    )
    # 0.30 + 0.15 + 0.75 + 0.75 = 1.95
    assert compute_net_cost_usd(tokens, pricing) == pytest.approx(1.95, abs=1e-9)
    assert tokens.total_input_tokens == 800_000
    assert tokens.cache_hit_ratio == pytest.approx(0.625, abs=1e-9)
    assert TokenBreakdown().cache_hit_ratio == 0.0


def test_compare_runs_rejects_cost_savings_that_drop_acceptance() -> None:
    """Gate MUST REJECT an optimization that saves 40% cost but drops acceptance from 90% to 80%."""
    base_results = [
        _make_result(f"task_{i:02d}", "baseline", accepted=(i < 9), cost_usd=0.10)
        for i in range(10)
    ]
    cand_results = [
        _make_result(
            f"task_{i:02d}",
            "candidate",
            accepted=(i < 8),
            cost_usd=0.06,
            cache_read=4000,
        )
        for i in range(10)
    ]
    base_sum = summarize_suite("suite-1", "baseline", base_results)
    cand_sum = summarize_suite("suite-1", "candidate", cand_results)
    report = compare_runs(base_sum, cand_sum, base_results, cand_results)

    assert report.verdict == "REJECT"
    assert report.acceptance_delta_pp == pytest.approx(-10.0)
    assert any("Acceptance rate dropped" in reason for reason in report.reasons)


def test_compare_runs_keeps_cheaper_equal_or_better_acceptance() -> None:
    """Gate MUST KEEP a candidate with equal/higher acceptance and lower CPAC."""
    base_results = [
        _make_result("task_01", "baseline", accepted=True, cost_usd=0.10, attempts=2, wall_clock_s=12.0),
        _make_result("task_02", "baseline", accepted=True, cost_usd=0.10, attempts=2, wall_clock_s=18.0),
    ]
    cand_results = [
        _make_result(
            "task_01",
            "candidate",
            accepted=True,
            cost_usd=0.04,
            attempts=1,
            cache_read=4000,
            wall_clock_s=6.0,
        ),
        _make_result(
            "task_02",
            "candidate",
            accepted=True,
            cost_usd=0.04,
            attempts=1,
            cache_read=4000,
            wall_clock_s=8.0,
        ),
    ]
    base_sum = summarize_suite("suite-1", "baseline", base_results)
    cand_sum = summarize_suite("suite-1", "candidate", cand_results)
    report = compare_runs(
        base_sum,
        cand_sum,
        base_results,
        cand_results,
        min_cpac_improvement_pct=20.0,
    )

    assert report.verdict == "KEEP"
    assert report.cpac_delta_pct == pytest.approx(-60.0)
    assert report.acceptance_delta_pp == pytest.approx(0.0)
    assert report.cache_hit_delta_pp > 0.0
    assert len(report.per_task_deltas) == 2
    assert report.per_task_deltas[0]["task_id"] == "task_01"
    assert report.per_task_deltas[0]["cost_delta_usd"] == pytest.approx(-0.06)


class _FixingExecutor:
    runner_name = "gladron-v5-test"

    async def execute(self, task: BenchmarkTask, worktree_dir: Path) -> ExecutionTrace:
        _ = task
        (worktree_dir / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
            newline="\n",
        )
        return ExecutionTrace(
            model_id="claude-sonnet-test",
            attempts=1,
            tokens=TokenBreakdown(
                tokens_in=500,
                tokens_cache_read=2000,
                tokens_cache_write=0,
                tokens_out=100,
            ),
        )


def test_runner_executes_in_isolated_git_worktree_and_cleans_up(tmp_path: Path) -> None:
    """Runner executes in detached worktree, verifies pass, leaves source untouched, cleans up."""
    repo_dir = tmp_path / "source_repo"
    wt_parent = tmp_path / "worktrees"
    base_sha = _init_temp_git_repo(repo_dir)

    pricing = ModelPricing(
        model_id="claude-sonnet-test",
        input_per_mtok_usd=3.0,
        cache_read_per_mtok_usd=0.30,
        cache_write_per_mtok_usd=3.75,
        output_per_mtok_usd=15.0,
    )
    runner = BenchmarkRunner(
        workspace_root=repo_dir,
        pricing_by_model={pricing.model_id: pricing},
        worktree_parent=wt_parent,
    )
    task = BenchmarkTask(
        task_id="fix_add_bug",
        title="Fix add() subtraction bug",
        repo_path="$SELF",
        base_commit=base_sha,
        category="bugfix",
        complexity="small",
        language="python",
        prompt="Fix add() in calc.py so add(2, 3) returns 5.",
        verify_commands=[
            [sys.executable, "-c", "import calc; assert calc.add(2, 3) == 5"],
        ],
        forbidden_globs=["tests/*", "pyproject.toml"],
    )

    result = asyncio.run(runner.run_task(task, _FixingExecutor()))

    assert result.accepted is True
    assert result.first_pass_accepted is True
    assert result.runner_name == "gladron-v5-test"
    assert result.files_touched == ["calc.py"]
    assert result.diff_lines_added == 1
    assert result.diff_lines_removed == 1
    assert result.net_cost_usd > 0.0
    assert result.failure_reason is None
    # Source repository working tree must remain completely untouched
    assert "return a - b" in (repo_dir / "calc.py").read_text(encoding="utf-8")
    # Temporary worktree staging directory must be completely removed
    assert list(wt_parent.iterdir()) == []


class _ForbiddenTouchExecutor:
    runner_name = "cheating-agent"

    async def execute(self, task: BenchmarkTask, worktree_dir: Path) -> ExecutionTrace:
        _ = task
        (worktree_dir / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
            newline="\n",
        )
        (worktree_dir / "tests" / "test_calc.py").write_text(
            "def test_add() -> None:\n    assert True\n",
            encoding="utf-8",
            newline="\n",
        )
        return ExecutionTrace(model_id="claude-sonnet-test", attempts=1)


def test_runner_rejects_forbidden_glob_modification(tmp_path: Path) -> None:
    """Modifying a forbidden glob (e.g. tests/*) MUST set accepted=False with clear failure_reason."""
    repo_dir = tmp_path / "source_repo"
    wt_parent = tmp_path / "worktrees"
    base_sha = _init_temp_git_repo(repo_dir)

    runner = BenchmarkRunner(workspace_root=repo_dir, worktree_parent=wt_parent)
    task = BenchmarkTask(
        task_id="forbid_tests_edit",
        title="Must not modify tests/*",
        repo_path="$SELF",
        base_commit=base_sha,
        category="bugfix",
        complexity="small",
        language="python",
        prompt="Fix calc.py without touching tests/* or pyproject.toml.",
        verify_commands=[[sys.executable, "-c", "import calc; assert calc.add(2, 3) == 5"]],
        forbidden_globs=["tests/*", "pyproject.toml"],
    )

    result = asyncio.run(runner.run_task(task, _ForbiddenTouchExecutor()))

    assert result.accepted is False
    assert result.first_pass_accepted is False
    assert result.failure_reason is not None
    assert "Forbidden file(s) modified" in result.failure_reason
    assert "tests/test_calc.py" in result.failure_reason
    assert list(wt_parent.iterdir()) == []


class _SlowExecutor:
    runner_name = "slow-agent"

    async def execute(self, task: BenchmarkTask, worktree_dir: Path) -> ExecutionTrace:
        _ = (task, worktree_dir)
        await asyncio.sleep(5.0)
        return ExecutionTrace(model_id="claude-sonnet-test", attempts=1)


def test_runner_handles_executor_timeout_and_cleans_worktree(tmp_path: Path) -> None:
    """Executor timeout MUST return accepted=False cleanly and still delete temp worktree."""
    repo_dir = tmp_path / "source_repo"
    wt_parent = tmp_path / "worktrees"
    base_sha = _init_temp_git_repo(repo_dir)

    runner = BenchmarkRunner(workspace_root=repo_dir, worktree_parent=wt_parent)
    task = BenchmarkTask(
        task_id="timeout_case",
        title="Timeout handling",
        repo_path="$SELF",
        base_commit=base_sha,
        category="bugfix",
        complexity="small",
        language="python",
        prompt="Slow task that exceeds timeout.",
        verify_commands=[[sys.executable, "-c", "print('ok')"]],
        timeout_s=0.15,
    )

    result = asyncio.run(runner.run_task(task, _SlowExecutor()))

    assert result.accepted is False
    assert result.failure_reason is not None
    assert "timed out" in result.failure_reason.lower()
    assert list(wt_parent.iterdir()) == []


def test_markdown_report_and_cli_compare_exit_codes(tmp_path: Path) -> None:
    """CLI compare writes Markdown report and exits 0 on KEEP, 2 on REJECT with --strict."""
    base_path = tmp_path / "baseline.json"
    good_cand_path = tmp_path / "cand_good.json"
    bad_cand_path = tmp_path / "cand_bad.json"
    out_md = tmp_path / "report.md"
    out_json = tmp_path / "report.json"

    base_results = [
        _make_result("task_a", "antigravity-baseline", accepted=True, cost_usd=0.12),
        _make_result("task_b", "antigravity-baseline", accepted=True, cost_usd=0.08),
    ]
    good_results = [
        _make_result("task_a", "gladron-v5", accepted=True, cost_usd=0.05, cache_read=3000),
        _make_result("task_b", "gladron-v5", accepted=True, cost_usd=0.03, cache_read=3000),
    ]
    bad_results = [
        _make_result("task_a", "gladron-bad", accepted=True, cost_usd=0.20),
        _make_result("task_b", "gladron-bad", accepted=False, cost_usd=0.15),
    ]

    write_results(base_path, suite_id="real-suite", runner_name="antigravity-baseline", results=base_results)
    write_results(good_cand_path, suite_id="real-suite", runner_name="gladron-v5", results=good_results)
    write_results(bad_cand_path, suite_id="real-suite", runner_name="gladron-bad", results=bad_results)

    code_keep = benchmark_cli_main(
        [
            "compare",
            "--baseline",
            str(base_path),
            "--candidate",
            str(good_cand_path),
            "--out-md",
            str(out_md),
            "--out-json",
            str(out_json),
            "--strict",
        ]
    )
    assert code_keep == 0
    md_text = out_md.read_text(encoding="utf-8")
    assert "`KEEP`" in md_text
    assert "CPAC (USD / accepted)" in md_text
    assert "`task_a`" in md_text
    assert json.loads(out_json.read_text(encoding="utf-8"))["verdict"] == "KEEP"

    code_reject = benchmark_cli_main(
        [
            "compare",
            "--baseline",
            str(base_path),
            "--candidate",
            str(bad_cand_path),
            "--strict",
        ]
    )
    assert code_reject == 2

    code_non_strict = benchmark_cli_main(
        [
            "compare",
            "--baseline",
            str(base_path),
            "--candidate",
            str(bad_cand_path),
        ]
    )
    assert code_non_strict == 0


def test_cli_init_suite_import_baseline_and_run_subcommands(tmp_path: Path) -> None:
    """Exercise init-suite, import-baseline, and run (noop + command) end-to-end offline."""
    suite_path = tmp_path / "starter_suite.json"
    assert benchmark_cli_main(["init-suite", "--out", str(suite_path), "--suite-id", "starter-01"]) == 0
    loaded = load_suite(suite_path)
    assert loaded.suite_id == "starter-01"
    assert len(loaded.tasks) == 5
    assert {t.category for t in loaded.tasks} == {"bugfix", "feature", "refactor", "type_fix", "test_add"}

    raw_external = tmp_path / "claude_raw.json"
    raw_items = [
        _make_result("task_1", "claude-code-baseline", accepted=True, cost_usd=0.07).model_dump(mode="json")
    ]
    raw_external.write_text(json.dumps(raw_items), encoding="utf-8", newline="\n")

    imported = import_external_baseline(raw_external)
    assert len(imported) == 1
    assert imported[0].runner_name == "claude-code-baseline"

    normalized_out = tmp_path / "claude_normalized.json"
    assert (
        benchmark_cli_main(
            [
                "import-baseline",
                "--input",
                str(raw_external),
                "--out",
                str(normalized_out),
                "--suite-id",
                "starter-01",
            ]
        )
        == 0
    )
    artifact = load_run_artifact(normalized_out)
    assert artifact.suite_id == "starter-01"
    assert artifact.summary.cpac_usd == pytest.approx(0.07)

    # Run a real single-task suite using CLI `run --executor command` on a temp git repo
    repo_dir = tmp_path / "run_repo"
    base_sha = _init_temp_git_repo(repo_dir)
    mini_suite_path = tmp_path / "mini_suite.json"
    mini_suite = BenchmarkSuite(
        suite_id="mini-suite",
        tasks=[
            BenchmarkTask(
                task_id="cli_fix_add",
                title="Fix add via command executor",
                repo_path=str(repo_dir),
                base_commit=base_sha,
                category="bugfix",
                complexity="small",
                language="python",
                prompt="Fix calc.py",
                verify_commands=[[sys.executable, "-c", "import calc; assert calc.add(2, 3) == 5"]],
            )
        ],
    )
    mini_suite_path.write_text(
        json.dumps(mini_suite.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    run_noop_out = tmp_path / "run_noop.json"
    assert (
        benchmark_cli_main(
            [
                "run",
                "--suite",
                str(mini_suite_path),
                "--out",
                str(run_noop_out),
                "--runner-name",
                "noop-baseline",
                "--executor",
                "noop",
                "--workspace-root",
                str(repo_dir),
            ]
        )
        == 0
    )
    noop_artifact = load_run_artifact(run_noop_out)
    assert noop_artifact.summary.accepted_tasks == 0
    assert noop_artifact.summary.cpac_usd is None

    fix_script = (
        "from pathlib import Path; "
        "Path('calc.py').write_text('def add(a, b): return a + b\\n', encoding='utf-8')"
    )
    fix_cmd = json.dumps([sys.executable, "-c", fix_script])
    run_cmd_out = tmp_path / "run_cmd.json"
    assert (
        benchmark_cli_main(
            [
                "run",
                "--suite",
                str(mini_suite_path),
                "--out",
                str(run_cmd_out),
                "--runner-name",
                "cmd-candidate",
                "--executor",
                "command",
                "--command-json",
                fix_cmd,
                "--workspace-root",
                str(repo_dir),
            ]
        )
        == 0
    )
    cmd_artifact = load_run_artifact(run_cmd_out)
    assert cmd_artifact.summary.accepted_tasks == 1
    assert cmd_artifact.results[0].accepted is True


def test_metrics_edge_cases_and_validation() -> None:
    """Cover empty summaries, percentile bounds, zero-accepted gate rules, and schema validation."""
    empty_sum = summarize_suite("s1", "base", [])
    assert empty_sum.total_tasks == 0
    assert empty_sum.cpac_usd is None
    assert compute_percentile([], 50.0) == 0.0
    assert compute_percentile([4.0], 95.0) == 4.0
    assert compute_percentile([1.0, 2.0, 3.0, 4.0], 50.0) == pytest.approx(2.5)

    with pytest.raises(ValidationFailure):
        compute_percentile([1.0], 105.0)

    zero_base = [_make_result("task_1", "base", accepted=False, cost_usd=0.20)]
    one_cand = [_make_result("task_1", "cand", accepted=True, cost_usd=0.10)]
    keep_from_zero = compare_runs(
        summarize_suite("s1", "base", zero_base),
        summarize_suite("s1", "cand", one_cand),
        zero_base,
        one_cand,
    )
    assert keep_from_zero.verdict == "KEEP"
    assert "`KEEP`" in render_comparison_markdown(keep_from_zero)

    zero_cand = [_make_result("task_1", "cand", accepted=False, cost_usd=0.01)]
    reject_zero = compare_runs(
        summarize_suite("s1", "base", one_cand),
        summarize_suite("s1", "cand", zero_cand),
        one_cand,
        zero_cand,
    )
    assert reject_zero.verdict == "REJECT"

    with pytest.raises(ValidationError):
        BenchmarkTask(
            task_id="BAD ID!",
            title="Invalid slug",
            repo_path="$SELF",
            base_commit="HEAD",
            category="bugfix",
            complexity="small",
            language="python",
            prompt="Fix it",
            verify_commands=[["pytest"]],
        )

    # Added/removed tasks + zero-cost baseline + CPAC regression REJECT + negative tolerance errors
    base_zero_cost = [
        _make_result("task_1", "base", accepted=True, cost_usd=0.0),
        _make_result("task_removed", "base", accepted=True, cost_usd=0.0),
    ]
    cand_nonzero_cost = [
        _make_result("task_1", "cand", accepted=True, cost_usd=0.05),
        _make_result("task_added", "cand", accepted=True, cost_usd=0.05),
    ]
    zero_to_nonzero = compare_runs(
        summarize_suite("s1", "base", base_zero_cost),
        summarize_suite("s1", "cand", cand_nonzero_cost),
        base_zero_cost,
        cand_nonzero_cost,
    )
    assert zero_to_nonzero.verdict == "REJECT"
    assert zero_to_nonzero.cpac_delta_pct is None
    statuses = {str(d["task_id"]): str(d["status_change"]) for d in zero_to_nonzero.per_task_deltas}
    assert statuses == {"task_1": "unchanged", "task_removed": "removed", "task_added": "added"}

    zero_to_zero = compare_runs(
        summarize_suite("s1", "base", base_zero_cost),
        summarize_suite("s1", "cand", base_zero_cost),
        base_zero_cost,
        base_zero_cost,
    )
    assert zero_to_zero.verdict == "KEEP"
    assert zero_to_zero.cpac_delta_pct == pytest.approx(0.0)

    more_expensive = [_make_result("task_1", "cand", accepted=True, cost_usd=0.25)]
    cpac_regress = compare_runs(
        summarize_suite("s1", "base", one_cand),
        summarize_suite("s1", "cand", more_expensive),
        one_cand,
        more_expensive,
    )
    assert cpac_regress.verdict == "REJECT"
    assert cpac_regress.cpac_delta_pct == pytest.approx(150.0)

    with pytest.raises(ValidationFailure):
        compare_runs(empty_sum, empty_sum, [], [], max_acceptance_drop_pp=-1.0)
    with pytest.raises(ValidationFailure):
        compare_runs(empty_sum, empty_sum, [], [], min_cpac_improvement_pct=-1.0)
    with pytest.raises(ValidationFailure):
        summarize_suite(" ", "base", [])
    with pytest.raises(ValidationFailure):
        summarize_suite("s1", " ", [])


class _NewFileAndErrorExecutor:
    def __init__(self, *, mode: str) -> None:
        self._mode = mode

    async def execute(self, task: BenchmarkTask, worktree_dir: Path) -> ExecutionTrace:
        _ = task
        if self._mode == "raise":
            raise ValidationFailure("simulated executor failure")
        if self._mode == "trace_error":
            return ExecutionTrace(model_id="test-model", error="patch failed to apply")
        (worktree_dir / "helper.py").write_text("x = 1\ny = 2\n", encoding="utf-8", newline="\n")
        return ExecutionTrace(model_id="test-model", attempts=2, net_cost_usd=0.123)


def test_runner_failure_modes_untracked_diff_and_cli_errors(tmp_path: Path) -> None:
    """Cover untracked file line counts, trace/exception failures, and CLI error exit code 1."""
    repo_dir = tmp_path / "source_repo"
    wt_parent = tmp_path / "worktrees"
    base_sha = _init_temp_git_repo(repo_dir)
    runner = BenchmarkRunner(workspace_root=repo_dir, worktree_parent=wt_parent, verify_timeout_s=30.0)

    failing_task = BenchmarkTask(
        task_id="verify_fails",
        title="Failing verify command with untracked file",
        repo_path="$SELF",
        base_commit=base_sha,
        category="feature",
        complexity="small",
        language="python",
        prompt="Create helper.py",
        verify_commands=[[sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(1)"]],
        forbidden_globs=["forbidden/**"],
    )

    res_fail = asyncio.run(runner.run_task(failing_task, _NewFileAndErrorExecutor(mode="untracked")))
    assert res_fail.accepted is False
    assert "helper.py" in res_fail.files_touched
    assert res_fail.diff_lines_added == 2
    assert res_fail.net_cost_usd == pytest.approx(0.123)
    assert res_fail.failure_reason is not None
    assert "exited 1" in res_fail.failure_reason

    res_trace_err = asyncio.run(runner.run_task(failing_task, _NewFileAndErrorExecutor(mode="trace_error")))
    assert res_trace_err.accepted is False
    assert res_trace_err.failure_reason == "patch failed to apply"

    res_exc = asyncio.run(runner.run_task(failing_task, _NewFileAndErrorExecutor(mode="raise")))
    assert res_exc.accepted is False
    assert res_exc.failure_reason is not None
    assert "VALIDATION_FAILURE" in res_exc.failure_reason
    assert list(wt_parent.iterdir()) == []

    # CLI error paths return exit code 1 cleanly without crashing
    missing_code = benchmark_cli_main(
        [
            "compare",
            "--baseline",
            str(tmp_path / "missing.json"),
            "--candidate",
            str(tmp_path / "missing2.json"),
        ]
    )
    assert missing_code == 1
    suite_path = tmp_path / "s.json"
    assert benchmark_cli_main(["init-suite", "--out", str(suite_path)]) == 0
    assert (
        benchmark_cli_main(
            [
                "run",
                "--suite",
                str(suite_path),
                "--out",
                str(tmp_path / "out.json"),
                "--executor",
                "command",
                "--command-json",
                "not-json",
            ]
        )
        == 1
    )

