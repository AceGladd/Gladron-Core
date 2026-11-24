"""Event payload schemas, validation, and type-safe event emission.

This module defines typed Pydantic models for all Gladron event types,
providing strict schema validation, alias-aware serialization, discriminator
mappings, and an emit helper ensuring well-formed payloads in event logging.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal

from pydantic import ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.core.errors import ValidationFailure
from app.core.event_log import EventLog, EventRecord
from app.core.redactor import get_redactor
from app.core.types import FrozenModel

__all__ = [
    "EVENT_MODELS",
    "AttemptStarted",
    "CommandEvent",
    "CostUpdate",
    "DecisionRequired",
    "EventPayload",
    "FindingEvent",
    "GateFinished",
    "GateStarted",
    "HaltReportReady",
    "MapStatusEvent",
    "ModuleStatusChanged",
    "NotificationEvent",
    "PreflightResultEvent",
    "ProjectCreated",
    "ProjectUpdated",
    "ProposalCreated",
    "RunStateChanged",
    "RunnerError",
    "SliceApplied",
    "TelemetryUpdated",
    "VerificationFinished",
    "WorkerOutput",
    "emit",
    "known_event_types",
    "validate_event_payload",
]


class EventPayload(FrozenModel):
    """Base class for all event payloads enforcing immutability and strict schemas."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)


class RunStateChanged(EventPayload):
    from_state: str = Field(alias="from")
    to_state: str = Field(alias="to")
    reason: str
    version: int


class ModuleStatusChanged(EventPayload):
    module_id: str
    order_index: int
    status: str
    code_attempts: int


class AttemptStarted(EventPayload):
    module_id: str
    attempt_number: int
    ladder_level: int
    adapter: str | None = None


class PreflightResultEvent(EventPayload):
    module_id: str
    passed: bool
    findings_count: int
    advisory_notes: list[str] = Field(default_factory=list)


class MapStatusEvent(EventPayload):
    provider: str
    degraded: bool
    commit: str
    message: str


class WorkerOutput(EventPayload):
    module_id: str
    attempt_number: int
    text: str = Field(max_length=2000)

    @field_validator("text", mode="before")
    @classmethod
    def _truncate_and_redact(cls, v: object) -> str:
        s = str(v)
        if len(s) > 2000:
            s = s[:2000]
        return get_redactor().redact(s)


class GateStarted(EventPayload):
    gate: str


class GateFinished(EventPayload):
    gate: str
    status: str
    findings_count: int
    duration_ms: int


class FindingEvent(EventPayload):
    gate: str
    severity: str
    rule_id: str
    file: str | None = None
    line: int | None = None
    message: str


class VerificationFinished(EventPayload):
    attempt_id: str
    passed: bool
    fingerprint: str
    degraded_gates: list[str] = Field(default_factory=list)


class DecisionRequired(EventPayload):
    kind: Literal["fork", "arr", "dependency", "slice", "merge", "preflight"]
    ref_id: str | None = None
    summary: str = ""


class ProposalCreated(EventPayload):
    proposal_id: str
    kind: str
    text: str


class HaltReportReady(EventPayload):
    module_id: str
    path: str


class CostUpdate(EventPayload):
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    estimated_cost_usd: float
    spent_today_usd: float
    budget_usd: float | None = None


class NotificationEvent(EventPayload):
    kind: str
    title: str
    body: str


class CommandEvent(EventPayload):
    name: str
    actor: str
    args: dict[str, object] = Field(default_factory=dict)


class RunnerError(EventPayload):
    detail: str


class ProjectCreated(EventPayload):
    project_id: str
    name: str
    repo_path: str
    base_branch: str


class ProjectUpdated(EventPayload):
    project_id: str
    auto_pilot: bool
    current_module_id: str | None = None


class SliceApplied(EventPayload):
    module_id: str
    child_module_ids: list[str] = Field(default_factory=list)
    reason: str


class TelemetryUpdated(EventPayload):
    module_id: str
    attempt_number: int
    tokens_in: int
    tokens_out: int


class ChatTaskStage(EventPayload):
    chat_id: str
    stage: str
    attempt: int = 1
    max_attempts: int = 1
    message: str
    detail: dict[str, object] = Field(default_factory=dict)


EVENT_MODELS: Final[Mapping[str, type[FrozenModel]]] = {
    "run_state_changed": RunStateChanged,
    "module_status_changed": ModuleStatusChanged,
    "attempt_started": AttemptStarted,
    "preflight_result": PreflightResultEvent,
    "map_status": MapStatusEvent,
    "worker_output": WorkerOutput,
    "gate_started": GateStarted,
    "gate_finished": GateFinished,
    "finding": FindingEvent,
    "verification_finished": VerificationFinished,
    "decision_required": DecisionRequired,
    "proposal_created": ProposalCreated,
    "halt_report_ready": HaltReportReady,
    "cost_update": CostUpdate,
    "notification": NotificationEvent,
    "command": CommandEvent,
    "runner_error": RunnerError,
    "project_created": ProjectCreated,
    "project_updated": ProjectUpdated,
    "slice_applied": SliceApplied,
    "telemetry_updated": TelemetryUpdated,
    "chat_task_stage": ChatTaskStage,
}

MODEL_TO_TYPE: Final[Mapping[type[FrozenModel], str]] = {
    cls: key for key, cls in EVENT_MODELS.items()
}


def validate_event_payload(event_type: str, payload: Mapping[str, object]) -> FrozenModel:
    """Validate a dictionary against the registered schema for an event type."""
    model_cls = EVENT_MODELS.get(event_type)
    if model_cls is None:
        raise ValidationFailure(f"unknown event type: {event_type}")
    try:
        return model_cls.model_validate(dict(payload))
    except ValidationError as exc:
        raise ValidationFailure(f"invalid payload for {event_type}: {exc}") from exc


def known_event_types() -> tuple[str, ...]:
    """Return all known event type identifiers in registration order."""
    return tuple(EVENT_MODELS.keys())


def emit(
    event_log: EventLog,
    session: Session,
    project_id: str,
    model: FrozenModel,
) -> EventRecord:
    """Derive event type from payload model class, serialize, and append to the event log."""
    event_type = MODEL_TO_TYPE.get(type(model))
    if event_type is None:
        raise ValidationFailure(f"unknown event model class: {type(model).__name__}")
    payload = model.model_dump(by_alias=True)
    return event_log.append(
        session,
        project_id=project_id,
        type=event_type,
        payload=payload,
    )
