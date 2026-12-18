"""Self-learning and self-pruning Brain memory hygiene (V6-P5)."""

from __future__ import annotations

import fnmatch
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from app.core.ids import sha256_hex
from app.core.redactor import get_redactor
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore
from app.memory.context_builder import ROOT_RULES_MAX_TOKENS, estimate_tokens

logger = logging.getLogger(__name__)

__all__ = [
    "BRAIN_TOKEN_CAPS",
    "GRADUATED_RULES_FILE",
    "LATEST_RULES_MARKER",
    "LESSONS_FILE",
    "LESSON_COUNTS_FILE",
    "PIN_MARKER_RE",
    "ROOT_RULES_MAX_TOKENS",
    "GraduatedLinterRule",
    "check_brain_hygiene_notices",
    "count_omitted_pinned_rules",
    "decay_stale_rules",
    "diff_rule_lines",
    "evaluate_graduated_rules",
    "graduate_rule_to_linter",
    "is_pinned_rule_line",
    "prune_brain_files",
    "record_verified_lesson",
    "write_scoped_agent_rule",
]

LESSONS_FILE: Final[str] = "Lessons.md"
LESSON_COUNTS_FILE: Final[str] = ".lesson_counts.json"
GRADUATED_RULES_FILE: Final[str] = "graduated_rules.json"
LATEST_RULES_MARKER: Final[str] = "<!-- beyin:rules-order=latest -->"
PIN_MARKER_RE: Final[re.Pattern[str]] = re.compile(r"<!--\s*(?:beyin|gladron):pin\s*-->", re.IGNORECASE)
_FENCE_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")

BRAIN_TOKEN_CAPS: Final[dict[str, int]] = {
    "Core.md": 450,
    "Rules.md": ROOT_RULES_MAX_TOKENS,
    "CONVENTIONS.md": 400,
    "REPO_MAP.md": 600,
    "Lessons.md": 500,
    "Last-Session.md": 350,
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


def _strip_inline_backticks(line: str) -> str:
    """Remove balanced inline backtick code spans on a single line (V3.18/V3.19)."""
    if "`" not in line:
        return line
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] != "`":
            out.append(line[i])
            i += 1
            continue
        end = i
        while end < n and line[end] == "`":
            end += 1
        run_len = end - i
        j = end
        close_end: int | None = None
        while j < n:
            if line[j] != "`":
                j += 1
                continue
            k = j
            while k < n and line[k] == "`":
                k += 1
            if k - j == run_len:
                close_end = k
                break
            j = k
        if close_end is None:
            out.append(line[i:end])
            i = end
        else:
            i = close_end
    return "".join(out)


def is_pinned_rule_line(line: str, *, inside_fence: bool = False) -> bool:
    """Return True if a rule line has `<!-- beyin:pin -->` outside fences & inline code (V3.18/V3.19)."""
    if inside_fence:
        return False
    return PIN_MARKER_RE.search(_strip_inline_backticks(line)) is not None


def _annotate_fenced_lines(lines: Sequence[str]) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    fence: str | None = None
    for ln in lines:
        m = _FENCE_LINE_RE.match(ln)
        if fence is not None:
            out.append((ln, True))
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= len(fence)
                and not ln[m.end() :].strip()
            ):
                fence = None
            continue
        if m:
            fence = m.group(1)
            out.append((ln, True))
            continue
        out.append((ln, False))
    return out


def _trim_markdown_to_tokens(text: str, max_tokens: int, *, keep_tail: bool = False) -> str:
    """Trim markdown text cleanly to fit max_tokens, honoring pin & latest-order markers (V3.16/V3.18)."""
    cleaned = _dedupe_bullets(text)
    if estimate_tokens(cleaned) <= max_tokens:
        return cleaned + "\n" if cleaned else ""

    lines = cleaned.splitlines()
    first_nonempty = next((ln.strip() for ln in lines if ln.strip()), "")
    latest_order = keep_tail or (first_nonempty == LATEST_RULES_MARKER)

    # Preserve "## Verification commands" footer if present in Rules.md
    verify_idx = -1
    if not keep_tail:
        for idx, ln in enumerate(lines):
            if ln.strip().lower().startswith("## verification commands"):
                verify_idx = idx
                break
    footer_lines = lines[verify_idx:] if verify_idx != -1 else []
    body_lines = lines[:verify_idx] if verify_idx != -1 else lines
    footer_cost = estimate_tokens("\n".join(footer_lines))
    budget = max(50, max_tokens - footer_cost)

    header: list[str] = []
    content_lines: list[str] = []
    for ln in body_lines:
        if not content_lines and (
            ln.startswith("#") or not ln.strip() or ln.strip() == LATEST_RULES_MARKER
        ):
            header.append(ln)
        else:
            content_lines.append(ln)

    header_tokens = estimate_tokens("\n".join(header))
    content_budget = max(40, budget - header_tokens)
    annotated = _annotate_fenced_lines(content_lines)

    # V3.18: Pinned rules take up to 50% of content budget first, in source order.
    pin_cap = max(20, content_budget // 2)
    pinned_indices: set[int] = set()
    pin_used = 0
    for idx, (ln, fenced) in enumerate(annotated):
        if is_pinned_rule_line(ln, inside_fence=fenced):
            cost = estimate_tokens(ln)
            if pin_used + cost <= pin_cap:
                pinned_indices.add(idx)
                pin_used += cost

    remaining_budget = max(0, content_budget - pin_used)
    chosen_indices: set[int] = set(pinned_indices)
    used = 0
    order = range(len(content_lines) - 1, -1, -1) if latest_order else range(len(content_lines))
    for idx in order:
        if idx in chosen_indices:
            continue
        cost = estimate_tokens(content_lines[idx])
        if (chosen_indices or used > 0) and used + cost > remaining_budget:
            if latest_order:
                break
            continue
        chosen_indices.add(idx)
        used += cost

    selected = [content_lines[i] for i in sorted(chosen_indices)]
    combined = [*header, *selected]
    if footer_lines:
        combined = [*combined, "", *footer_lines]
    return "\n".join(combined).strip() + "\n"


def count_omitted_pinned_rules(text: str, max_tokens: int = ROOT_RULES_MAX_TOKENS) -> int:
    """Count `<!-- beyin:pin -->` rules that cannot fit within half of `max_tokens` (V3.18)."""
    lines = text.splitlines()
    annotated = _annotate_fenced_lines(lines)
    pin_cap = max(20, max_tokens // 2)
    used = 0
    omitted = 0
    for ln, fenced in annotated:
        if is_pinned_rule_line(ln, inside_fence=fenced):
            cost = estimate_tokens(ln)
            if used + cost <= pin_cap:
                used += cost
            else:
                omitted += 1
    return omitted


def diff_rule_lines(before: str, after: str) -> list[str]:
    """Return redacted summary of added/removed rule lines between two Rules.md snapshots (V3.22)."""
    redactor = get_redactor()
    before_set = {ln.strip() for ln in before.splitlines() if ln.strip().startswith("- ")}
    after_set = {ln.strip() for ln in after.splitlines() if ln.strip().startswith("- ")}
    changes = [f"+ {redactor.redact(ln)}" for ln in sorted(after_set - before_set)]
    changes.extend(f"- {redactor.redact(ln)}" for ln in sorted(before_set - after_set))
    return changes


def check_brain_hygiene_notices(brain: BrainStore) -> list[str]:
    """Return read-only hygiene notices for oversized Brain files or omitted pinned rules (V3.22)."""
    notices: list[str] = []
    for rel_path, cap in BRAIN_TOKEN_CAPS.items():
        if not brain.exists(rel_path):
            continue
        raw = brain.read_text(rel_path)
        toks = estimate_tokens(raw)
        if toks > cap:
            notices.append(f"{rel_path} exceeds cap ({toks}/{cap} tokens).")
        if rel_path == "Rules.md":
            omitted_pins = count_omitted_pinned_rules(raw, cap)
            if omitted_pins > 0:
                notices.append(
                    f"Rules.md has {omitted_pins} pinned rule(s) exceeding the 50% pin budget."
                )
    return notices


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


@dataclass(frozen=True, slots=True)
class GraduatedLinterRule:
    """Syntactically detectable rule graduated out of Rules.md into deterministic checks."""

    rule_id: str
    pattern: str
    message: str
    tool: str
    path_glob: str


_SYNTACTIC_PATTERNS: Final[tuple[tuple[str, str, str, str], ...]] = (
    ("encoding='utf-8'", "missing-utf8-encoding", r"\.(?:read_text|write_text)\([^)]*\)", "ruff"),
    ("shell=True", "forbid-shell-true", r"shell\s*=\s*True", "ast-grep"),
    ("utcnow", "forbid-datetime-utcnow", r"datetime\.utcnow\s*\(", "ast-grep"),
    ("except:", "forbid-bare-except", r"^\s*except\s*:", "ruff"),
    ("console.log", "forbid-console-log", r"console\.log\s*\(", "ast-grep"),
)


def graduate_rule_to_linter(
    brain: BrainStore,
    *,
    gate: str,
    error_summary: str,
    path_glob: str = "**",
) -> GraduatedLinterRule | None:
    """Graduate syntactically detectable recurring errors into deterministic rules & prune prose."""
    lowered = error_summary.lower()
    matched: tuple[str, str, str, str] | None = None
    for needle, rid, pat, tool in _SYNTACTIC_PATTERNS:
        if needle.lower() in lowered:
            matched = (needle, rid, pat, tool)
            break
    if matched is None:
        return None

    _needle, rid, pat, tool = matched
    rule = GraduatedLinterRule(
        rule_id=rid,
        pattern=pat,
        message=f"[{gate}] {error_summary[:140]}",
        tool=tool,
        path_glob=path_glob,
    )

    existing_rules: list[dict[str, str]] = []
    if brain.exists(GRADUATED_RULES_FILE):
        try:
            loaded = json.loads(brain.read_text(GRADUATED_RULES_FILE))
            if isinstance(loaded, list):
                existing_rules = [x for x in loaded if isinstance(x, dict)]
        except (json.JSONDecodeError, ValueError):
            existing_rules = []

    if not any(r.get("rule_id") == rid for r in existing_rules):
        existing_rules.append(
            {
                "rule_id": rule.rule_id,
                "pattern": rule.pattern,
                "message": rule.message,
                "tool": rule.tool,
                "path_glob": rule.path_glob,
            }
        )
        brain.write_text(GRADUATED_RULES_FILE, json.dumps(existing_rules, indent=2) + "\n")

    return rule


def decay_stale_rules(brain: BrainStore, *, max_idle_tasks: int = 25) -> int:
    """Increment idle counters and evict auto-learned rules that have not triggered recently."""
    if not brain.exists(LESSON_COUNTS_FILE):
        return 0
    try:
        raw_map = json.loads(brain.read_text(LESSON_COUNTS_FILE))
    except (json.JSONDecodeError, ValueError):
        return 0
    if not isinstance(raw_map, dict):
        return 0

    evicted_fps: set[str] = set()
    updated_map: dict[str, Any] = {}
    for fp, val in raw_map.items():
        if isinstance(val, dict):
            idle = int(val.get("tasks_since_seen", 0)) + 1
            if idle > max_idle_tasks and int(val.get("hits_prevented", 0)) == 0:
                evicted_fps.add(str(fp))
                continue
            entry = dict(val)
            entry["tasks_since_seen"] = idle
            updated_map[str(fp)] = entry
        else:
            updated_map[str(fp)] = val

    brain.write_text(LESSON_COUNTS_FILE, json.dumps(updated_map, indent=2, sort_keys=True) + "\n")
    if evicted_fps and brain.exists("Rules.md"):
        actor = UserActor(name="brain-hygiene", channel="api")
        lines = brain.read_text("Rules.md").splitlines()
        kept = [ln for ln in lines if not any(f"fp:{fp}" in ln for fp in evicted_fps)]
        if len(kept) != len(lines):
            brain.write_protected("Rules.md", "\n".join(kept).rstrip() + "\n", actor=actor)
    return len(evicted_fps)


def write_scoped_agent_rule(
    repo_root: Path,
    *,
    slug: str,
    rule_text: str,
    globs: Sequence[str],
) -> Path:
    """Write a glob-scoped rule file under `<repo_root>/.agents/rules/<slug>.md`."""
    safe_slug = re.sub(r"[^a-z0-9_-]+", "-", slug.strip().lower()).strip("-") or "scoped-rule"
    rules_dir = repo_root / ".agents" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    target = rules_dir / f"{safe_slug}.md"
    globs_json = json.dumps([g.strip() for g in globs if g.strip()])
    bullet = rule_text.strip()
    if not bullet.startswith("- "):
        bullet = f"- {bullet}"
    content = f"---\nglobs: {globs_json}\n---\n\n# Scoped Rules ({safe_slug})\n\n{bullet}\n"
    if target.is_file():
        existing = target.read_text(encoding="utf-8", errors="replace")
        if bullet.lower() not in existing.lower():
            content = existing.rstrip() + "\n" + bullet + "\n"
        else:
            return target
    target.write_text(content, encoding="utf-8", newline="\n")
    return target


def evaluate_graduated_rules(
    brain: BrainStore,
    repo_root: Path,
    changed_files: Sequence[str],
) -> list[str]:
    """Execute persisted `graduated_rules.json` regex checks over changed files (0 tokens)."""
    if not brain.exists(GRADUATED_RULES_FILE) or not changed_files:
        return []
    try:
        loaded = json.loads(brain.read_text(GRADUATED_RULES_FILE))
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(loaded, list):
        return []

    violations: list[str] = []
    for raw_rule in loaded:
        if not isinstance(raw_rule, dict):
            continue
        rid = str(raw_rule.get("rule_id") or "graduated-rule")
        pat_str = str(raw_rule.get("pattern") or "")
        glob = str(raw_rule.get("path_glob") or "**")
        msg = str(raw_rule.get("message") or rid)
        if not pat_str:
            continue
        try:
            pat = re.compile(pat_str, re.MULTILINE)
        except re.error:
            continue
        for rel in changed_files:
            norm = rel.replace("\\", "/").lstrip("./")
            if glob != "**" and not fnmatch.fnmatch(norm, glob):
                continue
            fpath = repo_root / norm
            if not fpath.is_file():
                continue
            text = fpath.read_text(encoding="utf-8", errors="replace")
            if pat.search(text):
                violations.append(f"[{rid}] {norm}: {msg}")
    return violations


def record_verified_lesson(
    brain: BrainStore,
    *,
    failure_fingerprint: str,
    gate: str,
    error_summary: str,
    fix_summary: str,
    auto_promote_rule: bool = False,
    on_proposal: Callable[[str], None] | None = None,
    module_key: str | None = None,
    path_glob: str = "**",
    require_cross_module: bool = False,
    repo_root: Path | None = None,
) -> tuple[bool, bool]:
    """Record a verified fix lesson in Lessons.md; promote/graduate on verified recurrence.

    Returns `(lesson_added_or_updated, promoted_or_proposed)`.
    """
    brain.scaffold()
    fp = failure_fingerprint.strip() or sha256_hex(f"{gate}|{error_summary}")[:16]

    meta_map: dict[str, Any] = {}
    if brain.exists(LESSON_COUNTS_FILE):
        try:
            raw_map = json.loads(brain.read_text(LESSON_COUNTS_FILE))
            if isinstance(raw_map, dict):
                meta_map = dict(raw_map)
        except (json.JSONDecodeError, ValueError):
            meta_map = {}

    prev_raw = meta_map.get(fp)
    if isinstance(prev_raw, dict):
        prev_count = int(prev_raw.get("count", 0))
        prev_mods = [str(m) for m in prev_raw.get("modules", []) if isinstance(m, str)]
    elif isinstance(prev_raw, int):
        prev_count = prev_raw
        prev_mods = []
    else:
        prev_count = 0
        prev_mods = []

    new_count = prev_count + 1
    if module_key and module_key not in prev_mods:
        prev_mods.append(module_key)

    meta_map[fp] = {
        "count": new_count,
        "modules": prev_mods,
        "gate": gate,
        "path_glob": path_glob,
        "hits_prevented": int(prev_raw.get("hits_prevented", 0)) if isinstance(prev_raw, dict) else 0,
        "tasks_since_seen": 0,
    }
    brain.write_text(LESSON_COUNTS_FILE, json.dumps(meta_map, indent=2, sort_keys=True) + "\n")

    clean_err = " ".join(error_summary.split())[:140]
    clean_fix = " ".join(fix_summary.split())[:140]
    lesson_line = f"- [{gate}] Avoid `{clean_err}` -> {clean_fix}"

    existing = brain.read_text(LESSONS_FILE) if brain.exists(LESSONS_FILE) else "# Lessons Learned\n"
    if lesson_line.lower() not in existing.lower():
        updated = existing.rstrip() + "\n" + lesson_line + "\n"
        brain.write_text(LESSONS_FILE, updated)

    recurrence_met = (len(prev_mods) >= 2) if require_cross_module else (new_count >= 2)
    promoted = False
    if recurrence_met:
        graduated = graduate_rule_to_linter(
            brain, gate=gate, error_summary=clean_err, path_glob=path_glob
        )
        if graduated is not None:
            meta_map[fp]["graduated_to_linter"] = True
            brain.write_text(
                LESSON_COUNTS_FILE, json.dumps(meta_map, indent=2, sort_keys=True) + "\n"
            )
            promoted = True
        rule_text = f"[{gate}] [scope:{path_glob}] {clean_fix} (learned: {clean_err})"
        if auto_promote_rule and graduated is None:
            if repo_root is not None and path_glob.strip() and path_glob.strip() != "**":
                write_scoped_agent_rule(
                    repo_root,
                    slug=f"{gate}-{fp[:8]}",
                    rule_text=rule_text,
                    globs=[path_glob],
                )
            else:
                actor = UserActor(name="brain-auto-learner", channel="api")
                rules_raw = brain.read_text("Rules.md") if brain.exists("Rules.md") else "# Rules\n"
                bullet = f"- {rule_text}"
                if bullet.lower() not in rules_raw.lower():
                    # NEVER write timestamps into Zone A Rules.md (preserves KV prefix cache purity)
                    brain.write_protected(
                        "Rules.md",
                        rules_raw.rstrip() + f"\n{bullet}\n",
                        actor=actor,
                    )
            promoted = True
        elif auto_promote_rule and graduated is not None:
            # Graduated rule is enforced deterministically via graduated_rules.json;
            # never pollute Zone A Rules.md with volatile timestamps or duplicate prose.
            promoted = True
        elif on_proposal is not None and not promoted:
            on_proposal(rule_text)
            promoted = True

    prune_brain_files(brain)
    return True, promoted
