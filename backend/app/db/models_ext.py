"""Extension relational database models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.enums import (
    AdrStatus,
    ArrStatus,
    ProposalKind,
    ProposalStatus,
    Verdict,
)
from app.core.ids import utcnow
from app.db.base import Base, IdMixin, TimestampMixin, UTCDateTime, str_enum


class ContractFreeze(Base, IdMixin, TimestampMixin):
    """Snapshot of contract files and versions for a project."""

    __tablename__ = "contract_freezes"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    contract_version: Mapped[int] = mapped_column(Integer, nullable=False)
    files_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    module_id: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("project_id", "contract_version", name="project_version"),
    )


class Arr(Base, IdMixin, TimestampMixin):
    """Architectural Review Request (deviation proposal)."""

    __tablename__ = "arrs"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    module_id: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    justification: Mapped[str] = mapped_column(Text, nullable=False, default="")
    proposed_diff: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[ArrStatus] = mapped_column(
        str_enum(ArrStatus, "arr_status"), nullable=False, default=ArrStatus.OPEN
    )
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, default=None)
    decision_note: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Adr(Base, IdMixin, TimestampMixin):
    """Architecture Decision Record."""

    __tablename__ = "adrs"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    adr_key: Mapped[str] = mapped_column(String(50), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[AdrStatus] = mapped_column(
        str_enum(AdrStatus, "adr_status"), nullable=False, default=AdrStatus.PROPOSED
    )
    body_markdown: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enforce_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    supersedes_key: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("project_id", "adr_key", name="project_key"),
    )


class TechComponent(Base, IdMixin, TimestampMixin):
    """A technology lock component tracked for a project or the core framework."""

    __tablename__ = "tech_components"

    project_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )
    component_id: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    pinned: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    latest_stable: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="UNKNOWN")
    license: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    __table_args__ = (
        UniqueConstraint("project_id", "component_id", name="project_component"),
    )


class DependencyProfile(Base, IdMixin, TimestampMixin):
    """Reputation and security profile for an external dependency."""

    __tablename__ = "dependency_profiles"

    project_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    ecosystem: Mapped[str] = mapped_column(String(20), nullable=False)
    version: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    verdict: Mapped[Verdict] = mapped_column(str_enum(Verdict, "verdict"), nullable=False)
    profile_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    evidence_json: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)

    __table_args__ = (
        CheckConstraint(
            "ecosystem IN ('pypi','npm','crates','github')",
            name="ecosystem_values",
        ),
    )


class UpdateProposal(Base, IdMixin, TimestampMixin):
    """Automated proposal to bump a component version."""

    __tablename__ = "update_proposals"

    project_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )
    component_id: Mapped[str] = mapped_column(String(200), nullable=False)
    current_version: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    proposed_version: Mapped[str] = mapped_column(String(100), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[ProposalStatus] = mapped_column(
        str_enum(ProposalStatus, "update_proposal_status"),
        nullable=False,
        default=ProposalStatus.PENDING,
    )
    evidence_json: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)

    __table_args__ = (
        CheckConstraint(
            "severity IN ('SECURITY','EOL','PATCH','MINOR','MAJOR')",
            name="severity_values",
        ),
    )


class RuleProposal(Base, IdMixin, TimestampMixin):
    """Proposal to synthesize or update a project rule."""

    __tablename__ = "rule_proposals"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind: Mapped[ProposalKind] = mapped_column(
        str_enum(ProposalKind, "proposal_kind"),
        nullable=False,
        default=ProposalKind.RULE,
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    scope: Mapped[str] = mapped_column(String(100), nullable=False, default="all")
    source_event: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    status: Mapped[ProposalStatus] = mapped_column(
        str_enum(ProposalStatus, "rule_proposal_status"),
        nullable=False,
        default=ProposalStatus.PENDING,
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class StrategyOutcome(Base, IdMixin, TimestampMixin):
    """Telemetry recording an attempt strategy and its outcome."""

    __tablename__ = "strategy_outcomes"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    module_id: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    template_version: Mapped[str] = mapped_column(String(50), nullable=False, default="v1")
    ladder_level: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    context_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    adapter: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempts_to_pass: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)


class CodeMapState(Base, IdMixin, TimestampMixin):
    """Index state for structural code maps."""

    __tablename__ = "code_map_states"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    provider_version: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    schema_version: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    built_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    stats_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    __table_args__ = (
        CheckConstraint("status IN ('OK','DEGRADED','FAILED')", name="status_values"),
        UniqueConstraint("project_id", "commit_sha", "provider", name="project_commit_provider"),
    )


class CostLedger(Base, IdMixin, TimestampMixin):
    """Ledger entry tracking token usage and costs."""

    __tablename__ = "cost_ledger"

    project_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    purpose: Mapped[str] = mapped_column(String(50), nullable=False)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_cache_read: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_cache_write: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cache_savings_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="update")
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)


class Event(Base):
    """Immutable log of project and global orchestration events."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(40), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("project_id", "seq", name="project_seq"),
        Index("ix_events_project_seq", "project_id", "seq"),
    )
