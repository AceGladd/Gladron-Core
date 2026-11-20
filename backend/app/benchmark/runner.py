"""Isolated git worktree benchmark runner, external baseline importer, and Markdown reporter."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Final, Protocol

from pydantic import ValidationError

from app.benchmark.metrics import compute_net_cost_usd, summarize_suite
from app.benchmark.schema import (
    BenchmarkError,
    BenchmarkRunArtifact,
    BenchmarkSuite,
    BenchmarkTask,
    ComparisonReport,
    ExecutionTrace,
    ModelPricing,
    TaskRunResult,
    TokenBreakdown,
)
from app.core.errors import ExecError, GladronError, ValidationFailure
from app.core.redactor import get_redactor
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, ExecResult, safe_run, safe_run_async
from app.git.repo import validate_ref

_GIT_TIMEOUT_S: Final[float] = 30.0
_CLEANUP_RETRIES: Final[int] = 5
_CLEANUP_DELAY_S: Final[float] = 0.15
_MAX_UNTRACKED_COUNT_BYTES: Final[int] = 2 * 1024 * 1024

BENCHMARK_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "HOME",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


class TaskExecutor(Protocol):
    """Pluggable adapter that executes a benchmark task inside an isolated git worktree."""

    async def execute(self, task: BenchmarkTask, worktree_dir: Path) -> ExecutionTrace:
        """Execute the task in worktree_dir and return execution telemetry."""
        ...


class NoopExecutor:
    """Executor that makes no changes in the worktree (useful for baseline verification checks)."""

    def __init__(self, *, model_id: str = "noop") -> None:
        self.model_id: str = model_id

    async def execute(self, task: BenchmarkTask, worktree_dir: Path) -> ExecutionTrace:
        """Leave worktree untouched and report zero token usage."""
        _ = (task, worktree_dir)
        return ExecutionTrace(model_id=self.model_id, attempts=1, tokens=TokenBreakdown())


class SubprocessTaskExecutor:
    """Executor that runs an external CLI argv command inside the isolated worktree."""

    def __init__(self, argv: Sequence[str], *, model_id: str = "external-cli") -> None:
        if not argv:
            raise ValidationFailure("SubprocessTaskExecutor argv must be non-empty")
        self._argv: tuple[str, ...] = tuple(argv)
        self.model_id: str = model_id

    async def execute(self, task: BenchmarkTask, worktree_dir: Path) -> ExecutionTrace:
        """Invoke the configured CLI command in worktree_dir with task metadata env vars."""
        res = await safe_run_async(
            self._argv,
            cwd=worktree_dir,
            timeout_s=task.timeout_s,
            env_allowlist=BENCHMARK_ENV_ALLOWLIST,
            extra_env={
                "GLADRON_TASK_ID": task.task_id,
                "GLADRON_TASK_PROMPT": task.prompt,
            },
        )
        if res.timed_out:
            return ExecutionTrace(
                model_id=self.model_id,
                attempts=1,
                error=f"Executor command timed out after {task.timeout_s:.1f}s",
            )
        if res.returncode != 0:
            snippet = _truncate_snippet(res.stderr or res.stdout)
            return ExecutionTrace(
                model_id=self.model_id,
                attempts=1,
                error=f"Executor command exited {res.returncode}: {snippet}",
            )
        return ExecutionTrace(model_id=self.model_id, attempts=1, tokens=TokenBreakdown())


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _truncate_snippet(text: str, max_len: int = 400) -> str:
    redacted = get_redactor().redact(text.strip())
    if len(redacted) <= max_len:
        return redacted
    return redacted[:max_len] + "..."


def _run_git_sync(
    repo_dir: Path,
    args: Sequence[str],
    *,
    timeout_s: float = _GIT_TIMEOUT_S,
) -> ExecResult:
    """Execute git synchronously via safe_run (shell=False, explicit timeout, JobObject)."""
    return safe_run(
        ["git", *args],
        cwd=repo_dir,
        timeout_s=timeout_s,
        env_allowlist=BENCHMARK_ENV_ALLOWLIST,
    )


async def _run_git_async(
    repo_dir: Path,
    args: Sequence[str],
    *,
    timeout_s: float = _GIT_TIMEOUT_S,
) -> ExecResult:
    """Execute git asynchronously via safe_run_async."""
    return await safe_run_async(
        ["git", *args],
        cwd=repo_dir,
        timeout_s=timeout_s,
        env_allowlist=BENCHMARK_ENV_ALLOWLIST,
    )


def _make_tree_writable(root: Path) -> None:
    """Clear read-only attributes on Windows so shutil.rmtree can remove .git metadata."""
    with contextlib.suppress(OSError):
        root.chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    for current, dirs, files in os.walk(root):
        base = Path(current)
        for dname in dirs:
            with contextlib.suppress(OSError):
                (base / dname).chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        for fname in files:
            with contextlib.suppress(OSError):
                (base / fname).chmod(stat.S_IWRITE | stat.S_IREAD)


def _force_remove_tree(
    path: Path,
    *,
    retries: int = _CLEANUP_RETRIES,
    delay_s: float = _CLEANUP_DELAY_S,
) -> None:
    """Windows-safe directory removal with retry backoff and read-only bit clearing."""
    if not path.exists():
        return
    for attempt in range(max(1, retries)):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            _make_tree_writable(path)
            if attempt + 1 < retries:
                time.sleep(delay_s * (attempt + 1))


def _cleanup_worktree_sync(
    repo_dir: Path,
    worktree_dir: Path,
    staging_root: Path,
    *,
    worktree_created: bool,
) -> None:
    """Remove detached git worktree and staging parent directory with Windows lock retries."""
    if worktree_created:
        for attempt in range(_CLEANUP_RETRIES):
            try:
                res = _run_git_sync(repo_dir, ["worktree", "remove", "--force", str(worktree_dir)])
                if res.returncode == 0 or not worktree_dir.exists():
                    break
            except (ExecError, ValidationFailure, OSError):
                _make_tree_writable(worktree_dir)
            if attempt + 1 < _CLEANUP_RETRIES:
                time.sleep(_CLEANUP_DELAY_S * (attempt + 1))
        with contextlib.suppress(ExecError, ValidationFailure, OSError):
            _run_git_sync(repo_dir, ["worktree", "prune"])
    _force_remove_tree(staging_root)


def _resolve_repo_path(raw_repo_path: str, workspace_root: Path) -> Path:
    """Resolve '$SELF', absolute, or relative repo_path to an existing git repository."""
    if raw_repo_path == "$SELF":
        resolved = workspace_root.resolve()
    else:
        candidate = Path(raw_repo_path)
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (workspace_root / candidate).resolve()
        )
    if not resolved.is_dir():
        raise BenchmarkError(f"Benchmark repository directory not found: {resolved}")
    git_marker = resolved / ".git"
    if not (git_marker.is_dir() or git_marker.is_file()):
        raise BenchmarkError(f"Directory is not a git repository: {resolved}")
    return resolved


def _strip_git_quotes(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1]
    return cleaned.replace("\\", "/")


def _count_text_lines(file_path: Path) -> int:
    try:
        if not file_path.is_file() or file_path.stat().st_size > _MAX_UNTRACKED_COUNT_BYTES:
            return 0
        raw = file_path.read_bytes()
        if b"\x00" in raw:
            return 0
        text = raw.decode("utf-8", errors="replace")
        return len(text.splitlines())
    except OSError:
        return 0


async def _collect_git_diff_stats(worktree_dir: Path) -> tuple[list[str], int, int]:
    """Inspect git status and git diff --numstat inside worktree_dir."""
    status = await _run_git_async(worktree_dir, ["status", "--porcelain=v1", "-uall"])
    touched: set[str] = set()
    untracked: list[str] = []
    for line in status.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        raw_entry = line[3:]
        if " -> " in raw_entry:
            old_path, new_path = raw_entry.split(" -> ", 1)
            norm_old = _strip_git_quotes(old_path)
            norm_new = _strip_git_quotes(new_path)
            if norm_old:
                touched.add(norm_old)
            if norm_new:
                touched.add(norm_new)
        else:
            norm = _strip_git_quotes(raw_entry)
            if norm:
                touched.add(norm)
                if code == "??":
                    untracked.append(norm)

    numstat = await _run_git_async(worktree_dir, ["diff", "--numstat", "HEAD"])
    added = 0
    removed = 0
    for line in numstat.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        if parts[0].isdigit():
            added += int(parts[0])
        if parts[1].isdigit():
            removed += int(parts[1])
        rel = _strip_git_quotes(parts[2])
        if rel:
            touched.add(rel)

    for rel_untracked in untracked:
        added += _count_text_lines(worktree_dir / rel_untracked)

    return sorted(touched), added, removed


def _matches_glob(rel_path: str, pattern: str) -> bool:
    norm_path = rel_path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if not norm_pat:
        return False
    if fnmatch.fnmatchcase(norm_path, norm_pat):
        return True
    if PurePosixPath(norm_path).match(norm_pat):
        return True
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        if norm_path == prefix or norm_path.startswith(f"{prefix}/"):
            return True
    return False


def _find_forbidden_touches(
    files_touched: Sequence[str],
    forbidden_globs: Sequence[str],
) -> list[str]:
    """Return touched file paths that match any pattern in forbidden_globs."""
    violations: list[str] = []
    for rel_path in files_touched:
        for pattern in forbidden_globs:
            if _matches_glob(rel_path, pattern):
                violations.append(f"{rel_path} (matched {pattern})")
                break
    return violations


async def _run_verify_commands(
    worktree_dir: Path,
    commands: Sequence[Sequence[str]],
    timeout_s: float,
) -> tuple[bool, str | None]:
    """Run every verification argv command in worktree_dir with shell=False and explicit timeout."""
    for idx, argv in enumerate(commands):
        try:
            res = await safe_run_async(
                argv,
                cwd=worktree_dir,
                timeout_s=timeout_s,
                env_allowlist=BENCHMARK_ENV_ALLOWLIST,
            )
        except GladronError as exc:
            return False, f"verify_commands[{idx}] failed to execute ({exc.code}): {exc.message}"

        if res.timed_out:
            return False, f"verify_commands[{idx}] timed out after {timeout_s:.1f}s"
        if res.returncode != 0:
            snippet = _truncate_snippet(res.stderr or res.stdout)
            return False, f"verify_commands[{idx}] exited {res.returncode}: {snippet}"
    return True, None


class BenchmarkRunner:
    """Runs benchmark tasks in isolated detached git worktrees and verifies acceptance."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        pricing_by_model: Mapping[str, ModelPricing] | None = None,
        worktree_parent: Path | None = None,
        verify_timeout_s: float | None = None,
    ) -> None:
        self._workspace_root: Path = (workspace_root or Path.cwd()).resolve()
        self._pricing: dict[str, ModelPricing] = dict(pricing_by_model or {})
        self._worktree_parent: Path | None = worktree_parent
        self._verify_timeout_s: float | None = verify_timeout_s

    def _compute_cost(self, trace: ExecutionTrace) -> float:
        if trace.net_cost_usd is not None:
            return round(trace.net_cost_usd, 10)
        pricing = self._pricing.get(trace.model_id)
        if pricing is None:
            return 0.0
        return compute_net_cost_usd(trace.tokens, pricing)

    def _resolve_runner_name(self, executor: TaskExecutor, runner_name: str | None) -> str:
        if runner_name and runner_name.strip():
            return runner_name.strip()
        attr = getattr(executor, "runner_name", None)
        if isinstance(attr, str) and attr.strip():
            return attr.strip()
        return type(executor).__name__

    async def run_task(
        self,
        task: BenchmarkTask,
        executor: TaskExecutor,
        *,
        runner_name: str | None = None,
    ) -> TaskRunResult:
        """Run one task inside a fresh detached git worktree and guarantee cleanup."""
        validate_ref(task.base_commit)
        repo_dir = _resolve_repo_path(task.repo_path, self._workspace_root)
        effective_runner = self._resolve_runner_name(executor, runner_name)

        rev_res = await _run_git_async(repo_dir, ["rev-parse", "--verify", task.base_commit])
        if rev_res.timed_out or rev_res.returncode != 0:
            detail = _truncate_snippet(rev_res.stderr or rev_res.stdout)
            raise BenchmarkError(
                f"Unable to resolve base_commit '{task.base_commit}' for task '{task.task_id}': {detail}"
            )
        resolved_commit = rev_res.stdout.strip()

        base_parent = (
            self._worktree_parent.resolve()
            if self._worktree_parent is not None
            else Path(tempfile.gettempdir())
        )
        base_parent.mkdir(parents=True, exist_ok=True)
        staging_root = Path(
            tempfile.mkdtemp(prefix=f"gladron_bench_{task.task_id}_", dir=str(base_parent))
        )
        worktree_dir = staging_root / "wt"

        started = time.monotonic()
        executed_at = _utc_now_iso()
        worktree_created = False

        try:
            add_res = await _run_git_async(
                repo_dir,
                ["worktree", "add", "--detach", str(worktree_dir), resolved_commit],
            )
            if add_res.timed_out or add_res.returncode != 0:
                detail = _truncate_snippet(add_res.stderr or add_res.stdout)
                raise BenchmarkError(
                    f"Failed to create detached worktree for '{task.task_id}': {detail}"
                )
            worktree_created = True

            try:
                trace = await asyncio.wait_for(
                    executor.execute(task, worktree_dir),
                    timeout=task.timeout_s,
                )
            except TimeoutError:
                elapsed = round(time.monotonic() - started, 6)
                return TaskRunResult(
                    task_id=task.task_id,
                    runner_name=effective_runner,
                    model_id="unknown",
                    accepted=False,
                    first_pass_accepted=False,
                    attempts=1,
                    wall_clock_s=elapsed,
                    tokens=TokenBreakdown(),
                    net_cost_usd=0.0,
                    failure_reason=f"Executor timed out after {task.timeout_s:.1f}s",
                    executed_at_utc=executed_at,
                )
            except GladronError as exc:
                elapsed = round(time.monotonic() - started, 6)
                return TaskRunResult(
                    task_id=task.task_id,
                    runner_name=effective_runner,
                    model_id="unknown",
                    accepted=False,
                    first_pass_accepted=False,
                    attempts=1,
                    wall_clock_s=elapsed,
                    tokens=TokenBreakdown(),
                    net_cost_usd=0.0,
                    failure_reason=f"Executor failed ({exc.code}): {_truncate_snippet(exc.message)}",
                    executed_at_utc=executed_at,
                )

            files_touched, added, removed = await _collect_git_diff_stats(worktree_dir)
            forbidden_hits = _find_forbidden_touches(files_touched, task.forbidden_globs)

            failure_reason: str | None
            if trace.error:
                accepted = False
                failure_reason = _truncate_snippet(trace.error)
            elif forbidden_hits:
                accepted = False
                failure_reason = "Forbidden file(s) modified: " + ", ".join(forbidden_hits)
            else:
                v_timeout = (
                    min(task.timeout_s, self._verify_timeout_s)
                    if self._verify_timeout_s is not None
                    else task.timeout_s
                )
                verify_ok, verify_err = await _run_verify_commands(
                    worktree_dir,
                    task.verify_commands,
                    v_timeout,
                )
                accepted = verify_ok
                failure_reason = verify_err

            elapsed = round(time.monotonic() - started, 6)
            net_cost = self._compute_cost(trace)

            return TaskRunResult(
                task_id=task.task_id,
                runner_name=effective_runner,
                model_id=trace.model_id,
                accepted=accepted,
                first_pass_accepted=accepted and trace.attempts == 1,
                attempts=trace.attempts,
                patch_apply_failures=trace.patch_apply_failures,
                missing_context_retries=trace.missing_context_retries,
                human_interventions=trace.human_interventions,
                wall_clock_s=elapsed,
                tokens=trace.tokens,
                net_cost_usd=net_cost,
                diff_lines_added=added,
                diff_lines_removed=removed,
                files_touched=files_touched,
                failure_reason=failure_reason,
                executed_at_utc=executed_at,
            )
        finally:
            await asyncio.to_thread(
                _cleanup_worktree_sync,
                repo_dir,
                worktree_dir,
                staging_root,
                worktree_created=worktree_created,
            )

    async def run_suite(
        self,
        suite: BenchmarkSuite,
        executor: TaskExecutor,
        *,
        runner_name: str | None = None,
    ) -> BenchmarkRunArtifact:
        """Execute every task in suite sequentially and return a complete BenchmarkRunArtifact."""
        effective_runner = self._resolve_runner_name(executor, runner_name)
        results: list[TaskRunResult] = []
        for task in suite.tasks:
            result = await self.run_task(task, executor, runner_name=effective_runner)
            results.append(result)
        summary = summarize_suite(suite.suite_id, effective_runner, results)
        return BenchmarkRunArtifact(
            suite_id=suite.suite_id,
            runner_name=effective_runner,
            generated_at_utc=_utc_now_iso(),
            summary=summary,
            results=results,
        )


def load_suite(path: Path) -> BenchmarkSuite:
    """Load and validate a BenchmarkSuite JSON manifest from disk."""
    if not path.is_file():
        raise ValidationFailure(f"Benchmark suite file not found: {path}")
    raw = path.read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
        return BenchmarkSuite.model_validate(payload)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ValidationFailure(f"Invalid benchmark suite manifest {path}: {exc}") from exc


def write_run_artifact(artifact: BenchmarkRunArtifact, path: Path) -> None:
    """Write a BenchmarkRunArtifact as deterministic UTF-8 JSON with LF newlines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(artifact.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def write_results(
    path: Path,
    *,
    suite_id: str,
    runner_name: str,
    results: Sequence[TaskRunResult],
) -> BenchmarkRunArtifact:
    """Summarize and write TaskRunResult records as a BenchmarkRunArtifact JSON file."""
    summary = summarize_suite(suite_id, runner_name, results)
    artifact = BenchmarkRunArtifact(
        suite_id=suite_id,
        runner_name=runner_name,
        generated_at_utc=_utc_now_iso(),
        summary=summary,
        results=list(results),
    )
    write_run_artifact(artifact, path)
    return artifact


def _parse_external_payload(path: Path) -> tuple[str, str, list[TaskRunResult]]:
    if not path.is_file():
        raise ValidationFailure(f"Baseline results file not found: {path}")
    raw = path.read_text(encoding="utf-8")
    try:
        payload: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationFailure(f"Invalid JSON in {path}: {exc}") from exc

    suite_id = path.stem or "external-suite"
    top_runner = ""
    raw_items: list[object]

    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict) and isinstance(payload.get("results"), list):
        raw_items = payload["results"]
        raw_suite = payload.get("suite_id")
        if isinstance(raw_suite, str) and raw_suite.strip():
            suite_id = raw_suite.strip()
        raw_runner = payload.get("runner_name")
        if isinstance(raw_runner, str) and raw_runner.strip():
            top_runner = raw_runner.strip()
    else:
        raise ValidationFailure(f"Expected JSON list or object with 'results' array in {path}")

    results: list[TaskRunResult] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValidationFailure(f"Entry {idx} in {path} must be a JSON object")
        normalized: dict[str, object] = dict(item)
        if "runner_name" not in normalized and top_runner:
            normalized["runner_name"] = top_runner
        if "first_pass_accepted" not in normalized and "accepted" in normalized:
            attempts_val = normalized.get("attempts", 1)
            normalized["first_pass_accepted"] = bool(normalized["accepted"]) and attempts_val == 1
        try:
            results.append(TaskRunResult.model_validate(normalized))
        except ValidationError as exc:
            raise ValidationFailure(
                f"Invalid TaskRunResult at index {idx} in {path}: {exc}"
            ) from exc

    runner_name = top_runner or (results[0].runner_name if results else "external-baseline")
    return suite_id, runner_name, results


def import_external_baseline(path: Path) -> list[TaskRunResult]:
    """Validate and import external baseline run logs into TaskRunResult records."""
    _, _, results = _parse_external_payload(path)
    return results


import_external_run = import_external_baseline


def load_run_artifact(
    path: Path,
    *,
    suite_id_override: str | None = None,
    runner_name_override: str | None = None,
) -> BenchmarkRunArtifact:
    """Load a saved or external run JSON file and return a full BenchmarkRunArtifact."""
    suite_id, runner_name, results = _parse_external_payload(path)
    effective_suite = (
        suite_id_override.strip()
        if suite_id_override and suite_id_override.strip()
        else suite_id
    )
    effective_runner = (
        runner_name_override.strip()
        if runner_name_override and runner_name_override.strip()
        else runner_name
    )
    summary = summarize_suite(effective_suite, effective_runner, results)
    return BenchmarkRunArtifact(
        suite_id=effective_suite,
        runner_name=effective_runner,
        generated_at_utc=_utc_now_iso(),
        summary=summary,
        results=results,
    )


def _fmt_usd(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"${value:.4f}"


def _fmt_signed_usd(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value:+.4f}"


def _fmt_pct(value: float) -> str:
    return f"{value * 100.0:.1f}%"


def _fmt_delta_pct(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value:+.2f}%"


def _as_opt_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _as_opt_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    return float(value) if isinstance(value, int | float) else None


def _as_opt_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def render_comparison_markdown(report: ComparisonReport) -> str:
    """Render a deterministic GitHub-Flavored Markdown comparison report."""
    b = report.baseline
    c = report.candidate

    lines: list[str] = [
        f"# CPAC Benchmark Comparison — `{b.suite_id}`",
        "",
        f"**Verdict:** `{report.verdict}`",
        "",
        "## Gate Reasons",
    ]
    lines.extend(f"- {reason}" for reason in report.reasons)

    first_pass_delta_pp = (c.first_pass_rate - b.first_pass_rate) * 100.0
    total_cost_delta = c.total_cost_usd - b.total_cost_usd

    lines.extend(
        [
            "",
            "## Suite Summary",
            "",
            f"| Metric | Baseline (`{b.runner_name}`) | Candidate (`{c.runner_name}`) | Delta |",
            "| --- | ---: | ---: | ---: |",
            (
                f"| **CPAC (USD / accepted)** | {_fmt_usd(b.cpac_usd)} "
                f"| {_fmt_usd(c.cpac_usd)} | {_fmt_delta_pct(report.cpac_delta_pct)} |"
            ),
            (
                f"| **Acceptance Rate** | {_fmt_pct(b.acceptance_rate)} "
                f"({b.accepted_tasks}/{b.total_tasks}) | {_fmt_pct(c.acceptance_rate)} "
                f"({c.accepted_tasks}/{c.total_tasks}) | {report.acceptance_delta_pp:+.2f} pp |"
            ),
            (
                f"| **First-Pass Rate** | {_fmt_pct(b.first_pass_rate)} "
                f"| {_fmt_pct(c.first_pass_rate)} | {first_pass_delta_pp:+.2f} pp |"
            ),
            (
                f"| **Aggregate Cache Hit Ratio** | {_fmt_pct(b.aggregate_cache_hit_ratio)} "
                f"| {_fmt_pct(c.aggregate_cache_hit_ratio)} | {report.cache_hit_delta_pp:+.2f} pp |"
            ),
            (
                f"| **Total Net Cost (USD)** | {_fmt_usd(b.total_cost_usd)} "
                f"| {_fmt_usd(c.total_cost_usd)} | {_fmt_signed_usd(total_cost_delta)} |"
            ),
            (
                f"| **Mean Attempts** | {b.mean_attempts:.2f} "
                f"| {c.mean_attempts:.2f} | {c.mean_attempts - b.mean_attempts:+.2f} |"
            ),
            (
                f"| **Median / P95 Wall Clock** | {b.median_wall_clock_s:.2f}s / "
                f"{b.p95_wall_clock_s:.2f}s | {c.median_wall_clock_s:.2f}s / "
                f"{c.p95_wall_clock_s:.2f}s | {c.median_wall_clock_s - b.median_wall_clock_s:+.2f}s |"
            ),
            (
                f"| **Human Interventions** | {b.total_human_interventions} "
                f"| {c.total_human_interventions} "
                f"| {c.total_human_interventions - b.total_human_interventions:+d} |"
            ),
            (
                f"| **Total Tokens (in / cache-r / cache-w / out)** | "
                f"{b.total_tokens.tokens_in} / {b.total_tokens.tokens_cache_read} / "
                f"{b.total_tokens.tokens_cache_write} / {b.total_tokens.tokens_out} | "
                f"{c.total_tokens.tokens_in} / {c.total_tokens.tokens_cache_read} / "
                f"{c.total_tokens.tokens_cache_write} / {c.total_tokens.tokens_out} | - |"
            ),
            "",
            "## Per-Task Deltas",
            "",
            "| Task ID | Base | Cand | Change | Base USD | Cand USD | Cost Delta (USD) | Attempts (B/C) |",
            "| --- | :---: | :---: | :---: | ---: | ---: | ---: | :---: |",
        ]
    )

    for row in report.per_task_deltas:
        task_id = str(row.get("task_id", ""))
        base_acc = _as_opt_bool(row.get("baseline_accepted"))
        cand_acc = _as_opt_bool(row.get("candidate_accepted"))
        base_ok = "PASS" if base_acc is True else ("FAIL" if base_acc is False else "-")
        cand_ok = "PASS" if cand_acc is True else ("FAIL" if cand_acc is False else "-")
        change = str(row.get("status_change", "unchanged"))
        base_cost = _as_opt_float(row.get("baseline_cost_usd"))
        cand_cost = _as_opt_float(row.get("candidate_cost_usd"))
        cost_delta = _as_opt_float(row.get("cost_delta_usd"))
        att_b = _as_opt_int(row.get("baseline_attempts"))
        att_c = _as_opt_int(row.get("candidate_attempts"))
        att_b_str = str(att_b) if att_b is not None else "-"
        att_c_str = str(att_c) if att_c is not None else "-"
        lines.append(
            f"| `{task_id}` | {base_ok} | {cand_ok} | {change} "
            f"| {_fmt_usd(base_cost)} | {_fmt_usd(cand_cost)} "
            f"| {_fmt_signed_usd(cost_delta)} | {att_b_str} / {att_c_str} |"
        )

    return "\n".join(lines) + "\n"


def write_comparison_outputs(
    report: ComparisonReport,
    *,
    out_md: Path | None = None,
    out_json: Path | None = None,
) -> str:
    """Render Markdown comparison report and optionally persist Markdown and JSON files."""
    markdown = render_comparison_markdown(report)
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(markdown, encoding="utf-8", newline="\n")
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(
            json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    return markdown
