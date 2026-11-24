"""Strictly read-only 0-LLM TR/EN Brain Memory Contradiction, Link & Duplicate Auditor (V3.22)."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel
from app.memory.brain_hygiene import count_omitted_pinned_rules
from app.memory.brain_store import BrainStore
from app.memory.context_builder import ROOT_RULES_MAX_TOKENS, lint_zone_a_prefix
from app.memory.lesson_store import LessonStore
from app.memory.passage_retriever import (
    is_private_or_untrusted_note,
    is_sensitive_path,
    normalize_bilingual_text,
    tokenize_bilingual,
)

__all__ = [
    "AuditFinding",
    "AuditFindingKind",
    "MemoryAuditReport",
    "audit_brain_memory",
    "parse_iso_datetime_safe",
]

AuditFindingKind = Literal[
    "status_contradiction",
    "near_duplicate",
    "broken_reference",
    "stale_anchor",
    "dead_weight",
    "cache_lint",
    "read_error",
]

_POSITIVE_STATUS: Final[frozenset[str]] = frozenset(
    {
        "verified",
        "calisiyor",
        "calisiy",
        "tamamlandi",
        "tamamland",
        "resolved",
        "active",
        "working",
        "passing",
        "passed",
        "fixed",
    }
)
_NEGATIVE_STATUS: Final[frozenset[str]] = frozenset(
    {
        "failed",
        "bozuk",
        "hatali",
        "broken",
        "pending",
        "bekliyor",
        "bekliy",
        "deprecated",
        "failing",
        "disabled",
    }
)

_ARCHIVE_TEMPLATE_DIRS: Final[frozenset[str]] = frozenset(
    {"archive", "archives", "arsiv", "arsivler", "templates", "template", "sablon", "sablonlar"}
)
_LEADING_NON_LETTERS_RE: Final[re.Pattern[str]] = re.compile(r"^[\W\d_]+")
_WIKILINK_RE: Final[re.Pattern[str]] = re.compile(r"\[\[([^\]|#]+?)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_MD_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_FENCE_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_HTML_COMMENT_RE: Final[re.Pattern[str]] = re.compile(r"<!--.*?-->", re.DOTALL)
_OBSIDIAN_COMMENT_RE: Final[re.Pattern[str]] = re.compile(r"%%.*?%%", re.DOTALL)
_TZ_OFFSET_RE: Final[re.Pattern[str]] = re.compile(r"([+-])(\d{2}):?(\d{2})$")


def parse_iso_datetime_safe(raw: str) -> datetime | None:
    """Parse ISO-8601 timestamps including `+0300` / `+03:00` / `Z`, rejecting invalid offsets (V3.22)."""
    s = raw.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    else:
        m = _TZ_OFFSET_RE.search(s)
        if m is not None:
            hh, mm = int(m.group(2)), int(m.group(3))
            if hh > 23 or mm > 59:
                return None
            if ":" not in m.group(0):
                s = s[: m.start()] + f"{m.group(1)}{m.group(2)}:{m.group(3)}"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _is_archive_or_template_path(path: Path) -> bool:
    for part in path.parts:
        stripped = _LEADING_NON_LETTERS_RE.sub("", normalize_bilingual_text(part))
        if stripped in _ARCHIVE_TEMPLATE_DIRS:
            return True
    return False


def _blank_inline_backticks(line: str) -> str:
    """Blank balanced inline backtick spans while respecting backslash-escaped ticks (V3.22)."""
    if "`" not in line:
        return line
    runs: list[tuple[int, int]] = [m.span() for m in re.finditer(r"`+", line)]
    n_runs = len(runs)
    openers = [0] * n_runs
    closer: list[int | None] = [None] * n_runs
    later: dict[int, int] = {}
    for idx in range(n_runs - 1, -1, -1):
        start, stop = runs[idx]
        before = start
        while before > 0 and line[before - 1] == "\\":
            before -= 1
        opener = start + (start - before) % 2
        openers[idx] = opener
        closer[idx] = later.get(stop - opener)
        later[stop - start] = idx
    parts: list[str] = []
    kept = 0
    for idx, opener in enumerate(openers):
        end_idx = closer[idx]
        if end_idx is not None and opener >= kept:
            stop = runs[end_idx][1]
            parts.append(line[kept:opener])
            parts.append(" " * (stop - opener))
            kept = stop
    parts.append(line[kept:])
    return "".join(parts)


def _strip_code_and_comments(text: str) -> str:
    """Strip fenced code blocks, inline backticks, HTML comments & Obsidian comments (V3.22)."""
    out_lines: list[str] = []
    fence: str | None = None
    for ln in text.splitlines():
        m = _FENCE_LINE_RE.match(ln)
        if fence is not None:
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
            continue
        out_lines.append(_blank_inline_backticks(ln))
    joined = "\n".join(out_lines)
    joined = _HTML_COMMENT_RE.sub("", joined)
    return _OBSIDIAN_COMMENT_RE.sub("", joined)


class AuditFinding(FrozenModel):
    """Single read-only Brain memory audit finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: AuditFindingKind
    severity: Literal["warning", "error"] = "warning"
    location: str
    detail: str


class MemoryAuditReport(FrozenModel):
    """Aggregate read-only audit report for Brain memory health."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    healthy: bool
    files_scanned: int = Field(default=0, ge=0)
    findings: list[AuditFinding] = Field(default_factory=list)
    linked_pairs_skipped: int = Field(default=0, ge=0)
    hidden_targets_skipped: int = Field(default=0, ge=0)


def _extract_statements(text: str, source_label: str) -> list[tuple[str, str, str, set[str]]]:
    """Extract non-heading bullet/sentence statements with `(source_label, loc, line, tokens)`."""
    cleaned = _strip_code_and_comments(text)
    stmts: list[tuple[str, str, str, set[str]]] = []
    for idx, raw in enumerate(cleaned.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        toks = set(tokenize_bilingual(line))
        if len(toks) < 2:
            continue
        stmts.append((source_label, f"{source_label}:{idx}", line, toks))
    return stmts


def _status_polarity(tokens: set[str]) -> Literal["pos", "neg", "mixed", "none"]:
    has_pos = bool(tokens & _POSITIVE_STATUS)
    has_neg = bool(tokens & _NEGATIVE_STATUS)
    if has_pos and has_neg:
        return "mixed"
    if has_pos:
        return "pos"
    if has_neg:
        return "neg"
    return "none"


def _subject_tokens(tokens: set[str]) -> set[str]:
    return tokens - _POSITIVE_STATUS - _NEGATIVE_STATUS


def _check_broken_refs(
    text: str,
    *,
    source_path: Path,
    source_label: str,
    repo_root: Path,
    brain_root: Path,
) -> tuple[list[AuditFinding], set[str], int]:
    """Return `(broken_findings, resolved_link_targets, hidden_targets_skipped)`."""
    findings: list[AuditFinding] = []
    linked_targets: set[str] = set()
    hidden_skipped = 0
    cleaned = _strip_code_and_comments(text)

    for m in _WIKILINK_RE.finditer(cleaned):
        target = m.group(1).strip()
        if not target:
            continue
        target_path = Path(target)
        if is_sensitive_path(target_path) or _is_archive_or_template_path(target_path):
            hidden_skipped += 1
            continue
        linked_targets.add(normalize_bilingual_text(target_path.stem))
        candidates = [
            brain_root / target,
            brain_root / f"{target}.md",
            repo_root / target,
            repo_root / f"{target}.md",
            source_path.parent / target,
            source_path.parent / f"{target}.md",
        ]
        if not any(c.exists() for c in candidates):
            findings.append(
                AuditFinding(
                    kind="broken_reference",
                    severity="warning",
                    location=source_label,
                    detail=f"Broken wikilink [[{target}]] — target file not found.",
                )
            )

    for m in _MD_LINK_RE.finditer(cleaned):
        href = m.group(1).strip().split("#", 1)[0]
        if not href or href.startswith(("http://", "https://", "mailto:", "file://", "#")):
            continue
        href_path = Path(href)
        if is_sensitive_path(href_path) or _is_archive_or_template_path(href_path):
            hidden_skipped += 1
            continue
        linked_targets.add(normalize_bilingual_text(href_path.stem))
        candidates = [
            source_path.parent / href,
            brain_root / href,
            repo_root / href,
        ]
        if not any(c.exists() for c in candidates):
            findings.append(
                AuditFinding(
                    kind="broken_reference",
                    severity="warning",
                    location=source_label,
                    detail=f"Broken markdown link ({href}) — target file not found.",
                )
            )

    return findings, linked_targets, hidden_skipped


def audit_brain_memory(
    repo_root: Path,
    brain: BrainStore,
    lesson_store: LessonStore | None = None,
    *,
    strict: bool = True,
) -> MemoryAuditReport:
    """Run strictly read-only 0-LLM audit over Brain files, scoped rules, and LessonStore (V3.22)."""
    findings: list[AuditFinding] = []
    statements: list[tuple[str, str, str, set[str]]] = []
    links_by_label: dict[str, set[str]] = {}
    stem_by_label: dict[str, str] = {}
    files_scanned = 0
    hidden_targets_skipped = 0

    target_files: list[tuple[Path, str]] = []
    for name in ("Rules.md", "Threads.md", "Last-Session.md", "Lessons.md", "Core.md"):
        p = brain.root / name
        if p.exists():
            target_files.append((p, name))

    scoped_dir = repo_root / ".agents" / "rules"
    if scoped_dir.is_dir():
        target_files.extend(
            (md, f".agents/rules/{md.name}")
            for md in sorted(scoped_dir.glob("*.md"))
            if not is_sensitive_path(md) and not _is_archive_or_template_path(md)
        )

    for fpath, label in target_files:
        if is_sensitive_path(fpath) or _is_archive_or_template_path(fpath):
            continue
        try:
            raw = fpath.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            if strict:
                findings.append(
                    AuditFinding(
                        kind="read_error",
                        severity="error",
                        location=label,
                        detail=f"Unreadable Brain file ({fpath}): {exc}",
                    )
                )
            continue

        if is_private_or_untrusted_note(raw):
            continue

        files_scanned += 1
        stem_by_label[label] = normalize_bilingual_text(fpath.stem)

        if label == "Rules.md":
            lint_rep = lint_zone_a_prefix(raw)
            findings.extend(
                AuditFinding(
                    kind="cache_lint",
                    severity="warning",
                    location="Rules.md",
                    detail=warn,
                )
                for warn in lint_rep.warnings
            )
            omitted_pins = count_omitted_pinned_rules(raw, ROOT_RULES_MAX_TOKENS)
            if omitted_pins > 0:
                findings.append(
                    AuditFinding(
                        kind="cache_lint",
                        severity="warning",
                        location="Rules.md",
                        detail=(
                            f"pinned_rule_overflow: {omitted_pins} pinned rule(s) "
                            "exceed half of opening budget."
                        ),
                    )
                )

        ref_findings, out_links, hidden_cnt = _check_broken_refs(
            raw,
            source_path=fpath,
            source_label=label,
            repo_root=repo_root,
            brain_root=brain.root,
        )
        findings.extend(ref_findings)
        links_by_label[label] = out_links
        hidden_targets_skipped += hidden_cnt
        statements.extend(_extract_statements(raw, label))

    linked_pairs_skipped = 0
    n = len(statements)
    for i in range(n):
        lbl_a, loc_a, text_a, toks_a = statements[i]
        pol_a = _status_polarity(toks_a)
        subj_a = _subject_tokens(toks_a)
        for j in range(i + 1, n):
            lbl_b, loc_b, text_b, toks_b = statements[j]
            pol_b = _status_polarity(toks_b)
            subj_b = _subject_tokens(toks_b)

            if (pol_a == "pos" and pol_b == "neg") or (pol_a == "neg" and pol_b == "pos"):
                overlap = subj_a & subj_b
                if overlap:
                    findings.append(
                        AuditFinding(
                            kind="status_contradiction",
                            severity="error",
                            location=f"{loc_a} <-> {loc_b}",
                            detail=(
                                f"Contradictory status on {sorted(overlap)[:4]}: "
                                f"{text_a[:70]!r} vs {text_b[:70]!r}"
                            ),
                        )
                    )
                    continue

            inter = len(toks_a & toks_b)
            if inter == 0:
                continue
            union = len(toks_a | toks_b)
            min_len = min(len(toks_a), len(toks_b))
            jaccard = inter / union if union > 0 else 0.0
            containment = inter / min_len if min_len > 0 else 0.0
            if (min_len >= 3 and containment >= 0.80) or jaccard >= 0.65:
                # V3.18: Linked summary/detail notes are not duplicates!
                if lbl_a != lbl_b and (
                    stem_by_label.get(lbl_b, "") in links_by_label.get(lbl_a, set())
                    or stem_by_label.get(lbl_a, "") in links_by_label.get(lbl_b, set())
                ):
                    linked_pairs_skipped += 1
                    continue
                findings.append(
                    AuditFinding(
                        kind="near_duplicate",
                        severity="warning",
                        location=f"{loc_a} <-> {loc_b}",
                        detail=(
                            f"Near-duplicate statements (jaccard={jaccard:.2f}, "
                            f"containment={containment:.2f}): {text_a[:60]!r}"
                        ),
                    )
                )

    if lesson_store is not None:
        from app.memory.lesson_store import compute_symbol_sha256

        for lesson in lesson_store.list_lessons(status="confirmed"):
            for anchor in lesson.ast_anchors:
                cur_sha = compute_symbol_sha256(repo_root / anchor.file_rel, anchor.symbol_name)
                if cur_sha is None or (anchor.symbol_sha256 and cur_sha != anchor.symbol_sha256):
                    findings.append(
                        AuditFinding(
                            kind="stale_anchor",
                            severity="warning",
                            location=f"lesson:{lesson.slug}",
                            detail=(
                                f"CoReMem AST anchor {anchor.file_rel}::{anchor.symbol_name} "
                                "no longer matches disk."
                            ),
                        )
                    )
                    break

        findings.extend(
            AuditFinding(
                kind="dead_weight",
                severity="warning",
                location=f"usage:{dead.item_id}",
                detail=(
                    f"Injected {dead.injections} times with 0 citations/ok verdicts "
                    "(candidate for demotion)."
                ),
            )
            for dead in lesson_store.find_dead_weight()
        )

    healthy = not any(f.severity == "error" for f in findings)
    return MemoryAuditReport(
        healthy=healthy,
        files_scanned=files_scanned,
        findings=findings,
        linked_pairs_skipped=linked_pairs_skipped,
        hidden_targets_skipped=hidden_targets_skipped,
    )
