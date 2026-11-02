"""Retry ladder calculations, circuit breaker predicates, and lesson distillation.

This module provides pure functions governing module retry strategy, ladder
level selection, halt thresholds, repeated failure heuristics, and lesson
summaries across attempts.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from app.llm.prompts import Lesson

__all__ = [
    "TAMPER_RULES",
    "AttemptSummary",
    "attempts_left",
    "consecutive_repeats",
    "distill_lessons",
    "next_ladder_level",
    "policy_halt",
    "resume_code_attempts",
    "should_halt",
    "tamper_streak",
]

TAMPER_RULES: Final[frozenset[str]] = frozenset(
    {
        "G0_PROTECTED_PATH",
        "G0_CONFIG_TAMPER",
        "G0_HOOK_TAMPER",
        "G0_FROZEN_CONTRACT",
    }
)


def next_ladder_level(
    *,
    code_attempts: int,
    repeated_fingerprints: int = 0,
    forced_level: int | None = None,
    first_after_resume: bool = False,
) -> int:
    """Determine the next retry ladder level (2..5) based on attempt history.

    Parameters:
        code_attempts: The number of failures recorded so far (e.g. 1 failure -> level 2).
        repeated_fingerprints: Number of consecutive identical failure fingerprints.
        forced_level: Explicitly requested ladder level overriding normal calculation.
        first_after_resume: Whether this attempt is the first one after a human resume.
    """
    if forced_level is not None:
        return max(2, min(5, forced_level))
    if first_after_resume:
        return 3

    base = max(2, min(5, code_attempts + 1))
    if repeated_fingerprints >= 3:
        return min(base + 1, 5)
    return base


def attempts_left(code_attempts: int) -> int:
    """Calculate the remaining attempts before circuit breaker halt."""
    return max(0, 5 - code_attempts)


def should_halt(code_attempts: int) -> bool:
    """Return True if the failure count has reached or exceeded maximum attempts."""
    return code_attempts >= 5


def resume_code_attempts(human_resume_attempts: int) -> int:
    """Translate human-granted resume attempts (1..5) to an effective code_attempts baseline."""
    clamped = max(1, min(5, human_resume_attempts))
    return 5 - clamped


def consecutive_repeats(fingerprints: Sequence[str]) -> int:
    """Return the length of the trailing run of equal non-empty fingerprints."""
    if not fingerprints:
        return 0
    target = fingerprints[-1].strip()
    if not target:
        return 0

    count = 0
    for item in reversed(fingerprints):
        if item.strip() == target:
            count += 1
        else:
            break
    return count


def tamper_streak(per_attempt_rule_ids: Sequence[Collection[str]]) -> int:
    """Return the count of trailing attempts that each violated at least one tamper rule."""
    streak = 0
    for rule_set in reversed(per_attempt_rule_ids):
        if any(r in TAMPER_RULES for r in rule_set):
            streak += 1
        else:
            break
    return streak


def policy_halt(streak: int) -> bool:
    """Return True if tamper violations have occurred 3 or more consecutive times."""
    return streak >= 3


@dataclass(frozen=True, slots=True)
class AttemptSummary:
    """Summary of a single module verification attempt for lesson distillation."""

    number: int
    top_rule_ids: tuple[str, ...] = ()
    top_files: tuple[str, ...] = ()
    root_cause: str | None = None


def distill_lessons(attempts: Sequence[AttemptSummary]) -> list[Lesson]:
    """Distill compact historical lessons from prior failed attempts (max 8)."""
    lessons: list[Lesson] = []
    for att in attempts[:8]:
        if att.root_cause and att.root_cause.strip():
            text = att.root_cause.strip()
        else:
            rules_str = ", ".join(att.top_rule_ids[:3]) if att.top_rule_ids else "unknown rules"
            files_str = ", ".join(att.top_files[:3]) if att.top_files else "unknown files"
            text = f"failed with {rules_str} in {files_str}"

        if len(text) > 300:
            text = text[:300]
        lessons.append(Lesson(attempt=att.number, text=text))
    return lessons
