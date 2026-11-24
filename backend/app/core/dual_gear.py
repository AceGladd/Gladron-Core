"""Dual-Gear Execution Router & Dynamic Reasoning Budget Allocator (V7-P2)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel
from app.llm.model_sync import TierKey

__all__ = [
    "CascadeStagePlan",
    "GearDecision",
    "ModelTier",
    "classify_4_tier",
    "classify_model_tier",
    "is_architectural_revision",
    "is_prompt_already_structured",
    "select_cascade_plan",
    "select_execution_gear",
]

ModelTier = Literal["primary", "small_fast"]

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

_ARCHITECT_KEYWORDS: Final[tuple[str, ...]] = (
    "architecture",
    "schema",
    "database schema",
    "auth",
    "authentication",
    "authorization",
    "migration",
    "redesign",
)


class GearDecision(FrozenModel):
    """Execution gear, model tier, and hard runtime/reasoning budgets selected for a task turn."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gear: Literal["gear1_direct", "gear2_cli"]
    model_tier: ModelTier = "primary"
    active_tier: TierKey = "tier2_coder"
    entropy_score: float = Field(ge=0.0, le=1.0)
    reasoning_effort: Literal["low", "medium", "high"]
    max_turns: int = Field(ge=1)
    token_budget: int = Field(ge=500)
    reason: str


def classify_4_tier(
    *,
    prompt: str,
    entropy: float,
    file_count: int,
    attempt: int = 1,
    failed_gate: str | None = None,
) -> TierKey:
    """Zero-token 4-tier classifier: T1 Architect, T2 Standard Coder, T4 Fast/Trivial & Fixes."""
    is_localized_retry = (
        attempt >= 2
        and failed_gate is not None
        and "stage_3" not in failed_gate
        and (
            "stage_0" in failed_gate
            or "stage_1" in failed_gate
            or "stage_2" in failed_gate
            or file_count <= 2
        )
    )
    if is_localized_retry:
        return "tier4_fast"
    if entropy < 0.35 and file_count <= 2:
        return "tier4_fast"
    lowered = prompt.lower()
    has_architect_kw = any(kw in lowered for kw in _ARCHITECT_KEYWORDS)
    if entropy >= 0.65 or file_count >= 4 or has_architect_kw:
        return "tier1_architect"
    return "tier2_coder"


def classify_model_tier(
    *,
    entropy: float,
    file_count: int,
    attempt: int = 1,
    failed_gate: str | None = None,
    has_small_task_model: bool = False,
) -> ModelTier:
    """Zero-token Brain complexity classifier: route trivial/localized-retry work to small_fast."""
    if not has_small_task_model:
        return "primary"
    is_localized_retry = (
        attempt >= 2
        and failed_gate is not None
        and "stage_3" not in failed_gate
        and (
            "stage_0" in failed_gate
            or "stage_1" in failed_gate
            or "stage_2" in failed_gate
            or file_count <= 2
        )
    )
    if is_localized_retry:
        return "small_fast"
    if entropy < 0.35 and file_count <= 2:
        return "small_fast"
    return "primary"


def select_execution_gear(
    *,
    prompt: str,
    target_files: Sequence[str],
    attempt: int = 1,
    failed_gate: str | None = None,
    has_direct_api: bool = False,
    user_forced_cli: bool = False,
    has_small_task_model: bool = False,
) -> GearDecision:
    """Route localized edits/retries to Gear 1 / small_fast tier and complex tasks to Primary."""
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
    model_tier = classify_model_tier(
        entropy=entropy,
        file_count=file_count,
        attempt=attempt,
        failed_gate=failed_gate,
        has_small_task_model=has_small_task_model,
    )
    active_tier = classify_4_tier(
        prompt=prompt,
        entropy=entropy,
        file_count=file_count,
        attempt=attempt,
        failed_gate=failed_gate,
    )

    if has_direct_api and not user_forced_cli and is_localized and (is_localized_retry or entropy < 0.35):
        return GearDecision(
            gear="gear1_direct",
            model_tier=model_tier,
            active_tier=active_tier,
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
        model_tier=model_tier,
        active_tier=active_tier,
        entropy_score=entropy,
        reasoning_effort=effort,
        max_turns=max_turns,
        token_budget=tok_budget,
        reason=(
            f"Routed to Gear 2 ({active_tier} / {model_tier}) with {effort} effort (entropy={entropy})"
        ),
    )


_ARCHITECTURAL_REVISION_KEYWORDS: Final[tuple[str, ...]] = (
    "architect",
    "multi-file",
    "across files",
    "schema",
    "migration",
    "redesign",
    "contract",
    "interface",
    "missing requirement",
    "refactor",
)

_STRONG_ARCH_KEYWORDS: Final[tuple[str, ...]] = (
    "architect",
    "multi-file",
    "redesign",
    "schema",
    "migration",
)


class CascadeStagePlan(FrozenModel):
    """Zero-token 4-stage cascaded execution plan (T1 -> T2 -> T3 -> T4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_t1: bool
    coder_tier: TierKey
    run_t3: bool
    fixer_tier: TierKey = "tier4_fast"
    initial_tier: TierKey
    reason: str


def select_cascade_plan(
    *,
    prompt: str,
    target_files: Sequence[str],
    attempt: int = 1,
    failed_gate: str | None = None,
    has_prior_error: bool = False,
) -> CascadeStagePlan:
    """Select which stages of the T1->T2->T3->T4 cascade run for a task attempt."""
    decision = select_execution_gear(
        prompt=prompt,
        target_files=target_files,
        attempt=attempt,
        failed_gate=failed_gate,
    )
    if decision.active_tier == "tier4_fast":
        return CascadeStagePlan(
            run_t1=False,
            coder_tier="tier4_fast",
            run_t3=False,
            fixer_tier="tier4_fast",
            initial_tier="tier4_fast",
            reason="Trivial or localized task routed directly to T4 Fast (T1/T3 skipped)",
        )
    run_t1 = attempt == 1 and not has_prior_error
    return CascadeStagePlan(
        run_t1=run_t1,
        coder_tier="tier2_coder",
        run_t3=True,
        fixer_tier="tier4_fast",
        initial_tier=decision.active_tier,
        reason=(
            "Non-trivial task routed to 4-stage cascade "
            f"(T1={'on' if run_t1 else 'skip'} -> T2 -> T3 -> T4)"
        ),
    )


def is_architectural_revision(
    review_bullets: Sequence[str],
    changed_files: Sequence[str],
) -> bool:
    """Return True when T3 REVISE bullets describe multi-file architectural defects for T2."""
    if not review_bullets:
        return False
    combined = " ".join(b.lower() for b in review_bullets)
    if any(kw in combined for kw in _STRONG_ARCH_KEYWORDS):
        return True
    has_arch_hint = any(kw in combined for kw in _ARCHITECTURAL_REVISION_KEYWORDS)
    return bool(has_arch_hint and (len(changed_files) >= 3 or len(review_bullets) >= 4))


_NUMBERED_STEP_RE: Final[re.Pattern[str]] = re.compile(r"^\s*\d+[.)]\s+\S+", re.MULTILINE)
_BULLET_ITEM_RE: Final[re.Pattern[str]] = re.compile(r"^\s*[-*]\s+\S+", re.MULTILINE)
_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^\s*#{1,4}\s+\S+", re.MULTILINE)
_EXPLICIT_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:`[^`\n]*[./][^`\n]+`|\b(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}\b)"
)


def is_prompt_already_structured(prompt: str) -> bool:
    """Return True when a prompt already has clear, concrete structure (skip T1 with 0 tokens)."""
    text = prompt.strip()
    if not text:
        return False
    numbered_count = len(_NUMBERED_STEP_RE.findall(text))
    if numbered_count >= 2:
        return True
    bullet_count = len(_BULLET_ITEM_RE.findall(text))
    if bullet_count >= 2:
        return True
    heading_count = len(_HEADING_RE.findall(text))
    if heading_count >= 2:
        return True
    has_explicit_path = bool(_EXPLICIT_PATH_RE.search(text))
    return bool(heading_count >= 1 and (numbered_count >= 1 or bullet_count >= 1 or has_explicit_path))
