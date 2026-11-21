"""Offline deterministic Zone-A Replay A/B Benchmark Harness (V7-P1)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from app.core.safe_exec import safe_run
from app.core.task_economics import ZoneAVariant
from app.core.types import FrozenModel
from app.llm.types import LLMMessage
from app.memory.brain_store import BrainStore
from app.memory.context_builder import BatchCompactionPolicy, estimate_tokens

__all__ = [
    "ABTrialResult",
    "ReplayCase",
    "VariantABMetrics",
    "ZoneAABReport",
    "extract_git_replay_cases",
    "run_zone_a_ab_benchmark",
]


class ReplayCase(FrozenModel):
    """Historical git commit converted into a reproducible replay benchmark case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    commit_sha: str
    base_sha: str
    query: str
    expected_files: list[str] = Field(default_factory=list)


class ABTrialResult(FrozenModel):
    """Result of running a single ReplayCase under one Zone-A variant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    prompt_tokens: int = Field(ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    cache_hit_ratio: float = Field(default=0.0, ge=0.0, le=1.0)


class VariantABMetrics(FrozenModel):
    """Aggregated A/B replay metrics for one Zone-A variant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    variant: ZoneAVariant
    cases: int = 0
    passed: int = 0
    green_rate: float = 0.0
    avg_prompt_tokens: float = 0.0
    avg_cost_per_green_usd: float = 0.0
    avg_cache_hit_ratio: float = 0.0


class ZoneAABReport(FrozenModel):
    """Comparison report across full, minimal, and no Zone-A prompt variants."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_count: int
    variants: list[VariantABMetrics] = Field(default_factory=list)
    recommendation: Literal["keep_minimal", "keep_full", "drop_zone_a"]


def extract_git_replay_cases(
    repo_root: Path,
    *,
    limit: int = 30,
    max_files_per_commit: int = 12,
) -> list[ReplayCase]:
    """Mine non-merge historical git commits into deterministic ReplayCases."""
    if not (repo_root / ".git").exists():
        return []
    res = safe_run(
        [
            "git",
            "log",
            "--no-merges",
            f"-n{max(limit * 3, 60)}",
            "--pretty=format:===COMMIT===%H|%P|%s",
            "--name-only",
        ],
        cwd=repo_root,
        timeout_s=20.0,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []

    cases: list[ReplayCase] = []
    cur_sha = ""
    cur_parent = ""
    cur_subj = ""
    cur_files: list[str] = []

    def _flush() -> None:
        if not cur_sha or not cur_parent or len(cur_subj.strip()) < 8:
            return
        code_files = [
            f.replace("\\", "/")
            for f in cur_files
            if f.strip()
            and not f.startswith((".gladron", "graphify-out/"))
            and "." in Path(f).name
        ]
        if 1 <= len(code_files) <= max_files_per_commit:
            cases.append(
                ReplayCase(
                    commit_sha=cur_sha,
                    base_sha=cur_parent.split()[0],
                    query=cur_subj.strip(),
                    expected_files=code_files,
                )
            )

    for raw in res.stdout.splitlines():
        line = raw.strip()
        if line.startswith("===COMMIT==="):
            _flush()
            if len(cases) >= limit:
                break
            parts = line[len("===COMMIT===") :].split("|", 2)
            cur_sha = parts[0] if len(parts) > 0 else ""
            cur_parent = parts[1] if len(parts) > 1 else ""
            cur_subj = parts[2] if len(parts) > 2 else ""
            cur_files = []
        elif line:
            cur_files.append(line)

    if len(cases) < limit:
        _flush()
    return cases[:limit]


def run_zone_a_ab_benchmark(
    repo_root: Path,
    brain: BrainStore,
    cases: Sequence[ReplayCase],
    *,
    prompt_compiler: Callable[
        [Path, BrainStore, str, ZoneAVariant, BatchCompactionPolicy],
        list[LLMMessage],
    ],
    evaluator: Callable[[ReplayCase, ZoneAVariant, list[LLMMessage]], ABTrialResult],
) -> ZoneAABReport:
    """Execute 3-way Zone-A A/B replay (minimal vs full vs none) and recommend best policy."""
    policy = BatchCompactionPolicy(trigger_tokens=12_000, target_tokens=4_000, keep_recent_turns=4)
    metrics_list: list[VariantABMetrics] = []
    by_var: dict[ZoneAVariant, VariantABMetrics] = {}

    for variant in ("minimal", "full", "none"):
        v_key: ZoneAVariant = variant
        trials: list[ABTrialResult] = []
        for case in cases:
            msgs = prompt_compiler(repo_root, brain, case.query, v_key, policy)
            trial = evaluator(case, v_key, msgs)
            if trial.prompt_tokens == 0 and msgs:
                trial = trial.model_copy(
                    update={"prompt_tokens": sum(estimate_tokens(m.content) for m in msgs)}
                )
            trials.append(trial)

        n = len(trials)
        passed = sum(1 for t in trials if t.passed)
        green_cost = sum(t.cost_usd for t in trials if t.passed)
        avg_tok = round(sum(t.prompt_tokens for t in trials) / n, 1) if n > 0 else 0.0
        avg_cr = round(sum(t.cache_hit_ratio for t in trials) / n, 4) if n > 0 else 0.0
        vm = VariantABMetrics(
            variant=v_key,
            cases=n,
            passed=passed,
            green_rate=round(passed / n, 4) if n > 0 else 0.0,
            avg_prompt_tokens=avg_tok,
            avg_cost_per_green_usd=round(green_cost / passed, 6) if passed > 0 else 0.0,
            avg_cache_hit_ratio=avg_cr,
        )
        metrics_list.append(vm)
        by_var[v_key] = vm

    m_min = by_var["minimal"]
    m_full = by_var["full"]
    m_none = by_var["none"]

    # Choose the variant maximizing green_rate first, then minimizing avg_prompt_tokens
    if m_none.green_rate >= m_min.green_rate and m_none.green_rate >= m_full.green_rate:
        rec: Literal["keep_minimal", "keep_full", "drop_zone_a"] = "drop_zone_a"
    elif m_full.green_rate > m_min.green_rate + 0.03:
        rec = "keep_full"
    else:
        rec = "keep_minimal"

    return ZoneAABReport(
        case_count=len(cases),
        variants=metrics_list,
        recommendation=rec,
    )
