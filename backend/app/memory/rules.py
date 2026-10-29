"""Rules persistence, similarity detection, capping, scoping, and archiving."""

from __future__ import annotations

import difflib
import re
import string
import threading
import unicodedata
from collections.abc import Collection, Sequence
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Final

from pydantic import Field, ValidationError

from app.core.errors import NotFoundError, PolicyViolation, ValidationFailure
from app.core.types import FrozenModel
from app.memory.actor import UserActor, require_user
from app.memory.brain_store import BrainStore

RULE_CAP: Final[int] = 60
SIMILARITY_THRESHOLD: Final[float] = 0.85
ARCHIVE_REL: Final[str] = "knowledge/rules-archive.md"
RULES_REL: Final[str] = "Rules.md"

SCOPE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_.:-]{1,40}$")
ARCHIVE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^- \[R-(\d{3,4})\]")
RULE_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^- \[(?P<rule_id>R-\d{3,4})\] "
    r"\*\*Rule:\*\* (?P<text>.+?) "
    r"\*\*Reason:\*\*(?: (?P<reason>.*?)|) "
    r"\*\*Scope:\*\* (?P<scope>[a-z0-9_.:-]+) "
    r"\*\*Source:\*\* (?P<source>user|approved-proposal) "
    r"\*\*Added:\*\* (?P<added>\d{4}-\d{2}-\d{2})$"
)


class RuleSource(StrEnum):
    """Origin of a project rule."""

    USER = "user"
    APPROVED_PROPOSAL = "approved-proposal"


class Rule(FrozenModel):
    """An immutable project-specific invariant or guideline."""

    rule_id: str = Field(pattern=r"^R-\d{3,4}$")
    text: str = Field(min_length=1, max_length=500)
    reason: str = Field(default="", max_length=500)
    scope: str = Field(default="all", pattern=r"^[a-z0-9_.:-]{1,40}$")
    source: RuleSource
    added: date


def sanitize_rule_text(value: str) -> str:
    """NFKC-normalize, strip markup markers (** and <!-- -->), collapse whitespace."""
    if not value:
        return ""
    norm = unicodedata.normalize("NFKC", value)
    while "**" in norm or "<!--" in norm or "-->" in norm:
        norm = norm.replace("**", "").replace("<!--", "").replace("-->", "")
    return " ".join(norm.split())


def format_rule_line(rule: Rule) -> str:
    """Format rule into its exact canonical markdown line representation."""
    return (
        f"- [{rule.rule_id}] **Rule:** {rule.text} "
        f"**Reason:** {rule.reason} "
        f"**Scope:** {rule.scope} "
        f"**Source:** {rule.source.value} "
        f"**Added:** {rule.added.isoformat()}"
    )


def parse_rule_line(line: str) -> Rule | None:
    """Strictly parse a markdown line into a Rule, or return None."""
    m = RULE_LINE_RE.match(line)
    if not m:
        return None
    try:
        added = date.fromisoformat(m.group("added"))
        reason = (m.group("reason") or "").strip()
        return Rule(
            rule_id=m.group("rule_id"),
            text=m.group("text").strip(),
            reason=reason,
            scope=m.group("scope").strip(),
            source=RuleSource(m.group("source")),
            added=added,
        )
    except (ValueError, ValidationError):
        return None


def parse_rules(markdown: str) -> tuple[list[Rule], list[str]]:
    """Parse active rules in file order and collect malformed candidate lines."""
    rules: list[Rule] = []
    malformed: list[str] = []
    for line in markdown.splitlines():
        if line.startswith("- [R-"):
            rule = parse_rule_line(line)
            if rule is not None:
                rules.append(rule)
            else:
                malformed.append(line)
    return rules, malformed


def normalize_for_similarity(text: str) -> str:
    """Normalize text for similarity matching: casefold, strip punctuation, collapse whitespace."""
    if not text:
        return ""
    folded = text.casefold()
    cleaned = "".join(
        " " if (unicodedata.category(c).startswith("P") or c in string.punctuation) else c
        for c in folded
    )
    return " ".join(cleaned.split())


def similarity(a: str, b: str) -> float:
    """Compute symmetric similarity ratio between two texts in [0.0, 1.0]."""
    na = normalize_for_similarity(a)
    nb = normalize_for_similarity(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    s1, s2 = (na, nb) if na <= nb else (nb, na)
    return float(difflib.SequenceMatcher(None, s1, s2).ratio())


def render_for_prompt(rules: Sequence[Rule]) -> str:
    """Render rules for agent prompt context injection."""
    if not rules:
        return "No active rules."
    lines: list[str] = []
    for r in rules:
        reason_part = f" \u2014 {r.reason}" if r.reason else ""
        lines.append(f"- [{r.rule_id}] {r.text} (scope: {r.scope}){reason_part}")
    return "\n".join(lines)


class RulesStore:
    """Concurrency-safe active rules and archive management backed by BrainStore."""

    def __init__(self, brain: BrainStore) -> None:
        self._brain = brain
        self._lock = threading.Lock()

    def list_active(self, scopes: Collection[str] = ("all",)) -> list[Rule]:
        """Return active rules filtered by scope."""
        if not self._brain.exists(RULES_REL):
            return []
        raw = self._brain.read_text(RULES_REL)
        rules, _ = parse_rules(raw)
        if "all" in scopes:
            return rules
        scope_set = set(scopes)
        return [r for r in rules if r.scope == "all" or r.scope in scope_set]

    def malformed_lines(self) -> list[str]:
        """Return all lines in Rules.md starting with '- [R-' that failed to parse."""
        if not self._brain.exists(RULES_REL):
            return []
        raw = self._brain.read_text(RULES_REL)
        _, malformed = parse_rules(raw)
        return malformed

    def get(self, rule_id: str) -> Rule:
        """Fetch active rule by ID or raise NotFoundError."""
        for r in self.list_active(("all",)):
            if r.rule_id == rule_id:
                return r
        raise NotFoundError(f"active rule not found: {rule_id}")

    def archive_candidates(self, count: int = 10) -> list[Rule]:
        """Return count oldest active rules ordered by (added, rule_id)."""
        rules = self.list_active(("all",))
        rules.sort(key=lambda r: (r.added, r.rule_id))
        return rules[:count]

    def add(
        self,
        text: str,
        *,
        reason: str = "",
        scope: str = "all",
        source: RuleSource,
        actor: UserActor,
    ) -> Rule:
        """Add a new rule after validation, similarity check, and cap enforcement."""
        require_user(actor)

        clean_text = sanitize_rule_text(text)
        if not clean_text:
            raise ValidationFailure("rule text cannot be empty")
        if len(clean_text) > 500:
            raise ValidationFailure(f"rule text length {len(clean_text)} exceeds 500 characters")

        clean_reason = sanitize_rule_text(reason)
        if len(clean_reason) > 500:
            raise ValidationFailure(f"rule reason length {len(clean_reason)} exceeds 500 characters")

        clean_scope = scope.strip().lower() if scope else "all"
        if not SCOPE_RE.match(clean_scope):
            raise ValidationFailure(f"invalid rule scope: {scope!r}")

        with self._lock:
            raw_content = self._brain.read_text(RULES_REL) if self._brain.exists(RULES_REL) else ""
            active_rules, malformed = parse_rules(raw_content)

            for existing in active_rules:
                if similarity(clean_text, existing.text) >= SIMILARITY_THRESHOLD:
                    raise ValidationFailure(
                        f"similar rule exists ({existing.rule_id})",
                        details={"existing": existing.rule_id},
                    )

            if len(active_rules) >= RULE_CAP:
                candidates = [r.rule_id for r in self.archive_candidates(10)]
                raise PolicyViolation(
                    "rule cap reached; archive rules first",
                    details={"archive_candidates": candidates},
                )

            max_num = 0
            for r in active_rules:
                max_num = max(max_num, int(r.rule_id.split("-", 1)[1]))
            for line in malformed:
                m = ARCHIVE_ID_RE.match(line)
                if m:
                    max_num = max(max_num, int(m.group(1)))
            if self._brain.exists(ARCHIVE_REL):
                archive_raw = self._brain.read_text(ARCHIVE_REL)
                for line in archive_raw.splitlines():
                    m = ARCHIVE_ID_RE.match(line)
                    if m:
                        max_num = max(max_num, int(m.group(1)))

            new_id = f"R-{max_num + 1:03d}"
            rule = Rule(
                rule_id=new_id,
                text=clean_text,
                reason=clean_reason,
                scope=clean_scope,
                source=source,
                added=datetime.now(UTC).date(),
            )
            rule_line = format_rule_line(rule)

            if raw_content:
                updated_content = (
                    raw_content if raw_content.endswith("\n") else f"{raw_content}\n"
                ) + f"{rule_line}\n"
            else:
                updated_content = f"# Active rules\n\n{rule_line}\n"

            self._brain.write_protected(RULES_REL, updated_content, actor=actor)
            return rule

    def archive(self, rule_ids: Sequence[str], *, actor: UserActor) -> list[str]:
        """Archive specified active rules by moving lines to rules-archive.md."""
        require_user(actor)
        if not rule_ids:
            return []

        with self._lock:
            if not self._brain.exists(RULES_REL):
                raise NotFoundError("Rules.md does not exist")
            raw_content = self._brain.read_text(RULES_REL)
            active_rules, _ = parse_rules(raw_content)
            active_ids = {r.rule_id for r in active_rules}

            for rid in rule_ids:
                if rid not in active_ids:
                    raise NotFoundError(f"active rule not found: {rid}")

            target_ids = set(rule_ids)
            removed_lines: dict[str, str] = {}
            kept_lines: list[str] = []

            for line in raw_content.splitlines(keepends=True):
                matched_id: str | None = None
                for rid in target_ids:
                    if line.startswith(f"- [{rid}] "):
                        matched_id = rid
                        break
                if matched_id is not None:
                    removed_lines[matched_id] = line.rstrip("\r\n")
                    target_ids.remove(matched_id)
                else:
                    kept_lines.append(line)

            new_rules_content = "".join(kept_lines)

            if self._brain.exists(ARCHIVE_REL):
                archive_content = self._brain.read_text(ARCHIVE_REL)
            else:
                archive_content = "# Archived rules\n\n"
            if archive_content and not archive_content.endswith("\n"):
                archive_content += "\n"

            today_iso = datetime.now(UTC).date().isoformat()
            for rid in rule_ids:
                orig_line = removed_lines[rid]
                archived_line = f"{orig_line} **Archived:** {today_iso}\n"
                archive_content += archived_line

            self._brain.write_protected(ARCHIVE_REL, archive_content, actor=actor)
            self._brain.write_protected(RULES_REL, new_rules_content, actor=actor)
            return list(rule_ids)
