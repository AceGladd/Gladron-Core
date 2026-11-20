"""CLI entry point for CPAC benchmark execution, baseline import, and comparison."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from app.benchmark.metrics import compare_runs
from app.benchmark.runner import (
    BenchmarkRunner,
    NoopExecutor,
    SubprocessTaskExecutor,
    TaskExecutor,
    load_run_artifact,
    load_suite,
    write_comparison_outputs,
    write_run_artifact,
)
from app.benchmark.schema import BenchmarkSuite, BenchmarkTask
from app.core.errors import GladronError, ValidationFailure


def build_starter_suite(suite_id: str = "gladron-starter-suite") -> BenchmarkSuite:
    """Create a valid 5-task starter manifest ready to expand to 20-30 real tasks."""
    return BenchmarkSuite(
        suite_id=suite_id,
        description=(
            "Starter CPAC benchmark suite covering bugfix, feature, refactor, type_fix, "
            "and test_add categories. Duplicate and expand with 20-30 real commits."
        ),
        tasks=[
            BenchmarkTask(
                task_id="bugfix_cache_key",
                title="Fix deterministic cache key normalization bug",
                repo_path="$SELF",
                base_commit="HEAD",
                category="bugfix",
                complexity="small",
                language="python",
                prompt=(
                    "Fix cache key normalization so path separators and case differences "
                    "on Windows produce identical cache keys without touching unrelated modules."
                ),
                verify_commands=[["pytest", "-q"]],
                expected_touched_globs=["backend/app/**"],
                forbidden_globs=["backend/pyproject.toml", "tech-lock.json"],
            ),
            BenchmarkTask(
                task_id="feature_telemetry_export",
                title="Add JSON telemetry summary helper",
                repo_path="$SELF",
                base_commit="HEAD",
                category="feature",
                complexity="medium",
                language="python",
                prompt=(
                    "Implement a deterministic JSON summary exporter with strict Pydantic "
                    "models and offline unit tests."
                ),
                verify_commands=[["pytest", "-q"], ["mypy", "--strict", "app"]],
                expected_touched_globs=["backend/app/**", "backend/tests/**"],
                forbidden_globs=["tech-lock.json"],
            ),
            BenchmarkTask(
                task_id="refactor_context_slice",
                title="Extract reusable context slicing helper",
                repo_path="$SELF",
                base_commit="HEAD",
                category="refactor",
                complexity="medium",
                language="python",
                prompt=(
                    "Extract duplicated context slicing logic into a single pure helper "
                    "while preserving all existing behavior and tests."
                ),
                verify_commands=[["pytest", "-q"], ["ruff", "check", "app"]],
                expected_touched_globs=["backend/app/**"],
                forbidden_globs=["backend/pyproject.toml"],
            ),
            BenchmarkTask(
                task_id="type_fix_strict_annotations",
                title="Resolve strict mypy typing annotations",
                repo_path="$SELF",
                base_commit="HEAD",
                category="type_fix",
                complexity="small",
                language="python",
                prompt=(
                    "Resolve mypy --strict errors using explicit annotations and typed "
                    "collections without adding bare type ignores."
                ),
                verify_commands=[["mypy", "--strict", "app"]],
                expected_touched_globs=["backend/app/**"],
                forbidden_globs=["backend/pyproject.toml"],
            ),
            BenchmarkTask(
                task_id="test_add_edge_cases",
                title="Add deterministic edge-case unit tests",
                repo_path="$SELF",
                base_commit="HEAD",
                category="test_add",
                complexity="small",
                language="python",
                prompt=(
                    "Add offline deterministic unit tests covering empty inputs, boundary "
                    "conditions, and failure paths without modifying production code."
                ),
                verify_commands=[["pytest", "-q"]],
                expected_touched_globs=["backend/tests/**"],
                forbidden_globs=["backend/app/**"],
            ),
        ],
    )


def _cmd_init_suite(args: argparse.Namespace) -> int:
    out_path = Path(args.out)
    suite = build_starter_suite(suite_id=str(args.suite_id))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(suite.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    sys.stdout.write(f"Wrote starter suite ({len(suite.tasks)} tasks) to {out_path}\n")
    return 0


def _cmd_import_baseline(args: argparse.Namespace) -> int:
    src = Path(args.input)
    out = Path(args.out)
    artifact = load_run_artifact(
        src,
        suite_id_override=str(args.suite_id),
        runner_name_override=str(args.runner_name),
    )
    write_run_artifact(artifact, out)
    sys.stdout.write(
        f"Imported {len(artifact.results)} task result(s) for runner "
        f"'{artifact.runner_name}' into {out}\n"
    )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    suite = load_suite(Path(args.suite))
    workspace_root = Path(args.workspace_root).resolve() if args.workspace_root else Path.cwd()
    model_id = str(args.model_id)
    executor_kind = str(args.executor)

    executor: TaskExecutor
    if executor_kind == "noop":
        executor = NoopExecutor(model_id=model_id)
    elif executor_kind == "command":
        raw_cmd = str(args.command_json or "").strip()
        if not raw_cmd:
            raise ValidationFailure("--command-json is required when --executor=command")
        try:
            parsed: object = json.loads(raw_cmd)
        except json.JSONDecodeError as exc:
            raise ValidationFailure(f"Invalid --command-json: {exc}") from exc
        if not isinstance(parsed, list) or not parsed or not all(isinstance(x, str) for x in parsed):
            raise ValidationFailure("--command-json must be a non-empty JSON array of strings")
        executor = SubprocessTaskExecutor(parsed, model_id=model_id)
    else:
        raise ValidationFailure(f"Unsupported executor: {executor_kind}")

    runner = BenchmarkRunner(workspace_root=workspace_root)
    artifact = asyncio.run(runner.run_suite(suite, executor, runner_name=str(args.runner_name)))
    out_path = Path(args.out)
    write_run_artifact(artifact, out_path)
    sys.stdout.write(
        f"Completed suite '{artifact.suite_id}' ({artifact.summary.accepted_tasks}/"
        f"{artifact.summary.total_tasks} accepted) -> {out_path}\n"
    )
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    suite_override = str(args.suite_id)
    base_artifact = load_run_artifact(Path(args.baseline), suite_id_override=suite_override)
    cand_artifact = load_run_artifact(Path(args.candidate), suite_id_override=suite_override)

    report = compare_runs(
        base_artifact.summary,
        cand_artifact.summary,
        base_artifact.results,
        cand_artifact.results,
        max_acceptance_drop_pp=float(args.max_acceptance_drop_pp),
        min_cpac_improvement_pct=float(args.min_cpac_improvement_pct),
    )

    out_md = Path(args.out_md) if args.out_md else None
    out_json = Path(args.out_json) if args.out_json else None
    markdown = write_comparison_outputs(report, out_md=out_md, out_json=out_json)
    sys.stdout.write(markdown)

    if args.strict and report.verdict != "KEEP":
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for python -m app.benchmark.cli."""
    parser = argparse.ArgumentParser(
        prog="app.benchmark.cli",
        description="CPAC benchmark harness CLI for gladron_core.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-suite", help="Generate a starter benchmark suite JSON.")
    p_init.add_argument("--out", required=True, help="Output JSON path.")
    p_init.add_argument(
        "--suite-id",
        default="gladron-starter-suite",
        help="Suite identifier slug.",
    )
    p_init.set_defaults(func=_cmd_init_suite)

    p_imp = sub.add_parser(
        "import-baseline",
        help="Validate and normalize an external baseline run JSON.",
    )
    p_imp.add_argument("--input", required=True, help="Source external results JSON.")
    p_imp.add_argument("--out", required=True, help="Normalized output JSON path.")
    p_imp.add_argument("--suite-id", default="", help="Optional suite_id override.")
    p_imp.add_argument("--runner-name", default="", help="Optional runner_name override.")
    p_imp.set_defaults(func=_cmd_import_baseline)

    p_run = sub.add_parser(
        "run",
        help="Execute a benchmark suite in isolated detached git worktrees.",
    )
    p_run.add_argument("--suite", required=True, help="Input benchmark suite JSON path.")
    p_run.add_argument("--out", required=True, help="Output run artifact JSON path.")
    p_run.add_argument("--runner-name", default="gladron-v5", help="Runner identifier.")
    p_run.add_argument(
        "--executor",
        choices=("noop", "command"),
        default="noop",
        help="Task executor adapter to invoke.",
    )
    p_run.add_argument(
        "--command-json",
        default="",
        help="JSON argv array used when --executor=command.",
    )
    p_run.add_argument("--model-id", default="noop", help="Model identifier recorded in results.")
    p_run.add_argument(
        "--workspace-root",
        default="",
        help="Workspace root for resolving '$SELF' repo_path (defaults to CWD).",
    )
    p_run.set_defaults(func=_cmd_run)

    p_cmp = sub.add_parser(
        "compare",
        help="Compare baseline and candidate results and enforce KEEP/REJECT gate.",
    )
    p_cmp.add_argument("--baseline", required=True, help="Baseline results JSON path.")
    p_cmp.add_argument("--candidate", required=True, help="Candidate results JSON path.")
    p_cmp.add_argument("--suite-id", default="", help="Optional suite_id override.")
    p_cmp.add_argument("--out-md", default="", help="Optional Markdown report output path.")
    p_cmp.add_argument("--out-json", default="", help="Optional JSON report output path.")
    p_cmp.add_argument(
        "--max-acceptance-drop-pp",
        type=float,
        default=0.0,
        help="Maximum allowed acceptance rate drop in percentage points (default 0.0).",
    )
    p_cmp.add_argument(
        "--min-cpac-improvement-pct",
        type=float,
        default=0.0,
        help="Minimum required CPAC reduction percentage (default 0.0).",
    )
    p_cmp.add_argument(
        "--strict",
        action="store_true",
        help="Exit with status 2 if verdict is not KEEP.",
    )
    p_cmp.set_defaults(func=_cmd_compare)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        handler = args.func
        return int(handler(args))
    except GladronError as exc:
        sys.stderr.write(f"ERROR [{exc.code}]: {exc.message}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
