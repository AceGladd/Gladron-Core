"""Pydantic v2 frozen schemas for the CPAC benchmark harness and comparator."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from app.core.errors import GladronError
from app.core.types import FrozenModel

TaskCategory = Literal[
    "bugfix",
    "feature",
    "refactor",
    "test_add",
    "type_fix",
    "security_fix",
    "build_module",
]

TaskComplexity = Literal["small", "medium", "large"]

ComparisonVerdict = Literal["KEEP", "REJECT", "INCONCLUSIVE"]


class BenchmarkError(GladronError):
    """Raised when benchmark harness setup, execution, or artifact loading fails."""

    code = "BENCHMARK_ERROR"


class BenchmarkTask(FrozenModel):
    """Single deterministic benchmark task specification."""

    task_id: str = Field(pattern=r"^[a-z0-9_-]{3,64}$")
    title: str = Field(min_length=1, max_length=200)
    repo_path: str = Field(min_length=1)
    base_commit: str = Field(min_length=1)
    category: TaskCategory
    complexity: TaskComplexity
    language: str = Field(min_length=1, max_length=64)
    prompt: str = Field(min_length=1)
    verify_commands: list[list[str]] = Field(min_length=1)
    expected_touched_globs: list[str] = Field(default_factory=list)
    forbidden_globs: list[str] = Field(default_factory=list)
    timeout_s: float = Field(default=300.0, gt=0.0, le=3600.0)

    @field_validator("title", "prompt", "repo_path", "base_commit", "language")
    @classmethod
    def _validate_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Field must not be blank or whitespace-only")
        return value

    @field_validator("verify_commands")
    @classmethod
    def _validate_verify_commands(cls, commands: list[list[str]]) -> list[list[str]]:
        for idx, argv in enumerate(commands):
            if not argv:
                raise ValueError(f"verify_commands[{idx}] must be a non-empty argv list")
            for arg_idx, arg in enumerate(argv):
                if not arg or not arg.strip():
                    raise ValueError(f"verify_commands[{idx}][{arg_idx}] must not be blank")
                if "\x00" in arg:
                    raise ValueError(f"verify_commands[{idx}][{arg_idx}] must not contain null bytes")
        return commands


class BenchmarkSuite(FrozenModel):
    """Collection of benchmark tasks executed together as one suite."""

    suite_id: str = Field(pattern=r"^[a-z0-9_-]{3,64}$")
    description: str = ""
    tasks: list[BenchmarkTask] = Field(min_length=1)

    @field_validator("tasks")
    @classmethod
    def _validate_unique_task_ids(cls, tasks: list[BenchmarkTask]) -> list[BenchmarkTask]:
        seen: set[str] = set()
        for task in tasks:
            if task.task_id in seen:
                raise ValueError(f"Duplicate task_id in suite: {task.task_id}")
            seen.add(task.task_id)
        return tasks


class TokenBreakdown(FrozenModel):
    """Cache-aware token accounting for one task or an entire suite."""

    tokens_in: int = Field(default=0, ge=0)
    tokens_cache_read: int = Field(default=0, ge=0)
    tokens_cache_write: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)

    @property
    def total_input_tokens(self) -> int:
        """Total input tokens across uncached, cache-read, and cache-write buckets."""
        return self.tokens_in + self.tokens_cache_read + self.tokens_cache_write

    @property
    def cache_hit_ratio(self) -> float:
        """Fraction of total input tokens served from prompt cache."""
        total_in = self.total_input_tokens
        if total_in <= 0:
            return 0.0
        return self.tokens_cache_read / total_in


class ModelPricing(FrozenModel):
    """USD pricing per 1,000,000 tokens for a specific model."""

    model_id: str = Field(min_length=1)
    input_per_mtok_usd: float = Field(ge=0.0)
    cache_read_per_mtok_usd: float = Field(ge=0.0)
    cache_write_per_mtok_usd: float = Field(ge=0.0)
    output_per_mtok_usd: float = Field(ge=0.0)


class ExecutionTrace(FrozenModel):
    """Telemetry returned by a pluggable TaskExecutor after running a task."""

    model_id: str = Field(min_length=1)
    tokens: TokenBreakdown = Field(default_factory=TokenBreakdown)
    attempts: int = Field(default=1, ge=1)
    patch_apply_failures: int = Field(default=0, ge=0)
    missing_context_retries: int = Field(default=0, ge=0)
    human_interventions: int = Field(default=0, ge=0)
    net_cost_usd: float | None = Field(default=None, ge=0.0)
    error: str | None = None


class TaskRunResult(FrozenModel):
    """Verified outcome and full cost/quality telemetry for one task execution."""

    task_id: str = Field(pattern=r"^[a-z0-9_-]{3,64}$")
    runner_name: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    accepted: bool
    first_pass_accepted: bool
    attempts: int = Field(ge=1)
    patch_apply_failures: int = Field(default=0, ge=0)
    missing_context_retries: int = Field(default=0, ge=0)
    human_interventions: int = Field(default=0, ge=0)
    wall_clock_s: float = Field(ge=0.0)
    tokens: TokenBreakdown
    net_cost_usd: float = Field(ge=0.0)
    diff_lines_added: int = Field(default=0, ge=0)
    diff_lines_removed: int = Field(default=0, ge=0)
    files_touched: list[str] = Field(default_factory=list)
    failure_reason: str | None = None
    executed_at_utc: str = Field(min_length=1)


class SuiteSummary(FrozenModel):
    """Aggregated CPAC, quality, latency, and cache metrics across a suite run."""

    runner_name: str = Field(min_length=1)
    suite_id: str = Field(min_length=1)
    total_tasks: int = Field(ge=0)
    accepted_tasks: int = Field(ge=0)
    acceptance_rate: float = Field(ge=0.0, le=1.0)
    first_pass_rate: float = Field(ge=0.0, le=1.0)
    total_cost_usd: float = Field(ge=0.0)
    cpac_usd: float | None = Field(default=None, ge=0.0)
    median_wall_clock_s: float = Field(ge=0.0)
    p95_wall_clock_s: float = Field(ge=0.0)
    mean_attempts: float = Field(ge=0.0)
    aggregate_cache_hit_ratio: float = Field(ge=0.0, le=1.0)
    total_human_interventions: int = Field(ge=0)
    total_tokens: TokenBreakdown


class ComparisonReport(FrozenModel):
    """Baseline vs candidate comparison with regression-gate verdict."""

    baseline: SuiteSummary
    candidate: SuiteSummary
    cpac_delta_pct: float | None
    acceptance_delta_pp: float
    cache_hit_delta_pp: float
    verdict: ComparisonVerdict
    reasons: list[str]
    per_task_deltas: list[dict[str, object]]


class BenchmarkRunArtifact(FrozenModel):
    """Serializable run artifact storing suite summary and individual task results."""

    suite_id: str = Field(min_length=1)
    runner_name: str = Field(min_length=1)
    generated_at_utc: str = Field(min_length=1)
    summary: SuiteSummary
    results: list[TaskRunResult]
