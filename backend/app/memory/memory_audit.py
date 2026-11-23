"""Strictly read-only 0-LLM TR/EN Brain Memory Contradiction & Duplicate Auditor (V8-P2)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel
from app.memory.brain_store import BrainStore
from app.memory.context_builder import lint_zone_a_prefix
from app.memory.lesson_store import LessonStore
from app.memory.passage_retriever import is_sensitive_path, tokenize_bilingual

__all__ = [
    "AuditFinding",
    "AuditFindingKind",
    "MemoryAuditReport",
    "audit_brain_memory",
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

_WIKILINK_RE: Final[re.Pattern[str]] = re.compile(r"\[\[([^\]|#]+?)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_MD_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_FENCED_CODE_RE: Final[re.Pattern[str]] = re.compile(r"```.*?```", re.DOTALL)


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


def _strip_fenced_code(text: str) -> str:
    return _FENCED_CODE_RE.sub("", text)


def _extract_statements(text: str, source_label: str) -> list[tuple[str, str, set[str]]]:
    """Extract non-heading bullet/sentence statements with their bilingual token sets."""
    cleaned = _strip_fenced_code(text)
    stmts: list[tuple[str, str, set[str]]] = []
    for idx, raw in enumerate(cleaned.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("<!--"):
            continue
        toks = set(tokenize_bilingual(line))
        if len(toks) < 2:
            continue
        stmts.append((f"{source_label}:{idx}", line, toks))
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
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    cleaned = _strip_fenced_code(text)

    for m in _WIKILINK_RE.finditer(cleaned):
        target = m.group(1).strip()
        if not target:
            continue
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

    return findings


def audit_brain_memory(
    repo_root: Path,
    brain: BrainStore,
    lesson_store: LessonStore | None = None,
    *,
    strict: bool = True,
) -> MemoryAuditReport:
    """Run strictly read-only 0-LLM audit over Brain files, scoped rules, and LessonStore."""
    findings: list[AuditFinding] = []
    statements: list[tuple[str, str, set[str]]] = []
    files_scanned = 0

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
            if not is_sensitive_path(md)
        )

    for fpath, label in target_files:
        if is_sensitive_path(fpath):
            continue
        try:
            raw = fpath.read_text(encoding="utf-8")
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

        files_scanned += 1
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

        findings.extend(
            _check_broken_refs(
                raw,
                source_path=fpath,
                source_label=label,
                repo_root=repo_root,
                brain_root=brain.root,
            )
        )
        statements.extend(_extract_statements(raw, label))

    # Pairwise contradiction & near-duplicate scan
    n = len(statements)
    for i in range(n):
        loc_a, text_a, toks_a = statements[i]
        pol_a = _status_polarity(toks_a)
        subj_a = _subject_tokens(toks_a)
        for j in range(i + 1, n):
            loc_b, text_b, toks_b = statements[j]
            pol_b = _status_polarity(toks_b)
            subj_b = _subject_tokens(toks_b)

            # 1. TR/EN status contradiction on overlapping subjects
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

            # 2. Near-duplicate (containment >= 0.80 or Jaccard >= 0.65)
            inter = len(toks_a & toks_b)
            if inter == 0:
                continue
            union = len(toks_a | toks_b)
            min_len = min(len(toks_a), len(toks_b))
            jaccard = inter / union if union > 0 else 0.0
            containment = inter / min_len if min_len > 0 else 0.0
            if (min_len >= 3 and containment >= 0.80) or jaccard >= 0.65:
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

    # LessonStore checks (strictly read-only inspection)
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
    )
