# docs/INTERFACES.md — canonical shared interfaces (anti-drift catalog)

This file is binding. Micro-prompts say "copy verbatim from INTERFACES §x" instead of repeating code. A worker must never rename, reorder or "improve" anything defined here. If something here is wrong, STOP and report; the human updates this file first.

## 1. Layout and conventions

- Python import root is `app` (directory `backend/app/`). Tests live in `backend/tests/` and are run from `backend/` (`pytest` with `rootdir=backend`).
- Python ≥ 3.11 (`StrEnum`, `tomllib`). Every module starts with `from __future__ import annotations`.
- IDs are 32-character lowercase hex strings (`uuid.uuid4().hex`). Timestamps are timezone-aware UTC `datetime` objects; ISO-8601 with `Z` on the wire.
- API: all routes under `/api`; JSON errors are `{"error": {"code": "<GladronError.code>", "message": "<text>"}}`; auth header `Authorization: Bearer <token>`.
- WebSocket event envelope: `{"seq": int (global bus sequence), "event_seq": int (per-project chain sequence), "project_id": str | null, "type": str, "timestamp": "<ISO-8601 Z>", "payload": {…}}`.
- Data directory: `%LOCALAPPDATA%\Gladron\` (override with env `GLADRON_DATA_DIR`, used by tests).
- Git commit markers: Worker commits managed by Gladron use `[GLADRON-MOD-{n}]`; bootstrap commits by humans/agents building Gladron use `[BOOT M<id>]`.

## 2. Canonical primitives (copy verbatim)

### 2.1 `backend/app/core/enums.py`

```python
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
```

### 2.2 `backend/app/core/ids.py`

```python
"""ID, time and hashing helpers shared by every module."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime


def new_id() -> str:
    """Return a new 32-character lowercase hex identifier."""
    return uuid.uuid4().hex


def utcnow() -> datetime:
    """Return the current timezone-aware UTC time."""
    return datetime.now(UTC)


def to_iso_z(value: datetime) -> str:
    """Format a datetime as ISO-8601 UTC with a trailing Z (naive values are treated as UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sha256_hex(data: str | bytes) -> str:
    """Return the SHA-256 hex digest of text (UTF-8) or bytes."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()
```

### 2.3 `backend/app/core/errors.py`

```python
"""Typed exception hierarchy. Every error carries a stable machine-readable code."""

from __future__ import annotations

from collections.abc import Mapping


class GladronError(Exception):
    """Base class for all Gladron errors."""

    code: str = "GLADRON_ERROR"

    def __init__(self, message: str, *, details: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.message: str = message
        self.details: dict[str, object] = dict(details) if details else {}


class ConfigError(GladronError):
    code = "CONFIG_ERROR"


class SecurityError(GladronError):
    code = "SECURITY_ERROR"


class VaultUnavailableError(SecurityError):
    code = "VAULT_UNAVAILABLE"


class SecretNotFoundError(SecurityError):
    code = "SECRET_NOT_FOUND"


class PathEscapeError(SecurityError):
    code = "PATH_ESCAPE"


class AuthError(SecurityError):
    code = "AUTH_ERROR"


class PolicyViolation(GladronError):
    code = "POLICY_VIOLATION"


class ExecError(GladronError):
    code = "EXEC_ERROR"


class ExecTimeoutError(ExecError):
    code = "EXEC_TIMEOUT"


class IllegalTransition(GladronError):
    code = "ILLEGAL_TRANSITION"


class StaleStateError(GladronError):
    code = "STALE_STATE"


class EventChainError(GladronError):
    code = "EVENT_CHAIN_ERROR"


class NotFoundError(GladronError):
    code = "NOT_FOUND"


class ValidationFailure(GladronError):
    code = "VALIDATION_FAILURE"
```

### 2.4 `backend/app/core/types.py`

```python
"""Cross-module value types. Frozen, strict, JSON-friendly."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.enums import GateId, Severity
from app.core.ids import sha256_hex


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


_DIGITS = re.compile(r"\d+")


def make_fingerprint(gate: GateId, rule_id: str, file: str | None, message: str) -> str:
    """Stable finding fingerprint: volatile numbers in the message are collapsed to '#'."""
    normalized_file = (file or "").replace("\\", "/").lower()
    normalized_message = _DIGITS.sub("#", message.strip().lower())
    return sha256_hex(f"{gate.value}|{rule_id.lower()}|{normalized_file}|{normalized_message}")[:16]


class Finding(FrozenModel):
    gate: GateId
    severity: Severity
    rule_id: str = Field(min_length=1, max_length=200)
    file: str | None = None
    line: int | None = Field(default=None, ge=1)
    message: str = Field(min_length=1, max_length=4000)
    evidence: str = Field(default="", max_length=4000)
    fingerprint: str = Field(min_length=8, max_length=64)


class Section(FrozenModel):
    """One block of a compiled prompt. Lower `priority` number = more important (0 = invariants)."""

    name: str = Field(min_length=1, max_length=100)
    priority: int = Field(ge=0, le=100)
    text: str
    truncatable: bool = True


class ProbeResult(FrozenModel):
    name: str
    ok: bool
    detail: str
    version: str | None = None


class Handoff(FrozenModel):
    module: int = Field(ge=0)
    attempt: int = Field(ge=1, le=100)
    status: Literal["done", "blocked"]
    summary: str = Field(max_length=4000)
    files_changed: list[str] = Field(default_factory=list)
    commands_run: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    dependencies_added: list[str] = Field(default_factory=list)
```

## 3. Directory contract for `backend/app/`

```text
app/__init__.py
app/main.py  app/__main__.py
app/api/        (routers; one file per area)
app/core/       enums ids errors types config redactor paths winapi safe_exec security git_guard
                state_machine fsm_store event_log logging_setup auth middleware (later: orchestrator recovery halt_report triage)
app/db/         base session models_core models_ext migrations/
app/memory/  app/codemap/  app/techintel/  app/llm/  app/workers/  app/mcp_server/  app/git/  app/pipeline/  app/notify/
```

## 4. Public API index (names are final; signatures are given in each micro-prompt)

| Module | Public names |
| --- | --- |
| `core.config` | `Settings`, `DataDirs`, `default_data_dir()`, `load_settings()`, `ensure_data_dirs()` |
| `core.redactor` | `Redactor`, `PatternHit`, `get_redactor()`, `shannon_entropy()` |
| `core.paths` | `resolve_within()`, `is_reserved_windows_name()` |
| `core.winapi` | `JobObject`, `get_idle_seconds()`, `is_windows()` |
| `core.safe_exec` | `ExecResult`, `safe_run()`, `safe_run_async()`, `DEFAULT_ENV_ALLOWLIST`, `truncate_head_tail()` |
| `core.security` | `SecretVault`, `mask_secret()` |
| `core.git_guard` | `GuardViolation`, `list_staged_files()`, `check_staged()`, `assert_clean_staging()` |
| `core.state_machine` | `ALLOWED`, `validate_transition()`, `is_terminal()` |
| `core.event_log` | `canonical_json()`, `compute_hash()`, `GENESIS_HASH`, `EventRecord`, `ChainVerification`, `EventBus`, `EventLog` |
| `core.fsm_store` | `TransitionResult`, `FsmStore` |
| `core.auth` | `TokenAuth`, `TicketStore`, `RateLimiter` |
| `db.base` / `db.session` | `Base`, `UTCDateTime`, `make_engine()`, `make_session_factory()`, `session_scope()` |
| `db.models_core` / `models_ext` | `Project`, `Module`, `ModuleDependency`, `ModuleFile`, `ChatSession`, `Attempt`, `GateResult`; `ContractFreeze`, `Arr`, `Adr`, `TechComponent`, `DependencyProfile`, `UpdateProposal`, `RuleProposal`, `StrategyOutcome`, `CodeMapState`, `CostLedger`, `Event` |

Later modules extend this table in `docs/INTERFACES.md` as they are completed (each closing audit appends its public names).
