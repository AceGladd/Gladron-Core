"""Hook engine: user correction detection, failure pattern rules, threads & last-session rendering."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal

from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ProposalKind, ProposalStatus
from app.core.errors import AuthError, NotFoundError
from app.core.ids import to_iso_z
from app.core.logging_setup import get_logger
from app.db import models_core, models_ext
from app.db.session import session_scope
from app.memory.actor import UserActor, require_user
from app.memory.brain_store import BrainStore
from app.memory.proposals import ProposalService, ProposalView
from app.memory.rules import RuleSource, RulesStore, sanitize_rule_text

__all__ = [
    "FAILURE_PATTERN_MIN_COUNT",
    "FAILURE_PATTERN_MIN_MODULES",
    "USER_ORIGIN",
    "AttemptFacts",
    "CorrectionHit",
    "CorrectionKind",
    "CorrectionOutcome",
    "HookEngine",
    "ModuleFacts",
    "detect_correction",
    "normalize_tr",
    "render_last_session",
    "render_threads",
]

_logger = get_logger("app.memory.hook_engine")

FAILURE_PATTERN_MIN_COUNT: Final[int] = 3
FAILURE_PATTERN_MIN_MODULES: Final[int] = 2
USER_ORIGIN: Final[str] = "user_chat"

TR_NEVER_RE: Final[re.Pattern[str]] = re.compile(r"\b(asla|sak\u0131n|bir daha)\b")
EN_NEVER_RE: Final[re.Pattern[str]] = re.compile(r"\b(never|do not ever)\b")

TR_ALWAYS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(her zaman|daima|art\u0131k hep|bundan sonra|tercih ediyorum|tercihim)\b"
)
EN_ALWAYS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(always|from now on|every time you|i prefer)\b"
)

TR_AVOID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(b\u00f6yle yapma|olmas\u0131n|\u00f6yle de\u011fil|"
    r"istemiyorum|demi\u015ftim|s\u00f6ylemi\u015ftim)\b|"
    r"\byanl\u0131\u015f\s+(?:anlad\u0131n|yapt\u0131n|oldu|olmu\u015f|yazd\u0131n|s\u00f6yledin)\b|"
    r"\b(yapma|etme|kullanma|ekleme|silme|yazma|koyma)(?:y\u0131n|yin|yiniz)?\b"
)
EN_AVOID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(don['\u2019]?t|do not|please avoid|that['\u2019]?s wrong|you got it wrong|i told you)\b|"
    r"\bstop\s+(?:using|doing|adding|writing)\b"
)
_OPT_OUT_RE: Final[re.Pattern[str]] = re.compile(r"\[(?:kaydetme|nosave)\]", re.IGNORECASE)


def normalize_tr(text: str) -> str:
    """NFKC normalize, lowercase, remove combining dot above (\\u0307), and collapse whitespace."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text).lower()
    norm = norm.replace("\u0307", "")
    return " ".join(norm.split())


class CorrectionKind(StrEnum):
    """Categorization of actionable user corrections."""

    NEVER = "never"
    ALWAYS = "always"
    AVOID = "avoid"


@dataclass(frozen=True, slots=True)
class CorrectionHit:
    """Matched correction with classification, language, and original statement."""

    kind: CorrectionKind
    language: Literal["en", "tr"]
    statement: str


def detect_correction(text: str) -> CorrectionHit | None:
    """Scan first 2000 characters for actionable user corrections in English or Turkish (V3.22)."""
    if not text or _OPT_OUT_RE.search(text):
        return None

    raw_chunk = text[:2000]
    sentences = re.findall(r"[^.!?\n]+[.!?\n]?", raw_chunk)

    patterns = [
        (CorrectionKind.NEVER, TR_NEVER_RE, EN_NEVER_RE),
        (CorrectionKind.ALWAYS, TR_ALWAYS_RE, EN_ALWAYS_RE),
        (CorrectionKind.AVOID, TR_AVOID_RE, EN_AVOID_RE),
    ]

    for s in sentences:
        s_stripped = s.strip()
        if not s_stripped or s_stripped.endswith("?"):
            continue

        norm = normalize_tr(s_stripped)
        statement = s_stripped[:300]

        for kind, tr_pat, en_pat in patterns:
            if tr_pat.search(norm):
                return CorrectionHit(kind=kind, language="tr", statement=statement)
            if en_pat.search(norm):
                return CorrectionHit(kind=kind, language="en", statement=statement)

    return None


@dataclass(frozen=True, slots=True)
class CorrectionOutcome:
    """Outcome of attempting to handle a potential user correction."""

    status: Literal["ignored", "no_match", "proposal_created", "proposal_exists", "rule_saved"]
    proposal_id: str | None
    rule_id: str | None
    hit: CorrectionHit | None


@dataclass(frozen=True, slots=True)
class ModuleFacts:
    """Execution facts and metadata for a single project module."""

    order_index: int
    title: str
    kind: str
    status: str
    code_attempts: int
    files: tuple[str, ...]
    summary: str
    open_questions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AttemptFacts:
    """Execution facts for a single code attempt."""

    number: int
    ladder_level: int
    passed: bool | None
    failure_fingerprint: str | None
    adapter: str | None
    finished_at: str | None


def render_threads(modules: Sequence[ModuleFacts]) -> str:
    """Render deterministic Threads.md markdown document."""
    if not modules:
        return "# Threads\n\n_No completed modules yet._\n"

    passed_modules = sorted(
        [m for m in modules if m.status == "PASSED"],
        key=lambda m: m.order_index,
    )

    lines: list[str] = ["# Threads", "", "## Completed modules"]
    for m in passed_modules:
        files_str = ", ".join(m.files) if m.files else "none"
        summary_str = m.summary if m.summary else "none"
        lines.append(f"- Module {m.order_index} \u2014 {m.title} [PASSED]")
        lines.append(f"  Files: {files_str}")
        lines.append(f"  Summary: {summary_str}")

    open_modules = sorted(
        [m for m in modules if m.status in ("HALTED", "DIRTY", "IN_PROGRESS")],
        key=lambda m: m.order_index,
    )

    open_questions: list[str] = []
    for m in modules:
        open_questions.extend(f"- Question (module {m.order_index}): {q}" for q in m.open_questions)
    open_questions.sort()

    lines.extend(["", "## Open issues"])
    open_lines: list[str] = [
        f"- Module {m.order_index} \u2014 {m.title} [{m.status}]" for m in open_modules
    ] + open_questions

    if open_lines:
        lines.extend(open_lines)
    else:
        lines.append("None.")

    return "\n".join(lines) + "\n"


def render_last_session(
    project_name: str,
    module: ModuleFacts | None,
    attempts: Sequence[AttemptFacts],
) -> str:
    """Render deterministic Last-Session.md markdown document."""
    lines: list[str] = ["# Last session", "", f"Project: {project_name}"]
    if module is None:
        lines.extend(["", "_No session recorded yet._"])
        return "\n".join(lines) + "\n"

    lines.append(f"Module: {module.order_index} \u2014 {module.title} [{module.status}]")
    lines.append(f"Code attempts: {module.code_attempts}/5")
    lines.extend(["", "## Attempts"])

    sorted_attempts = sorted(attempts, key=lambda a: a.number)
    for a in sorted_attempts:
        outcome = "passed" if a.passed is True else ("failed" if a.passed is False else "pending")
        adapter_str = a.adapter if a.adapter else "none"
        fp_str = a.failure_fingerprint[:8] if a.failure_fingerprint else "none"
        lines.append(
            f"- #{a.number} level {a.ladder_level} \u2014 {outcome} \u2014 adapter {adapter_str} "
            f"\u2014 fingerprint {fp_str}"
        )

    return "\n".join(lines) + "\n"


class HookEngine:
    """Orchestrator hooks for session start, user corrections, failure patterns, and module completion."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        brain_for: Callable[[str], BrainStore],
        proposals: ProposalService,
        scheduler: Callable[[str], None] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._brain_for = brain_for
        self._proposals = proposals
        self._scheduler = scheduler

    def on_session_start(self, project_id: str) -> list[str]:
        """Scaffold standard brain directories and files; returns created paths."""
        brain = self._brain_for(project_id)
        return brain.scaffold()

    def on_user_correction(
        self,
        project_id: str,
        text: str,
        *,
        origin: str,
        source_event: str,
        actor: UserActor | None = None,
        save_as_rule: bool = False,
    ) -> CorrectionOutcome:
        """Process potential user correction; guard against untrusted origins and prompt injections."""
        if origin != USER_ORIGIN or _OPT_OUT_RE.search(text):
            return CorrectionOutcome(
                status="ignored",
                proposal_id=None,
                rule_id=None,
                hit=None,
            )

        if save_as_rule:
            if actor is None:
                raise AuthError("actor is required to save rule directly")
            valid_actor = require_user(actor)
            brain = self._brain_for(project_id)
            rules_store = RulesStore(brain)
            clean = sanitize_rule_text(text)
            rule = rules_store.add(clean, source=RuleSource.USER, actor=valid_actor)
            return CorrectionOutcome(
                status="rule_saved",
                proposal_id=None,
                rule_id=rule.rule_id,
                hit=None,
            )

        hit = detect_correction(text)
        if hit is None:
            return CorrectionOutcome(
                status="no_match",
                proposal_id=None,
                rule_id=None,
                hit=None,
            )

        existing_ids = {
            p.id
            for p in self._proposals.list(
                project_id,
                status=ProposalStatus.PENDING,
                kind=ProposalKind.RULE,
            )
        }

        reason = f"User correction ({hit.language}, {hit.kind.value}) in chat"
        view = self._proposals.create(
            project_id=project_id,
            kind=ProposalKind.RULE,
            text=hit.statement,
            reason=reason,
            source_event=source_event,
        )

        if view.id in existing_ids:
            return CorrectionOutcome(
                status="proposal_exists",
                proposal_id=view.id,
                rule_id=None,
                hit=hit,
            )
        return CorrectionOutcome(
            status="proposal_created",
            proposal_id=view.id,
            rule_id=None,
            hit=hit,
        )

    def on_failure_pattern(
        self,
        project_id: str,
        fingerprint: str,
        count: int,
        *,
        module_ids: Sequence[str],
        sample_message: str,
    ) -> ProposalView | None:
        """Create a proposal when failure count and module spread meet thresholds."""
        unique_modules = set(module_ids)
        if count < FAILURE_PATTERN_MIN_COUNT or len(unique_modules) < FAILURE_PATTERN_MIN_MODULES:
            return None

        source_event = f"failure:{fingerprint}"
        with session_scope(self._session_factory) as session:
            existing = (
                session.query(models_ext.RuleProposal)
                .filter(
                    models_ext.RuleProposal.project_id == project_id,
                    models_ext.RuleProposal.source_event == source_event,
                )
                .first()
            )
            if existing is not None:
                return None

        short_fp = fingerprint[:8]
        clean_sample = sample_message.strip()[:200]
        text = f"Avoid the recurring failure {short_fp}: {clean_sample}"
        reason = f"Seen {count} times across {len(unique_modules)} modules"
        return self._proposals.create(
            project_id=project_id,
            kind=ProposalKind.RULE,
            text=text,
            reason=reason,
            scope="all",
            source_event=source_event,
        )

    def on_module_end(self, project_id: str, module_id: str) -> list[str]:
        """Compile Threads.md, Last-Session.md, update Journal.md, and trigger scheduler."""
        with session_scope(self._session_factory) as session:
            project = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == project_id)
                .first()
            )
            if project is None:
                raise NotFoundError(
                    f"project {project_id} not found",
                    details={"project_id": project_id},
                )

            target_module = (
                session.query(models_core.Module)
                .filter(models_core.Module.id == module_id)
                .first()
            )
            if target_module is None:
                raise NotFoundError(
                    f"module {module_id} not found",
                    details={"module_id": module_id},
                )

            all_modules = (
                session.query(models_core.Module)
                .filter(models_core.Module.project_id == project_id)
                .order_by(models_core.Module.order_index.asc())
                .all()
            )

            module_facts_list: list[ModuleFacts] = []
            for m in all_modules:
                files = tuple(
                    f.path
                    for f in session.query(models_core.ModuleFile)
                    .filter(models_core.ModuleFile.module_id == m.id)
                    .order_by(models_core.ModuleFile.path.asc())
                    .all()
                )
                attempts_m = (
                    session.query(models_core.Attempt)
                    .filter(models_core.Attempt.module_id == m.id)
                    .order_by(models_core.Attempt.number.asc())
                    .all()
                )
                passed_attempts = [a for a in attempts_m if a.passed is True]
                chosen = (
                    passed_attempts[-1]
                    if passed_attempts
                    else (attempts_m[-1] if attempts_m else None)
                )
                summary = ""
                open_questions: tuple[str, ...] = ()
                if chosen is not None and isinstance(chosen.handoff_json, dict):
                    raw_summary = chosen.handoff_json.get("summary")
                    summary = str(raw_summary) if raw_summary is not None else ""
                    raw_questions = chosen.handoff_json.get("open_questions")
                    if isinstance(raw_questions, list):
                        open_questions = tuple(str(q) for q in raw_questions if q)

                m_kind = m.kind.value if hasattr(m.kind, "value") else str(m.kind)
                m_status = m.status.value if hasattr(m.status, "value") else str(m.status)
                module_facts_list.append(
                    ModuleFacts(
                        order_index=m.order_index,
                        title=m.title,
                        kind=m_kind,
                        status=m_status,
                        code_attempts=m.code_attempts,
                        files=files,
                        summary=summary,
                        open_questions=open_questions,
                    )
                )

            target_attempts = (
                session.query(models_core.Attempt)
                .filter(models_core.Attempt.module_id == module_id)
                .order_by(models_core.Attempt.number.asc())
                .all()
            )
            attempt_facts = [
                AttemptFacts(
                    number=a.number,
                    ladder_level=a.ladder_level,
                    passed=a.passed,
                    failure_fingerprint=a.failure_fingerprint,
                    adapter=a.worker_adapter,
                    finished_at=to_iso_z(a.finished_at) if a.finished_at is not None else None,
                )
                for a in target_attempts
            ]

            target_facts = next(
                (mf for mf in module_facts_list if mf.order_index == target_module.order_index),
                None,
            )

            project_name = project.name
            t_order = target_module.order_index
            t_title = target_module.title
            t_status = (
                target_module.status.value
                if hasattr(target_module.status, "value")
                else str(target_module.status)
            )

        threads_md = render_threads(module_facts_list)
        last_session_md = render_last_session(project_name, target_facts, attempt_facts)

        brain = self._brain_for(project_id)
        brain.write_text("Threads.md", threads_md)
        brain.write_text("Last-Session.md", last_session_md)

        failed_count = sum(1 for a in target_attempts if a.passed is False)
        journal_line = (
            f"- Module {t_order} ({t_title}): {t_status} after {failed_count} failed attempt(s)"
        )

        existing_journal = brain.read_text("Journal.md") if brain.exists("Journal.md") else ""
        if journal_line not in existing_journal:
            brain.append_text("Journal.md", journal_line + "\n")

        if self._scheduler is not None:
            try:
                self._scheduler(project_id)
            except Exception as exc:  # the scheduler must never break the orchestrator
                _logger.warning(
                    "scheduler call failed for project %s: %s",
                    project_id,
                    type(exc).__name__,
                )

        return sorted(["Last-Session.md", "Threads.md"])
