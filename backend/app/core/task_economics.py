"""Verified-Green Task Economics Ledger and structured CLI usage parser (V7-P1)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final, Literal

from pydantic import ConfigDict, Field

from app.core.ids import to_iso_z
from app.core.types import FrozenModel
from app.llm.types import Usage
from app.memory.brain_store import BrainStore

logger = logging.getLogger(__name__)

__all__ = [
    "ECONOMICS_LEDGER_FILE",
    "ProjectEconomicsSummary",
    "TaskEconomicsRecord",
    "VariantEconomicsBreakdown",
    "parse_cli_usage_json",
    "record_task_economics",
    "summarize_project_economics",
]

ECONOMICS_LEDGER_FILE: Final[str] = "telemetry/task_economics.jsonl"

GearKind = Literal["tier0_autofix", "gear1_direct", "gear2_cli"]
ZoneAVariant = Literal["minimal", "full", "none"]

_JSON_OBJ_RE: Final[re.Pattern[str]] = re.compile(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}")


class TaskEconomicsRecord(FrozenModel):
    """Single task execution cost, cache, compression, and verification record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    project_id: str
    ts_utc: str = Field(default_factory=lambda: to_iso_z(datetime.now(UTC)))
    status: str
    worker_tool: str = "antigravity_cli"
    provider: str = "antigravity_cli"
    model: str = "unknown"
    model_tier: Literal["primary", "small_fast"] = "primary"
    gear_used: GearKind = "gear2_cli"
    zone_a_variant: ZoneAVariant = "minimal"
    zone_a_tokens: int = Field(default=0, ge=0)
    zone_c_tokens: int = Field(default=0, ge=0)
    zone_a_sha256: str = ""
    attempts: int = Field(default=1, ge=0)
    tier0_autofix_saves: int = Field(default=0, ge=0)
    tokens_in: int = Field(default=0, ge=0)
    tokens_cache_read: int = Field(default=0, ge=0)
    tokens_cache_write: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    cache_hit_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    raw_log_tokens: int = Field(default=0, ge=0)
    sliced_log_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    duration_ms: int = Field(default=0, ge=0)


class VariantEconomicsBreakdown(FrozenModel):
    """Aggregated economics metrics grouped by Zone A variant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    variant: ZoneAVariant
    tasks: int = 0
    verified_green: int = 0
    green_rate: float = 0.0
    avg_tokens_per_green: float = 0.0
    avg_cost_per_green_usd: float = 0.0
    avg_cache_hit_ratio: float = 0.0


class ProjectEconomicsSummary(FrozenModel):
    """Project-wide cost-per-verified-green-task and token efficiency summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    total_tasks: int = 0
    verified_green_tasks: int = 0
    green_rate: float = 0.0
    avg_tokens_per_green_task: float = 0.0
    avg_cost_per_green_task_usd: float = 0.0
    overall_cache_hit_ratio: float = 0.0
    log_compression_pct: float = 0.0
    tier0_zero_token_saves: int = 0
    gear1_share: float = 0.0
    gear2_share: float = 0.0
    variant_breakdown: list[VariantEconomicsBreakdown] = Field(default_factory=list)


def _int_field(mapping: dict[str, Any], *keys: str) -> int:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return 0


def parse_cli_usage_json(stdout: str) -> Usage:
    """Extract real token & cache usage from structured CLI JSON/JSONL output."""
    if not stdout.strip():
        return Usage()

    tok_in = 0
    tok_out = 0
    cache_read = 0
    cache_write = 0

    candidates: list[str] = [ln.strip() for ln in stdout.splitlines() if ln.strip().startswith("{")]
    if not candidates:
        candidates = _JSON_OBJ_RE.findall(stdout)

    for raw in candidates:
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(parsed, dict):
            continue

        usage_obj: dict[str, Any] = (
            parsed["usage"] if isinstance(parsed.get("usage"), dict) else parsed
        )
        i_val = _int_field(usage_obj, "input_tokens", "prompt_tokens", "tokens_in")
        o_val = _int_field(usage_obj, "output_tokens", "completion_tokens", "tokens_out")
        cr_val = _int_field(
            usage_obj,
            "cache_read_input_tokens",
            "cached_input_tokens",
            "tokens_cache_read",
        )
        cw_val = _int_field(
            usage_obj,
            "cache_creation_input_tokens",
            "cache_write_input_tokens",
            "tokens_cache_write",
        )
        if any((i_val, o_val, cr_val, cw_val)):
            tok_in += i_val
            tok_out += o_val
            cache_read += cr_val
            cache_write += cw_val

    return Usage(
        tokens_in=tok_in,
        tokens_out=tok_out,
        tokens_cache_read=cache_read,
        tokens_cache_write=cache_write,
    )


def record_task_economics(brain: BrainStore, record: TaskEconomicsRecord) -> str:
    """Atomically append a TaskEconomicsRecord line to the project's Brain telemetry ledger."""
    brain.scaffold()
    line = json.dumps(record.model_dump(mode="json"), separators=(",", ":")) + "\n"
    return brain.append_text(ECONOMICS_LEDGER_FILE, line)


def load_task_economics(brain: BrainStore) -> list[TaskEconomicsRecord]:
    """Read all valid TaskEconomicsRecord entries from the project's ledger."""
    if not brain.exists(ECONOMICS_LEDGER_FILE):
        return []
    records: list[TaskEconomicsRecord] = []
    for raw in brain.read_text(ECONOMICS_LEDGER_FILE).splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            records.append(TaskEconomicsRecord.model_validate_json(stripped))
        except Exception as exc:
            logger.debug("Skipping malformed economics record: %s", exc)
    return records


def summarize_project_economics(
    brain: BrainStore,
    project_id: str,
    *,
    records_override: Sequence[TaskEconomicsRecord] | None = None,
) -> ProjectEconomicsSummary:
    """Aggregate Cost-per-Verified-Green-Task and cache/log savings from ledger records."""
    records = list(records_override) if records_override is not None else load_task_economics(brain)
    total = len(records)
    if total == 0:
        return ProjectEconomicsSummary(project_id=project_id)

    green = [r for r in records if r.status == "verified_passed"]
    green_count = len(green)
    total_all_in = sum(r.tokens_in + r.tokens_cache_read + r.tokens_cache_write for r in records)
    total_cache_read = sum(r.tokens_cache_read for r in records)
    total_raw_log = sum(r.raw_log_tokens for r in records)
    total_sliced_log = sum(r.sliced_log_tokens for r in records)
    tier0_saves = sum(r.tier0_autofix_saves for r in records)

    total_green_tokens = sum(
        r.tokens_in + r.tokens_cache_read + r.tokens_cache_write + r.tokens_out for r in green
    )
    total_green_cost = sum(r.estimated_cost_usd for r in green)

    gear1_count = sum(1 for r in records if r.gear_used == "gear1_direct")
    gear2_count = sum(1 for r in records if r.gear_used == "gear2_cli")

    log_comp = (
        round(((total_raw_log - total_sliced_log) / total_raw_log) * 100.0, 2)
        if total_raw_log > 0 and total_raw_log >= total_sliced_log
        else 0.0
    )

    breakdown: list[VariantEconomicsBreakdown] = []
    for variant in ("minimal", "full", "none"):
        subset = [r for r in records if r.zone_a_variant == variant]
        if not subset:
            continue
        sub_green = [r for r in subset if r.status == "verified_passed"]
        sub_green_n = len(sub_green)
        sub_tok = sum(
            r.tokens_in + r.tokens_cache_read + r.tokens_cache_write + r.tokens_out
            for r in sub_green
        )
        sub_cost = sum(r.estimated_cost_usd for r in sub_green)
        sub_in = sum(r.tokens_in + r.tokens_cache_read + r.tokens_cache_write for r in subset)
        sub_cr = sum(r.tokens_cache_read for r in subset)
        breakdown.append(
            VariantEconomicsBreakdown(
                variant=variant,
                tasks=len(subset),
                verified_green=sub_green_n,
                green_rate=round(sub_green_n / len(subset), 4),
                avg_tokens_per_green=round(sub_tok / sub_green_n, 1) if sub_green_n > 0 else 0.0,
                avg_cost_per_green_usd=(
                    round(sub_cost / sub_green_n, 6) if sub_green_n > 0 else 0.0
                ),
                avg_cache_hit_ratio=round(sub_cr / sub_in, 4) if sub_in > 0 else 0.0,
            )
        )

    return ProjectEconomicsSummary(
        project_id=project_id,
        total_tasks=total,
        verified_green_tasks=green_count,
        green_rate=round(green_count / total, 4),
        avg_tokens_per_green_task=(
            round(total_green_tokens / green_count, 1) if green_count > 0 else 0.0
        ),
        avg_cost_per_green_task_usd=(
            round(total_green_cost / green_count, 6) if green_count > 0 else 0.0
        ),
        overall_cache_hit_ratio=round(total_cache_read / total_all_in, 4) if total_all_in > 0 else 0.0,
        log_compression_pct=log_comp,
        tier0_zero_token_saves=tier0_saves,
        gear1_share=round(gear1_count / total, 4),
        gear2_share=round(gear2_count / total, 4),
        variant_breakdown=breakdown,
    )
