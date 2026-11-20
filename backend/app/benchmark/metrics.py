"""Deterministic CPAC, cache-adjusted USD pricing, latency percentiles, and regression gate."""

from __future__ import annotations

import math
from collections.abc import Sequence

from app.benchmark.schema import (
    ComparisonReport,
    ComparisonVerdict,
    ModelPricing,
    SuiteSummary,
    TaskRunResult,
    TokenBreakdown,
)
from app.core.errors import ValidationFailure

_ONE_MILLION = 1_000_000.0


def compute_net_cost_usd(tokens: TokenBreakdown, pricing: ModelPricing) -> float:
    """Compute cache-adjusted net USD cost for a TokenBreakdown under ModelPricing."""
    total = (
        (tokens.tokens_in * pricing.input_per_mtok_usd)
        + (tokens.tokens_cache_read * pricing.cache_read_per_mtok_usd)
        + (tokens.tokens_cache_write * pricing.cache_write_per_mtok_usd)
        + (tokens.tokens_out * pricing.output_per_mtok_usd)
    ) / _ONE_MILLION
    return round(total, 10)


def compute_percentile(values: Sequence[float], percentile: float) -> float:
    """Compute deterministic linear-interpolated percentile (0..100)."""
    if not (0.0 <= percentile <= 100.0):
        raise ValidationFailure(f"percentile must be within [0, 100], got {percentile}")
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (percentile / 100.0) * (len(ordered) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[lower]
    weight = rank - lower
    return ordered[lower] + weight * (ordered[upper] - ordered[lower])


def summarize_suite(
    suite_id: str,
    runner_name: str,
    results: Sequence[TaskRunResult],
) -> SuiteSummary:
    """Aggregate per-task results into a deterministic SuiteSummary with CPAC."""
    if not suite_id.strip():
        raise ValidationFailure("suite_id must not be blank")
    if not runner_name.strip():
        raise ValidationFailure("runner_name must not be blank")

    total_tasks = len(results)
    if total_tasks == 0:
        return SuiteSummary(
            runner_name=runner_name,
            suite_id=suite_id,
            total_tasks=0,
            accepted_tasks=0,
            acceptance_rate=0.0,
            first_pass_rate=0.0,
            total_cost_usd=0.0,
            cpac_usd=None,
            median_wall_clock_s=0.0,
            p95_wall_clock_s=0.0,
            mean_attempts=0.0,
            aggregate_cache_hit_ratio=0.0,
            total_human_interventions=0,
            total_tokens=TokenBreakdown(),
        )

    accepted_tasks = sum(1 for r in results if r.accepted)
    first_pass_tasks = sum(1 for r in results if r.first_pass_accepted)
    total_cost_usd = round(sum(r.net_cost_usd for r in results), 10)
    cpac_usd = round(total_cost_usd / accepted_tasks, 10) if accepted_tasks > 0 else None

    wall_clocks = [r.wall_clock_s for r in results]
    median_wall_clock_s = round(compute_percentile(wall_clocks, 50.0), 6)
    p95_wall_clock_s = round(compute_percentile(wall_clocks, 95.0), 6)
    mean_attempts = round(sum(r.attempts for r in results) / total_tasks, 6)

    total_tokens = TokenBreakdown(
        tokens_in=sum(r.tokens.tokens_in for r in results),
        tokens_cache_read=sum(r.tokens.tokens_cache_read for r in results),
        tokens_cache_write=sum(r.tokens.tokens_cache_write for r in results),
        tokens_out=sum(r.tokens.tokens_out for r in results),
    )
    total_human_interventions = sum(r.human_interventions for r in results)

    return SuiteSummary(
        runner_name=runner_name,
        suite_id=suite_id,
        total_tasks=total_tasks,
        accepted_tasks=accepted_tasks,
        acceptance_rate=accepted_tasks / total_tasks,
        first_pass_rate=first_pass_tasks / total_tasks,
        total_cost_usd=total_cost_usd,
        cpac_usd=cpac_usd,
        median_wall_clock_s=median_wall_clock_s,
        p95_wall_clock_s=p95_wall_clock_s,
        mean_attempts=mean_attempts,
        aggregate_cache_hit_ratio=total_tokens.cache_hit_ratio,
        total_human_interventions=total_human_interventions,
        total_tokens=total_tokens,
    )


def _build_per_task_deltas(
    baseline_results: Sequence[TaskRunResult],
    candidate_results: Sequence[TaskRunResult],
) -> list[dict[str, object]]:
    base_by_id: dict[str, TaskRunResult] = {r.task_id: r for r in baseline_results}
    cand_by_id: dict[str, TaskRunResult] = {r.task_id: r for r in candidate_results}

    ordered_ids: list[str] = list(base_by_id.keys())
    ordered_ids.extend(task_id for task_id in cand_by_id if task_id not in base_by_id)

    deltas: list[dict[str, object]] = []
    for task_id in ordered_ids:
        b = base_by_id.get(task_id)
        c = cand_by_id.get(task_id)
        if b is not None and c is not None:
            if not b.accepted and c.accepted:
                status_change = "improved"
            elif b.accepted and not c.accepted:
                status_change = "regressed"
            else:
                status_change = "unchanged"
            cost_delta: float | None = round(c.net_cost_usd - b.net_cost_usd, 10)
            wall_delta: float | None = round(c.wall_clock_s - b.wall_clock_s, 6)
        elif c is not None:
            status_change = "added"
            cost_delta = None
            wall_delta = None
        else:
            status_change = "removed"
            cost_delta = None
            wall_delta = None

        deltas.append(
            {
                "task_id": task_id,
                "baseline_accepted": b.accepted if b is not None else None,
                "candidate_accepted": c.accepted if c is not None else None,
                "status_change": status_change,
                "baseline_cost_usd": b.net_cost_usd if b is not None else None,
                "candidate_cost_usd": c.net_cost_usd if c is not None else None,
                "cost_delta_usd": cost_delta,
                "baseline_wall_clock_s": b.wall_clock_s if b is not None else None,
                "candidate_wall_clock_s": c.wall_clock_s if c is not None else None,
                "wall_clock_delta_s": wall_delta,
                "baseline_cache_hit_ratio": b.tokens.cache_hit_ratio if b is not None else None,
                "candidate_cache_hit_ratio": c.tokens.cache_hit_ratio if c is not None else None,
                "baseline_attempts": b.attempts if b is not None else None,
                "candidate_attempts": c.attempts if c is not None else None,
            }
        )
    return deltas


def compare_runs(
    baseline: SuiteSummary,
    candidate: SuiteSummary,
    baseline_results: Sequence[TaskRunResult],
    candidate_results: Sequence[TaskRunResult],
    *,
    max_acceptance_drop_pp: float = 0.0,
    min_cpac_improvement_pct: float = 0.0,
) -> ComparisonReport:
    """Compare baseline and candidate suite summaries and evaluate the hard regression gate."""
    if max_acceptance_drop_pp < 0.0:
        raise ValidationFailure(
            f"max_acceptance_drop_pp must be >= 0.0, got {max_acceptance_drop_pp}"
        )
    if min_cpac_improvement_pct < 0.0:
        raise ValidationFailure(
            f"min_cpac_improvement_pct must be >= 0.0, got {min_cpac_improvement_pct}"
        )

    acceptance_delta_pp = round((candidate.acceptance_rate - baseline.acceptance_rate) * 100.0, 6)
    cache_hit_delta_pp = round(
        (candidate.aggregate_cache_hit_ratio - baseline.aggregate_cache_hit_ratio) * 100.0, 6
    )

    cpac_delta_pct: float | None
    if baseline.cpac_usd is not None and candidate.cpac_usd is not None:
        if baseline.cpac_usd > 0.0:
            cpac_delta_pct = round(
                ((candidate.cpac_usd - baseline.cpac_usd) / baseline.cpac_usd) * 100.0, 6
            )
        elif candidate.cpac_usd == 0.0:
            cpac_delta_pct = 0.0
        else:
            cpac_delta_pct = None
    else:
        cpac_delta_pct = None

    verdict: ComparisonVerdict
    reasons: list[str] = []

    if candidate.accepted_tasks == 0:
        verdict = "REJECT"
        reasons.append("Candidate accepted 0 tasks; CPAC is undefined.")
    elif acceptance_delta_pp < -max_acceptance_drop_pp:
        verdict = "REJECT"
        reasons.append(
            f"Acceptance rate dropped by {abs(acceptance_delta_pp):.2f} pp "
            f"(from {baseline.acceptance_rate * 100.0:.2f}% to {candidate.acceptance_rate * 100.0:.2f}%), "
            f"exceeding max allowed drop of {max_acceptance_drop_pp:.2f} pp."
        )
    elif baseline.cpac_usd is None and candidate.cpac_usd is not None:
        verdict = "KEEP"
        reasons.append(
            f"Candidate achieved valid CPAC (${candidate.cpac_usd:.6f}) "
            f"where baseline accepted 0 tasks."
        )
    elif cpac_delta_pct is not None and cpac_delta_pct <= -min_cpac_improvement_pct:
        verdict = "KEEP"
        reasons.append(
            f"CPAC delta {cpac_delta_pct:+.2f}% meets target (<= {-min_cpac_improvement_pct:.2f}%) "
            f"with acceptance delta {acceptance_delta_pp:+.2f} pp."
        )
    elif cpac_delta_pct is None and baseline.cpac_usd == 0.0 and candidate.cpac_usd is not None:
        verdict = "REJECT"
        reasons.append(
            f"Candidate CPAC (${candidate.cpac_usd:.6f}) increased from $0.000000 baseline."
        )
    else:
        verdict = "REJECT"
        delta_desc = f"{cpac_delta_pct:+.2f}%" if cpac_delta_pct is not None else "N/A"
        reasons.append(
            f"CPAC delta {delta_desc} did not meet required improvement threshold "
            f"(<= {-min_cpac_improvement_pct:.2f}%)."
        )

    per_task_deltas = _build_per_task_deltas(baseline_results, candidate_results)

    return ComparisonReport(
        baseline=baseline,
        candidate=candidate,
        cpac_delta_pct=cpac_delta_pct,
        acceptance_delta_pp=acceptance_delta_pp,
        cache_hit_delta_pp=cache_hit_delta_pp,
        verdict=verdict,
        reasons=reasons,
        per_task_deltas=per_task_deltas,
    )
