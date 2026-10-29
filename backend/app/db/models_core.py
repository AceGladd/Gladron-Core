"""Core relational database models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.enums import (
    AutonomyMode,
    FailureClass,
    GateId,
    GateStatus,
    ModuleKind,
    ModuleStatus,
    RunState,
)
from app.db.base import Base, IdMixin, TimestampMixin, UTCDateTime, str_enum


class Project(Base, IdMixin, TimestampMixin):
    """A managed code repository project and its orchestration state."""

    __tablename__ = "projects"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    target_repo_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(200), nullable=False, default="main")
    spec_markdown: Mapped[str] = mapped_column(Text, nullable=False, default="")
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    run_state: Mapped[RunState] = mapped_column(
        str_enum(RunState, "run_state"), nullable=False, default=RunState.IDLE
    )
    run_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    resume_state: Mapped[RunState | None] = mapped_column(
        str_enum(RunState, "resume_state"), nullable=True, default=None
    )
    current_module_id: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    auto_pilot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    autonomy_mode: Mapped[AutonomyMode] = mapped_column(
        str_enum(AutonomyMode, "autonomy_mode"),
        nullable=False,
        default=AutonomyMode.COLLABORATIVE_PARTNER,
    )
    contract_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    modules: Mapped[list[Module]] = relationship(
        "Module",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    chat_sessions: Mapped[list[ChatSession]] = relationship(
        "ChatSession",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Module(Base, IdMixin, TimestampMixin):
    """A discrete unit of work within a project."""

    __tablename__ = "modules"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind: Mapped[ModuleKind] = mapped_column(
        str_enum(ModuleKind, "module_kind"), nullable=False, default=ModuleKind.FEATURE
    )
    parent_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("modules.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    acceptance_criteria: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    allowed_paths: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    allowed_dependencies: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    risk_tags: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[ModuleStatus] = mapped_column(
        str_enum(ModuleStatus, "module_status"), nullable=False, default=ModuleStatus.PENDING
    )
    code_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    human_resume_budget: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    manual_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    branch_name: Mapped[str | None] = mapped_column(String(300), nullable=True, default=None)
    checkpoint_ref: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    passed_ref: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)

    __table_args__ = (
        Index("ix_modules_project_order", "project_id", "order_index"),
        CheckConstraint("code_attempts BETWEEN 0 AND 5", name="attempts_range"),
        CheckConstraint("human_resume_budget BETWEEN 0 AND 5", name="resume_budget_range"),
    )


class ModuleDependency(Base):
    """Directed dependency relationship between two modules."""

    __tablename__ = "module_dependencies"

    module_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("modules.id", ondelete="CASCADE"),
        primary_key=True,
    )
    depends_on_module_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("modules.id", ondelete="CASCADE"),
        primary_key=True,
    )

    __table_args__ = (
        CheckConstraint("module_id != depends_on_module_id", name="no_self_dependency"),
    )


class ModuleFile(Base, TimestampMixin):
    """Target file scoped to a module."""

    __tablename__ = "module_files"

    module_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("modules.id", ondelete="CASCADE"),
        primary_key=True,
    )
    path: Mapped[str] = mapped_column(String(1000), primary_key=True)
    last_commit: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)


class ChatSession(Base, IdMixin, TimestampMixin):
    """Interactive conversation history associated with a project."""

    __tablename__ = "chat_sessions"

    project_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="New chat")
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True, default=None)


class Attempt(Base, IdMixin, TimestampMixin):
    """An execution attempt against a module."""

    __tablename__ = "attempts"

    module_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("modules.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    ladder_level: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    context_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    worker_adapter: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    handoff_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(
        JSON, nullable=True, default=None
    )
    failure_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    failure_class: Mapped[FailureClass | None] = mapped_column(
        str_enum(FailureClass, "failure_class"), nullable=True, default=None
    )
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, default=None)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True, default=None)

    __table_args__ = (
        CheckConstraint("number BETWEEN 1 AND 100", name="number_range"),
        CheckConstraint("ladder_level BETWEEN 1 AND 5", name="ladder_range"),
        UniqueConstraint("module_id", "number", name="module_number"),
    )


class GateResult(Base, IdMixin, TimestampMixin):
    """Result of a verification gate evaluated against an attempt."""

    __tablename__ = "gate_results"

    attempt_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("attempts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    gate: Mapped[GateId] = mapped_column(str_enum(GateId, "gate_id"), nullable=False)
    status: Mapped[GateStatus] = mapped_column(str_enum(GateStatus, "gate_status"), nullable=False)
    findings_json: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    output_excerpt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint("attempt_id", "gate", name="attempt_gate"),
    )
