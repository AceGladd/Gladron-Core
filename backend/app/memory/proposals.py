"""Memory proposals service: proposal creation, validation, deduplication, review, and mirroring."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Final

from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ProposalKind, ProposalStatus
from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import new_id, utcnow
from app.core.redactor import get_redactor
from app.core.types import FrozenModel
from app.db import models_core, models_ext
from app.db.session import session_scope
from app.memory.actor import UserActor as UserActor
from app.memory.actor import require_user as require_user
from app.memory.brain_store import BrainStore
from app.memory.rules import RuleSource, RulesStore, sanitize_rule_text, similarity

__all__ = [
    "ProposalKind",
    "ProposalService",
    "ProposalStatus",
    "ProposalView",
    "UserActor",
    "require_user",
]

SCOPE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_.:-]{1,40}$")


class ProposalView(FrozenModel):
    """Immutable view of a stored proposal."""

    id: str
    project_id: str
    kind: ProposalKind
    text: str
    reason: str
    scope: str
    source_event: str
    status: ProposalStatus
    payload: dict[str, object]
    created_at: datetime


def _render_mirror_file(
    proposal_id: str,
    kind: ProposalKind,
    status: ProposalStatus,
    source_event: str,
    scope: str,
    text: str,
    reason: str,
    note: str = "",
) -> str:
    """Format proposal into its canonical markdown mirror representation."""
    lines = [
        f"id: {proposal_id}",
        f"kind: {kind.value}",
        f"status: {status.value}",
        f"source_event: {source_event}",
        f"scope: {scope}",
    ]
    if note:
        lines.append(f"note: {note}")
    lines.extend([
        "",
        "## Text",
        text,
        "",
        "## Reason",
        reason,
    ])
    if note:
        lines.extend(["", "## Note", note])
    return "\n".join(lines) + "\n"


class ProposalService:
    """Service managing project proposals lifecycle, deduplication, review, and mirroring."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        brain_for: Callable[[str], BrainStore],
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._session_factory = session_factory
        self._brain_for = brain_for
        self._clock = clock
        self._lock = threading.Lock()
        self._redactor = get_redactor()

    def _row_to_view(self, row: models_ext.RuleProposal) -> ProposalView:
        return ProposalView(
            id=row.id,
            project_id=row.project_id,
            kind=row.kind,
            text=row.text,
            reason=row.reason,
            scope=row.scope,
            source_event=row.source_event,
            status=row.status,
            payload=dict(row.payload_json or {}),
            created_at=row.created_at,
        )

    def create(
        self,
        *,
        project_id: str,
        kind: ProposalKind,
        text: str,
        reason: str = "",
        scope: str = "all",
        source_event: str,
        payload: Mapping[str, object] | None = None,
    ) -> ProposalView:
        """Validate, deduplicate, store proposal row and write brain mirror file."""
        if not isinstance(scope, str) or not SCOPE_RE.match(scope):
            raise ValidationFailure(f"invalid scope '{scope}'")
        if not isinstance(source_event, str) or len(source_event) > 200:
            raise ValidationFailure(f"source_event exceeds maximum length of 200: {len(source_event)}")

        if kind == ProposalKind.RULE:
            clean_text = sanitize_rule_text(text)
            clean_reason = sanitize_rule_text(reason)
        else:
            clean_text = " ".join(text.split())
            clean_reason = " ".join(reason.split())

        clean_text = self._redactor.redact(clean_text)
        clean_reason = self._redactor.redact(clean_reason)

        if not clean_text:
            raise ValidationFailure("proposal text cannot be empty")
        if len(clean_text) > 1000:
            raise ValidationFailure(f"proposal text exceeds 1000 characters: {len(clean_text)}")
        if len(clean_reason) > 500:
            raise ValidationFailure(f"proposal reason exceeds 500 characters: {len(clean_reason)}")

        dict_payload = dict(payload) if payload is not None else {}

        with self._lock:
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

                pending = (
                    session.query(models_ext.RuleProposal)
                    .filter(
                        models_ext.RuleProposal.project_id == project_id,
                        models_ext.RuleProposal.kind == kind,
                        models_ext.RuleProposal.status == ProposalStatus.PENDING,
                    )
                    .order_by(
                        models_ext.RuleProposal.created_at.asc(),
                        models_ext.RuleProposal.id.asc(),
                    )
                    .all()
                )
                for existing in pending:
                    is_same_event = bool(source_event) and (existing.source_event == source_event)
                    is_similar_rule = (
                        kind == ProposalKind.RULE
                        and similarity(clean_text, existing.text) >= 0.9
                    )
                    if is_same_event or is_similar_rule:
                        return self._row_to_view(existing)

                now = self._clock()
                row_id = new_id()
                row = models_ext.RuleProposal(
                    id=row_id,
                    project_id=project_id,
                    kind=kind,
                    text=clean_text,
                    reason=clean_reason,
                    scope=scope,
                    source_event=source_event,
                    status=ProposalStatus.PENDING,
                    payload_json=dict_payload,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
                view = self._row_to_view(row)

            brain = self._brain_for(project_id)
            mirror_content = _render_mirror_file(
                proposal_id=row_id,
                kind=kind,
                status=ProposalStatus.PENDING,
                source_event=source_event,
                scope=scope,
                text=clean_text,
                reason=clean_reason,
            )
            brain.write_text(f"proposals/{row_id}.md", mirror_content)
            return view

    def get(self, proposal_id: str) -> ProposalView:
        """Fetch proposal by ID or raise NotFoundError."""
        with session_scope(self._session_factory) as session:
            row = (
                session.query(models_ext.RuleProposal)
                .filter(models_ext.RuleProposal.id == proposal_id)
                .first()
            )
            if row is None:
                raise NotFoundError(
                    f"proposal {proposal_id} not found",
                    details={"proposal_id": proposal_id},
                )
            return self._row_to_view(row)

    def list(
        self,
        project_id: str,
        *,
        status: ProposalStatus | None = None,
        kind: ProposalKind | None = None,
        limit: int = 200,
    ) -> list[ProposalView]:
        """List proposals for a project, newest first, clamped to 1..500."""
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
            query = session.query(models_ext.RuleProposal).filter(
                models_ext.RuleProposal.project_id == project_id
            )
            if status is not None:
                query = query.filter(models_ext.RuleProposal.status == status)
            if kind is not None:
                query = query.filter(models_ext.RuleProposal.kind == kind)
            clamped_limit = max(1, min(limit, 500))
            query = query.order_by(
                models_ext.RuleProposal.created_at.desc(),
                models_ext.RuleProposal.id.desc(),
            ).limit(clamped_limit)
            rows = query.all()
            return [self._row_to_view(r) for r in rows]

    def pending_count(self, project_id: str) -> int:
        """Return the count of PENDING proposals for project."""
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
            count = (
                session.query(models_ext.RuleProposal)
                .filter(
                    models_ext.RuleProposal.project_id == project_id,
                    models_ext.RuleProposal.status == ProposalStatus.PENDING,
                )
                .count()
            )
            return int(count)

    def approve(
        self,
        proposal_id: str,
        *,
        actor: UserActor,
        edited_text: str | None = None,
        edited_scope: str | None = None,
    ) -> ProposalView:
        """Approve a PENDING proposal, enforce rules store constraints, rewrite mirror, update journal."""
        require_user(actor)

        if edited_scope is not None and not SCOPE_RE.match(edited_scope):
            raise ValidationFailure(f"invalid scope '{edited_scope}'")

        with self._lock:
            with session_scope(self._session_factory) as session:
                row = (
                    session.query(models_ext.RuleProposal)
                    .filter(models_ext.RuleProposal.id == proposal_id)
                    .first()
                )
                if row is None:
                    raise NotFoundError(
                        f"proposal {proposal_id} not found",
                        details={"proposal_id": proposal_id},
                    )
                if row.status != ProposalStatus.PENDING:
                    raise ValidationFailure(
                        f"proposal {proposal_id} is not pending (status: {row.status.value})"
                    )

                if edited_text is not None:
                    clean_edited = self._redactor.redact(sanitize_rule_text(edited_text))
                    if not clean_edited:
                        raise ValidationFailure("edited text cannot be empty")
                    if len(clean_edited) > 1000:
                        raise ValidationFailure("edited text exceeds 1000 characters")
                    final_text = clean_edited
                else:
                    final_text = row.text

                final_scope = edited_scope if edited_scope is not None else row.scope

                if row.kind == ProposalKind.RULE:
                    payload = dict(row.payload_json or {})
                    brain = self._brain_for(row.project_id)
                    rules_store = RulesStore(brain)
                    if payload.get("action") == "archive":
                        rule_ids = payload.get("rule_ids")
                        if not isinstance(rule_ids, list) or not all(
                            isinstance(x, str) for x in rule_ids
                        ):
                            raise ValidationFailure("archive rule_ids must be a list of strings")
                        rules_store.archive(rule_ids, actor=actor)
                    else:
                        rules_store.add(
                            final_text,
                            reason=row.reason,
                            scope=final_scope,
                            source=RuleSource.APPROVED_PROPOSAL,
                            actor=actor,
                        )
                        if edited_text is not None:
                            row.text = final_text
                        if edited_scope is not None:
                            row.scope = final_scope

                row.status = ProposalStatus.APPROVED
                row.updated_at = self._clock()
                session.flush()
                view = self._row_to_view(row)

            brain = self._brain_for(view.project_id)
            mirror_content = _render_mirror_file(
                proposal_id=view.id,
                kind=view.kind,
                status=ProposalStatus.APPROVED,
                source_event=view.source_event,
                scope=view.scope,
                text=view.text,
                reason=view.reason,
            )
            brain.write_text(f"proposals/{view.id}.md", mirror_content)

            today = self._clock().astimezone(UTC).date().isoformat()
            journal_line = f"- {today} proposal {view.id} approved by {actor.name}\n"
            brain.append_text("Journal.md", journal_line)
            return view

    def reject(
        self,
        proposal_id: str,
        *,
        actor: UserActor,
        note: str = "",
    ) -> ProposalView:
        """Reject a PENDING proposal, update row, rewrite mirror, and append to journal."""
        require_user(actor)

        clean_note = self._redactor.redact(" ".join(note.split())) if note else ""
        if len(clean_note) > 300:
            raise ValidationFailure(
                f"rejection note exceeds maximum length of 300 characters: {len(clean_note)}"
            )

        with self._lock:
            with session_scope(self._session_factory) as session:
                row = (
                    session.query(models_ext.RuleProposal)
                    .filter(models_ext.RuleProposal.id == proposal_id)
                    .first()
                )
                if row is None:
                    raise NotFoundError(
                        f"proposal {proposal_id} not found",
                        details={"proposal_id": proposal_id},
                    )
                if row.status != ProposalStatus.PENDING:
                    raise ValidationFailure(
                        f"proposal {proposal_id} is not pending (status: {row.status.value})"
                    )

                row.status = ProposalStatus.REJECTED
                row.updated_at = self._clock()
                if clean_note:
                    p_payload = dict(row.payload_json or {})
                    p_payload["note"] = clean_note
                    row.payload_json = p_payload
                session.flush()
                view = self._row_to_view(row)

            brain = self._brain_for(view.project_id)
            mirror_content = _render_mirror_file(
                proposal_id=view.id,
                kind=view.kind,
                status=ProposalStatus.REJECTED,
                source_event=view.source_event,
                scope=view.scope,
                text=view.text,
                reason=view.reason,
                note=clean_note,
            )
            brain.write_text(f"proposals/{view.id}.md", mirror_content)

            today = self._clock().astimezone(UTC).date().isoformat()
            if clean_note:
                journal_line = f"- {today} proposal {view.id} rejected by {actor.name}: {clean_note}\n"
            else:
                journal_line = f"- {today} proposal {view.id} rejected by {actor.name}\n"
            brain.append_text("Journal.md", journal_line)
            return view

    def propose_archive(self, project_id: str, *, count: int = 10) -> ProposalView | None:
        """When rules exist, propose archiving oldest rules; return None if no rules exist."""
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

        brain = self._brain_for(project_id)
        rules_store = RulesStore(brain)
        candidates = rules_store.archive_candidates(count=count)
        if not candidates:
            return None

        rule_ids = [r.rule_id for r in candidates]
        n = len(rule_ids)
        rule_ids_str = ", ".join(rule_ids)
        text = f"Archive the {n} oldest rules: {rule_ids_str}"
        return self.create(
            project_id=project_id,
            kind=ProposalKind.RULE,
            text=text,
            reason="Rule cap reached; archive oldest rules",
            scope="all",
            source_event="rule-cap",
            payload={"action": "archive", "rule_ids": rule_ids},
        )
