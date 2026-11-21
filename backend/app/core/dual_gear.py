"""Dual-Gear Execution Router & Dynamic Reasoning Budget Allocator (V7-P2)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel

__all__ = [
    "GearDecision",
    "select_execution_gear",
]

_COMPLEX_KEYWORDS: Final[tuple[str, ...]] = (
    "refactor",
    "architecture",
    "migrate",
    "migration",
    "multi-file",
    "redesign",
    "rewrite",
    "integrate",
    "database schema",
    "authentication",
)


class GearDecision(FrozenModel):
    """Execution gear and hard runtime/reasoning budgets selected for a task turn."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gear: Literal["gear1_direct", "gear2_cli"]
    entropy_score: float = Field(ge=0.0, le=1.0)
    reasoning_effort: Literal["low", "medium", "high"]
    max_turns: int = Field(ge=1)
    token_budget: int = Field(ge=500)
    reason: str


def select_execution_gear(
    *,
    prompt: str,
    target_files: Sequence[str],
    attempt: int = 1,
    failed_gate: str | None = None,
    has_direct_api: bool = False,
    user_forced_cli: bool = False,
) -> GearDecision:
    """Route localized edits/retries to Gear 1 (Direct API) and complex tasks to Gear 2 (CLI)."""
    lowered = prompt.lower()
    file_count = len(target_files)
    keyword_hits = sum(1 for kw in _COMPLEX_KEYWORDS if kw in lowered)

    entropy = 0.0
    if file_count == 0:
        entropy += 0.30
    elif file_count == 1:
        entropy += 0.10
    elif file_count == 2:
        entropy += 0.22
    else:
        entropy += min(0.55, 0.15 * file_count)

    entropy += min(0.35, keyword_hits * 0.15)
    if len(prompt) > 600:
        entropy += 0.15
    if attempt >= 2 and failed_gate and ("stage_0" in failed_gate or "stage_1" in failed_gate):
        entropy = max(0.05, entropy - 0.20)
    entropy = round(min(1.0, max(0.0, entropy)), 3)

    is_localized = 1 <= file_count <= 2
    is_localized_retry = attempt > 1 and failed_gate is not None and "stage_3" not in failed_gate

    if has_direct_api and not user_forced_cli and is_localized and (is_localized_retry or entropy < 0.35):
        return GearDecision(
            gear="gear1_direct",
            entropy_score=entropy,
            reasoning_effort="low",
            max_turns=2,
            token_budget=6_000,
            reason=(
                "Localized retry routed to Gear 1 (Direct API Harness)"
                if is_localized_retry
                else "Low-entropy localized edit routed to Gear 1 (Direct API Harness)"
            ),
        )

    if entropy < 0.35 and attempt == 1:
        effort: Literal["low", "medium", "high"] = "low"
        max_turns = 6
        tok_budget = 12_000
    elif entropy < 0.65:
        effort = "medium"
        max_turns = 12
        tok_budget = 28_000
    else:
        effort = "high"
        max_turns = 20
        tok_budget = 50_000

    return GearDecision(
        gear="gear2_cli",
        entropy_score=entropy,
        reasoning_effort=effort,
        max_turns=max_turns,
        token_budget=tok_budget,
        reason=f"Routed to Gear 2 (CLI worker) with {effort} effort (entropy={entropy})",
    )
