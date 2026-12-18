"""Global and project-scoped Rules.md management with non-conflicting deterministic merge."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Final

__all__ = [
    "GLOBAL_BRAIN_DIRNAME",
    "RULES_FILENAME",
    "append_rule_deduplicated",
    "format_rule_text_deterministic",
    "global_rules_path",
    "is_mandatory_output_rule",
    "merge_global_and_project_rules",
    "read_rules_file",
]

GLOBAL_BRAIN_DIRNAME: Final[str] = "global_brain"
RULES_FILENAME: Final[str] = "Rules.md"
_EMPTY_HEADINGS: Final[frozenset[str]] = frozenset({"rules", "active rules", "global rules"})
_BULLET_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^\s*[-*•]\s+")
_SCOPE_TAG_RE: Final[re.Pattern[str]] = re.compile(r"^\[([^\]]+)\]\s*")


def global_rules_path(data_root: Path) -> Path:
    """Return the canonical global Rules.md path under DataDirs.root."""
    return data_root / GLOBAL_BRAIN_DIRNAME / RULES_FILENAME


def read_rules_file(path: Path | None) -> str:
    """Safely read a UTF-8 Rules.md file, returning an empty string when absent."""
    if path is None or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _has_meaningful_rules(text: str) -> bool:
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("#") and stripped.lstrip("#").strip().lower() in _EMPTY_HEADINGS:
            continue
        return True
    return False


def _normalize_line_key(line: str) -> str:
    cleaned = _BULLET_PREFIX_RE.sub("", line.strip())
    return " ".join(cleaned.lower().split())


def is_mandatory_output_rule(line: str) -> bool:
    """Return True when a rule line expresses a mandatory global output constraint."""
    lower = line.lower()
    if "[output]" in lower and "mandatory" in lower:
        return True
    return "under 200 characters" in lower or "<= 200" in lower or "<=200" in lower


def _conflicts_with_mandatory_output(line: str) -> bool:
    """Detect project rule lines that try to weaken or override mandatory global output limits."""
    lower = line.lower()
    if is_mandatory_output_rule(line):
        return False
    return "[output]" in lower and any(
        token in lower
        for token in (
            "ignore 200",
            "no character limit",
            "unlimited length",
            "always write long",
            "override output",
            "verbose final response",
        )
    )


def merge_global_and_project_rules(global_rules: str, project_rules: str) -> str:
    """Deterministically merge Global Rules + Project Rules without duplicates or conflicts.

    - If a project has no custom rules, Global Rules are returned.
    - Mandatory global output constraints are always preserved ahead of project rules
      and cannot be overridden by conflicting project lines.
    """
    has_global = _has_meaningful_rules(global_rules)
    has_project = _has_meaningful_rules(project_rules)
    if not has_global and not has_project:
        return ""
    if has_global and not has_project:
        return global_rules.strip()
    if has_project and not has_global:
        return project_rules.strip()

    has_mandatory_output = any(
        is_mandatory_output_rule(line) for line in global_rules.splitlines()
    )

    merged_lines: list[str] = ["# Rules", ""]
    seen_keys: set[str] = set()

    def _ingest(source: str, *, is_project: bool) -> None:
        for raw in source.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            if stripped.startswith("#") and stripped.lstrip("#").strip().lower() in _EMPTY_HEADINGS:
                continue
            if is_project and has_mandatory_output and _conflicts_with_mandatory_output(stripped):
                continue
            key = _normalize_line_key(stripped)
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            merged_lines.append(raw.rstrip())

    _ingest(global_rules, is_project=False)
    _ingest(project_rules, is_project=True)
    return "\n".join(merged_lines).strip()


def format_rule_text_deterministic(raw_text: str, *, category: str | None = None) -> str:
    """Normalize arbitrary user text into a clean, concise single-line markdown rule bullet."""
    collapsed = " ".join(line.strip() for line in raw_text.splitlines() if line.strip())
    cleaned = _BULLET_PREFIX_RE.sub("", collapsed).strip()
    cleaned = cleaned.strip("`").strip()
    if not cleaned:
        return ""

    existing_tag = _SCOPE_TAG_RE.match(cleaned)
    if category and category.strip() and existing_tag is None:
        tag = category.strip().lower().replace(" ", "_")
        cleaned = f"[{tag}] {cleaned}"

    if cleaned[-1] not in ".!?":
        cleaned = f"{cleaned}."
    return f"- {cleaned}"


def append_rule_deduplicated(path: Path, formatted_bullet: str) -> tuple[bool, str]:
    """Atomically append a formatted rule bullet to `path` unless already present.

    Returns `(added, full_markdown)`.
    """
    bullet = formatted_bullet.strip()
    if not bullet:
        return False, read_rules_file(path)
    if not bullet.startswith("- "):
        bullet = f"- {bullet.lstrip('-*• ').strip()}"

    existing = read_rules_file(path)
    target_key = _normalize_line_key(bullet)

    existing_lines = existing.splitlines() if existing else ["# Rules"]
    seen_keys = {
        _normalize_line_key(line)
        for line in existing_lines
        if line.strip() and not line.strip().startswith("#")
    }
    if target_key in seen_keys:
        return False, "\n".join(existing_lines).strip()

    if not any(line.strip().startswith("#") for line in existing_lines):
        existing_lines = ["# Rules", "", *existing_lines]
    elif len(existing_lines) == 1:
        existing_lines.append("")

    existing_lines.append(bullet)
    content = "\n".join(existing_lines).rstrip() + "\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.tmp.{uuid.uuid4().hex[:8]}"
    tmp.write_text(content, encoding="utf-8", newline="\n")
    tmp.replace(path)
    return True, content.strip()
