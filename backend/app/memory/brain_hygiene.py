"""Self-learning and self-pruning Brain memory hygiene (V6-P5)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

from app.core.ids import sha256_hex, to_iso_z
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore
from app.memory.context_builder import estimate_tokens

logger = logging.getLogger(__name__)

__all__ = [
    "BRAIN_TOKEN_CAPS",
    "LESSONS_FILE",
    "LESSON_COUNTS_FILE",
    "prune_brain_files",
    "record_verified_lesson",
]

LESSONS_FILE: Final[str] = "Lessons.md"
LESSON_COUNTS_FILE: Final[str] = ".lesson_counts.json"

BRAIN_TOKEN_CAPS: Final[dict[str, int]] = {
    "Core.md": 800,
    "Rules.md": 1_000,
    "CONVENTIONS.md": 500,
    "REPO_MAP.md": 2_000,
    "Lessons.md": 600,
    "Last-Session.md": 400,
}

_PROTECTED_FILES: Final[frozenset[str]] = frozenset({"Core.md", "Rules.md"})


def _dedupe_bullets(text: str) -> str:
    """Remove duplicate bullet lines while preserving headings, ordering, and blank lines."""
    seen: set[str] = set()
    kept: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            if kept and kept[-1] != "":
                kept.append("")
            continue
        if stripped.startswith("- "):
            key = " ".join(stripped.split()).lower()
            if key in seen:
                continue
            seen.add(key)
        kept.append(raw.rstrip())
    return "\n".join(kept).strip()


def _trim_markdown_to_tokens(text: str, max_tokens: int, *, keep_tail: bool = False) -> str:
    """Trim markdown text cleanly to fit max_tokens without breaking lines."""
    cleaned = _dedupe_bullets(text)
    if estimate_tokens(cleaned) <= max_tokens:
        return cleaned + "\n" if cleaned else ""

    lines = cleaned.splitlines()
    if keep_tail:
        header: list[str] = []
        body: list[str] = []
        for ln in lines:
            if not body and (ln.startswith("#") or not ln.strip()):
                header.append(ln)
            else:
                body.append(ln)
        selected: list[str] = []
        header_tokens = estimate_tokens("\n".join(header))
        budget = max(50, max_tokens - header_tokens)
        used = 0
        for ln in reversed(body):
            cost = estimate_tokens(ln)
            if selected and used + cost > budget:
                break
            selected.append(ln)
            used += cost
        selected.reverse()
        return "\n".join([*header, *selected]).strip() + "\n"

    # Preserve "## Verification commands" footer if present in Rules.md
    verify_idx = -1
    for idx, ln in enumerate(lines):
        if ln.strip().lower().startswith("## verification commands"):
            verify_idx = idx
            break
    footer_lines = lines[verify_idx:] if verify_idx != -1 else []
    body_lines = lines[:verify_idx] if verify_idx != -1 else lines
    footer_cost = estimate_tokens("\n".join(footer_lines))
    budget = max(50, max_tokens - footer_cost)

    kept_body: list[str] = []
    used = 0
    for ln in body_lines:
        cost = estimate_tokens(ln)
        if kept_body and used + cost > budget:
            break
        kept_body.append(ln)
        used += cost
    combined = [*kept_body, "", *footer_lines] if footer_lines else kept_body
    return "\n".join(combined).strip() + "\n"


def prune_brain_files(brain: BrainStore) -> dict[str, int]:
    """Enforce strict token ceilings on Brain memory files; returns final token counts."""
    actor = UserActor(name="brain-hygiene", channel="api")
    counts: dict[str, int] = {}
    for rel_path, cap in BRAIN_TOKEN_CAPS.items():
        if not brain.exists(rel_path):
            continue
        raw = brain.read_text(rel_path)
        keep_tail = rel_path in ("Lessons.md", "Last-Session.md")
        pruned = _trim_markdown_to_tokens(raw, cap, keep_tail=keep_tail)
        if pruned != raw:
            if rel_path in _PROTECTED_FILES:
                brain.write_protected(rel_path, pruned, actor=actor)
            else:
                brain.write_text(rel_path, pruned)
        counts[rel_path] = estimate_tokens(pruned)
    return counts


def record_verified_lesson(
    brain: BrainStore,
    *,
    failure_fingerprint: str,
    gate: str,
    error_summary: str,
    fix_summary: str,
    auto_promote_rule: bool = False,
    on_proposal: Callable[[str], None] | None = None,
) -> tuple[bool, bool]:
    """Record a verified fix lesson in Lessons.md; promote/propose rule on 2nd occurrence.

    Returns `(lesson_added_or_updated, promoted_or_proposed)`.
    """
    brain.scaffold()
    fp = failure_fingerprint.strip() or sha256_hex(f"{gate}|{error_summary}")[:16]

    counts: dict[str, int] = {}
    if brain.exists(LESSON_COUNTS_FILE):
        try:
            raw_map = json.loads(brain.read_text(LESSON_COUNTS_FILE))
            if isinstance(raw_map, dict):
                counts = {str(k): int(v) for k, v in raw_map.items() if isinstance(v, int)}
        except (json.JSONDecodeError, ValueError):
            counts = {}

    prev_count = counts.get(fp, 0)
    new_count = prev_count + 1
    counts[fp] = new_count
    brain.write_text(LESSON_COUNTS_FILE, json.dumps(counts, indent=2, sort_keys=True) + "\n")

    clean_err = " ".join(error_summary.split())[:140]
    clean_fix = " ".join(fix_summary.split())[:140]
    lesson_line = f"- [{gate}] Avoid `{clean_err}` -> {clean_fix}"

    existing = brain.read_text(LESSONS_FILE) if brain.exists(LESSONS_FILE) else "# Lessons Learned\n"
    if lesson_line.lower() not in existing.lower():
        updated = existing.rstrip() + "\n" + lesson_line + "\n"
        brain.write_text(LESSONS_FILE, updated)

    promoted = False
    if new_count >= 2:
        rule_text = f"[{gate}] {clean_fix} (learned from repeated failure: {clean_err})"
        if auto_promote_rule:
            actor = UserActor(name="brain-auto-learner", channel="api")
            rules_raw = brain.read_text("Rules.md") if brain.exists("Rules.md") else "# Rules\n"
            bullet = f"- {rule_text}"
            if bullet.lower() not in rules_raw.lower():
                stamp = to_iso_z(datetime.now(UTC))
                brain.write_protected(
                    "Rules.md",
                    rules_raw.rstrip() + f"\n{bullet} <!-- learned:{stamp} -->\n",
                    actor=actor,
                )
            promoted = True
        elif on_proposal is not None:
            on_proposal(rule_text)
            promoted = True

    prune_brain_files(brain)
    return True, promoted
