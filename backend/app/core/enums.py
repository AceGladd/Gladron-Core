"""Canonical enumerations. Names are final (master spec sections 6, 15, 19, 25)."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

MAX_ATTEMPTS: Final[int] = 5
HUMAN_RESUME_ATTEMPTS_DEFAULT: Final[int] = 3


class RunState(StrEnum):
    IDLE = "IDLE"
    INCEPTION = "INCEPTION"
    AWAITING_DECISION = "AWAITING_DECISION"
    PREPARING = "PREPARING"
    DISPATCHED = "DISPATCHED"
    WORKING = "WORKING"
    VERIFYING = "VERIFYING"
    DIAGNOSING = "DIAGNOSING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    PAUSED = "PAUSED"
    BLOCKED_INFRA = "BLOCKED_INFRA"
    HALTED_MAX_ATTEMPTS = "HALTED_MAX_ATTEMPTS"
    HALTED_STALLED = "HALTED_STALLED"
    HALTED_POLICY = "HALTED_POLICY"
    COMPLETED = "COMPLETED"
    ABORTED = "ABORTED"


class ModuleStatus(StrEnum):
    PENDING = "PENDING"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    PASSED = "PASSED"
    DIRTY = "DIRTY"
    HALTED = "HALTED"
    SKIPPED = "SKIPPED"
    SUPERSEDED = "SUPERSEDED"


class ModuleKind(StrEnum):
    CONTRACT = "contract"
    FEATURE = "feature"
    MAINT = "maint"
    SLICE = "slice"


class GateId(StrEnum):
    P0 = "P0"
    G0 = "G0"
    G1 = "G1"
    G2 = "G2"
    G2R = "G2R"
    G2M = "G2M"
    G3 = "G3"
    G4 = "G4"
    G5 = "G5"
    G6 = "G6"
    G6R = "G6R"
    G7 = "G7"
    G8 = "G8"


class GateStatus(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    SKIPPED_DEGRADED = "SKIPPED_DEGRADED"
    ADVISORY = "ADVISORY"


class Severity(StrEnum):
    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class AutonomyMode(StrEnum):
    STRICT_ARCHITECT = "strict_architect"
    COLLABORATIVE_PARTNER = "collaborative_partner"
    SILENT_AUTOPILOT = "silent_autopilot"


class FailureClass(StrEnum):
    CODE = "CODE"
    POLICY = "POLICY"
    INFRA = "INFRA"
    QUOTA = "QUOTA"


class ProposalKind(StrEnum):
    RULE = "RULE"
    TUNING = "TUNING"
    DEPENDENCY_UPDATE = "DEPENDENCY_UPDATE"


class ProposalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class AdrStatus(StrEnum):
    PROPOSED = "PROPOSED"
    ACCEPTED = "ACCEPTED"
    SUPERSEDED = "SUPERSEDED"
    REJECTED = "REJECTED"


class ArrStatus(StrEnum):
    OPEN = "OPEN"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class Verdict(StrEnum):
    APPROVE = "APPROVE"
    REVIEW = "REVIEW"
    REJECT = "REJECT"
