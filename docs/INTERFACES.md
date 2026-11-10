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

## 5. As-built public API of Module 1 (generated)

Later modules must not change these signatures without updating this catalog first.

### `app.core.enums`

- `class AdrStatus(StrEnum)`: members `['PROPOSED', 'ACCEPTED', 'SUPERSEDED', 'REJECTED']`
- `class ArrStatus(StrEnum)`: members `['OPEN', 'APPROVED', 'REJECTED']`
- `class AutonomyMode(StrEnum)`: members `['strict_architect', 'collaborative_partner', 'silent_autopilot']`
- `class FailureClass(StrEnum)`: members `['CODE', 'POLICY', 'INFRA', 'QUOTA']`
- `class GateId(StrEnum)`: members `['P0', 'G0', 'G1', 'G2', 'G2R', 'G2M', 'G3', 'G4', 'G5', 'G6', 'G6R', 'G7', 'G8']`
- `class GateStatus(StrEnum)`: members `['PASSED', 'FAILED', 'SKIPPED_DEGRADED', 'ADVISORY']`
- `HUMAN_RESUME_ATTEMPTS_DEFAULT: int = 3`
- `MAX_ATTEMPTS: int = 5`
- `class ModuleKind(StrEnum)`: members `['contract', 'feature', 'maint', 'slice']`
- `class ModuleStatus(StrEnum)`: members `['PENDING', 'READY', 'IN_PROGRESS', 'PASSED', 'DIRTY', 'HALTED', 'SKIPPED', 'SUPERSEDED']`
- `class ProposalKind(StrEnum)`: members `['RULE', 'TUNING', 'DEPENDENCY_UPDATE']`
- `class ProposalStatus(StrEnum)`: members `['PENDING', 'APPROVED', 'REJECTED']`
- `class RunState(StrEnum)`: members `['IDLE', 'INCEPTION', 'AWAITING_DECISION', 'PREPARING', 'DISPATCHED', 'WORKING', 'VERIFYING', 'DIAGNOSING', 'AWAITING_APPROVAL', 'PAUSED', 'BLOCKED_INFRA', 'HALTED_MAX_ATTEMPTS', 'HALTED_STALLED', 'HALTED_POLICY', 'COMPLETED', 'ABORTED']`
- `class Severity(StrEnum)`: members `['INFO', 'LOW', 'MEDIUM', 'HIGH', 'CRITICAL']`
- `class Verdict(StrEnum)`: members `['APPROVE', 'REVIEW', 'REJECT']`

### `app.core.ids`

- `UTC: timezone = datetime.timezone.utc`
- `def new_id() -> 'str'`
- `def sha256_hex(data: 'str | bytes') -> 'str'`
- `def to_iso_z(value: 'datetime') -> 'str'`
- `def utcnow() -> 'datetime'`

### `app.core.errors`

- `class AuthError(SecurityError)`
- `class ConfigError(GladronError)`
- `class EventChainError(GladronError)`
- `class ExecError(GladronError)`
- `class ExecTimeoutError(ExecError)`
- `class GladronError(Exception)`
  - `code: str`
  - `def __init__(self, message: 'str', *, details: 'Mapping[str, object] | None' = None) -> 'None'`
- `class IllegalTransition(GladronError)`
- `class NotFoundError(GladronError)`
- `class PathEscapeError(SecurityError)`
- `class PolicyViolation(GladronError)`
- `class SecretNotFoundError(SecurityError)`
- `class SecurityError(GladronError)`
- `class StaleStateError(GladronError)`
- `class ValidationFailure(GladronError)`
- `class VaultUnavailableError(SecurityError)`

### `app.core.types`

- `class Finding(FrozenModel)`
  - `gate: GateId`
  - `severity: Severity`
  - `rule_id: str`
  - `file: str | None`
  - `line: int | None`
  - `message: str`
  - `evidence: str`
  - `fingerprint: str`
- `class FrozenModel(BaseModel)`
- `class Handoff(FrozenModel)`
  - `module: int`
  - `attempt: int`
  - `status: Literal['done', 'blocked']`
  - `summary: str`
  - `files_changed: list[str]`
  - `commands_run: list[str]`
  - `open_questions: list[str]`
  - `dependencies_added: list[str]`
- `class ProbeResult(FrozenModel)`
  - `name: str`
  - `ok: bool`
  - `detail: str`
  - `version: str | None`
- `class Section(FrozenModel)`
  - `name: str`
  - `priority: int`
  - `text: str`
  - `truncatable: bool`
- `def make_fingerprint(gate: 'GateId', rule_id: 'str', file: 'str | None', message: 'str') -> 'str'`

### `app.core.config`

- `class AutonomyPolicy(FrozenModel)`
  - `mode: AutonomyMode`
- `DEFAULT_ALLOWED_LICENSES: tuple = ('MIT', 'Apache-2.0', 'BSD-2-Clause', 'BSD-3-Clause', 'ISC', 'PSF-2.0', 'MPL-...`
- `DEFAULT_COMPLETION_SIGNALS: tuple = ('commit', 'handoff', 'adapter')`
- `DEFAULT_NOTIFY: tuple = ('toast',)`
- `DEFAULT_PROTECTED_PATHS: tuple = ('tests/contract/**', '.gladron_brain/**', 'GLADRON_MASTER_SPEC.md', 'AGENTS....`
- `DEFAULT_RESEARCH_ALLOWLIST: tuple = ('pypi.org', 'registry.npmjs.org', 'api.github.com', 'api.osv.dev', 'endoflif...`
- `DEFAULT_REVIEW_LICENSES: tuple = ('LGPL-2.1', 'LGPL-3.0', 'GPL-2.0', 'GPL-3.0', 'AGPL-3.0')`
- `DEFAULT_WORKER_PRIORITY: tuple = ('agy_headless', 'mcp_file', 'gui_cdp', 'gui_uia')`
- `class DataDirs`
  - `root: Path`
  - `logs: Path`
  - `events: Path`
  - `worktrees: Path`
  - `tools: Path`
  - `cache: Path`
  - `projects: Path`
  - `db_path: Path`
  - `settings_path: Path`
  - `def __init__(self, root: 'Path', logs: 'Path', events: 'Path', worktrees: 'Path', tools: 'Path', cache: 'Path', projects: 'Path', db_path: 'Path', settings_path: 'Path') -> None`
- `class GatesPolicy(FrozenModel)`
  - `mutation_mode: MutationMode`
  - `red_team_mode: RedTeamMode`
  - `ui_visual: UiVisual`
  - `strict_mode: bool`
- `class LicensePolicy(FrozenModel)`
  - `allowed: list[str]`
  - `review: list[str]`
- `class PolicyConfig(FrozenModel)`
  - `supply_chain: SupplyChainPolicy`
  - `licenses: LicensePolicy`
  - `research: ResearchPolicy`
  - `gates: GatesPolicy`
  - `autonomy: AutonomyPolicy`
- `class ResearchPolicy(FrozenModel)`
  - `allowlist: list[str]`
- `class Settings(FrozenModel)`
  - `max_attempts: Literal[5]`
  - `human_resume_attempts: int`
  - `module_timeout_minutes: int`
  - `verify_timeout_seconds: int`
  - `autonomy_mode: AutonomyMode`
  - `auto_pilot: bool`
  - `auto_pilot_max_modules: int`
  - `auto_slice: bool`
  - `verify_sandbox: SandboxMode`
  - `merge_strategy: MergeStrategy`
  - `push_after_pass: bool`
  - `outer_loop_ci: bool`
  - `graph_provider: GraphProvider`
  - `graph_blast_depth: int`
  - `preflight_llm: PreflightLlm`
  - `techintel_refresh_hours: int`
  - `completion_signals: list[CompletionSignal]`
  - `worker_priority: list[WorkerPriority]`
  - `daily_budget_usd: float | None`
  - `notify: list[NotificationChannel]`
  - `allowed_project_roots: list[str]`
  - `protected_paths: list[str]`
  - `api_host: Literal['127.0.0.1']`
  - `api_port: int`
- `class SupplyChainPolicy(FrozenModel)`
  - `min_release_age_days: int`
  - `allow_prerelease: bool`
  - `max_vuln_severity: Severity`
  - `binary_only_python: bool`
  - `ignore_npm_scripts: bool`
  - `typosquat_check: bool`
- `VALID_POLICY_TABLES: frozenset = frozenset({'licenses', 'autonomy', 'supply_chain', 'gates', 'research'})`
- `def default_data_dir() -> 'Path'`
- `def ensure_data_dirs(root: 'Path') -> 'DataDirs'`
- `def load_policy(path: 'Path') -> 'PolicyConfig'`
- `def load_settings(data_dir: 'Path | None' = None) -> 'Settings'`
- `def render_settings_toml(settings: 'Settings') -> 'str'`
- `def write_default_settings(path: 'Path') -> 'bool'`

### `app.core.redactor`

- `PATTERNS: dict = {'aws_access_key': re.compile('\\bAKIA[0-9A-Z]{16}\\b', re.ASCII), 'google_ap...`
- `class PatternHit`
  - `name: str`
  - `start: int`
  - `end: int`
  - `def __init__(self, name: 'str', start: 'int', end: 'int') -> None`
- `REDACTED: str = '[REDACTED]'`
- `class Redactor`
  - `def __init__(self) -> 'None'`
  - `def register(self, secret: 'str') -> 'None'`
  - `def unregister(self, secret: 'str') -> 'None'`
  - `def redact(self, text: 'str') -> 'str'`
  - `def redact_obj(self, value: 'object') -> 'object'`
  - `def find_patterns(self, text: 'str') -> 'list[PatternHit]'`
- `def get_redactor() -> 'Redactor'`
- `def high_entropy_tokens(text: 'str', *, min_len: 'int' = 24, threshold: 'float' = 4.5) -> 'list[str]'`
- `def shannon_entropy(value: 'str') -> 'float'`

### `app.core.paths`

- `RESERVED_NAMES: frozenset = frozenset({'NUL', 'LPT8', 'COM2', 'COM4', 'COM3', 'LPT1', 'AUX', 'COM7', 'COM...`
- `def is_reserved_windows_name(name: 'str') -> 'bool'`
- `def resolve_within(path: 'str | Path', allowed_roots: 'Sequence[Path]', *, must_exist: 'bool' = False) -> 'Path'`

### `app.core.winapi`

- `class IO_COUNTERS(Structure)`
- `class JOBOBJECT_BASIC_LIMIT_INFORMATION(Structure)`
- `class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(Structure)`
- `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: int = 8192`
- `class JobObject`
  - `def __init__(self, *, kill_on_close: 'bool' = True) -> 'None'`
  - `@property def closed(self)`
  - `def assign_pid(self, pid: 'int') -> 'None'`
  - `def terminate(self, exit_code: 'int' = 1) -> 'None'`
  - `def close(self) -> 'None'`
- `JobObjectExtendedLimitInformation: int = 9`
- `class LASTINPUTINFO(Structure)`
- `PROCESS_SET_QUOTA: int = 256`
- `PROCESS_TERMINATE: int = 1`
- `def get_idle_seconds() -> 'float'`
- `def is_windows() -> 'bool'`

### `app.core.safe_exec`

- `DEFAULT_ENV_ALLOWLIST: tuple = ('PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'USERPR...`
- `class ExecResult`
  - `args: tuple[str, ...]`
  - `returncode: int | None`
  - `stdout: str`
  - `stderr: str`
  - `timed_out: bool`
  - `truncated: bool`
  - `duration_s: float`
  - `def __init__(self, args: 'tuple[str, ...]', returncode: 'int | None', stdout: 'str', stderr: 'str', timed_out: 'bool', truncated: 'bool', duration_s: 'float') -> None`
- `def build_env(allowlist: 'Iterable[str]', extra: 'Mapping[str, str] | None' = None) -> 'dict[str, str]'`
- `def safe_run(args: 'Sequence[str]', *, cwd: 'Path', timeout_s: 'float', env_allowlist: 'Iterable[str]' = ('PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'OS'), extra_env: 'Mapping[str, str] | None' = None, max_output_bytes: 'int' = 1000000, stdin_text: 'str | None' = None) -> 'ExecResult'`
- `def safe_run_async(args: 'Sequence[str]', *, cwd: 'Path', timeout_s: 'float', env_allowlist: 'Iterable[str]' = ('PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'OS'), extra_env: 'Mapping[str, str] | None' = None, max_output_bytes: 'int' = 1000000, stdin_text: 'str | None' = None) -> 'ExecResult'`
- `def truncate_head_tail(text: 'str', max_bytes: 'int') -> 'tuple[str, bool]'`

### `app.core.security`

- `MASK: str = '••••••••••••'`
- `MAX_SECRET_LENGTH: int = 1024`
- `SERVICE_NAME: str = 'gladron_core'`
- `class SecretVault`
  - `def __init__(self, *, index_path: 'Path', backend: 'KeyringBackend | None' = None, trusted_backend_names: 'frozenset[str]' = frozenset({'WinVaultKeyring'}), service_name: 'str' = 'gladron_core', redactor: 'Redactor | None' = None) -> 'None'`
  - `def set(self, name: 'str', value: 'str') -> 'None'`
  - `def get(self, name: 'str') -> 'str'`
  - `def delete(self, name: 'str') -> 'None'`
  - `def list_names(self) -> 'list[str]'`
  - `def has(self, name: 'str') -> 'bool'`
  - `def masked(self, name: 'str') -> 'str'`
- `def mask_secret(value: 'str') -> 'str'`

### `app.core.git_guard`

- `DENY_NAME_PATTERNS: tuple = ('.env', '.env.*', '*.local.json', '*.pem', '*.key', '*.pfx', '*.p12', 'id_rs...`
- `class GuardViolation`
  - `path: str`
  - `line: int | None`
  - `rule: str`
  - `message: str`
  - `def __init__(self, path: 'str', line: 'int | None', rule: 'str', message: 'str') -> None`
- `def assert_clean_staging(repo: 'Path') -> 'None'`
- `def check_staged(repo: 'Path', *, redactor: 'Redactor | None' = None) -> 'list[GuardViolation]'`
- `def iter_added_lines(diff_text: 'str') -> 'Iterator[tuple[str, int, str]]'`
- `def list_staged_files(repo: 'Path') -> 'list[str]'`

### `app.core.state_machine`

- `ALLOWED: mappingproxy = mappingproxy({<RunState.IDLE: 'IDLE'>: frozenset({<RunState.INCEPTION: 'INCEP...`
- `HALTED: frozenset = frozenset({<RunState.HALTED_STALLED: 'HALTED_STALLED'>, <RunState.HALTED_POLI...`
- `RESUMABLE_DECISION: frozenset = frozenset({<RunState.INCEPTION: 'INCEPTION'>, <RunState.VERIFYING: 'VERIFYING...`
- `RESUMABLE_PAUSE: frozenset = frozenset({<RunState.DISPATCHED: 'DISPATCHED'>, <RunState.INCEPTION: 'INCEPTI...`
- `TERMINAL: frozenset = frozenset({<RunState.ABORTED: 'ABORTED'>, <RunState.COMPLETED: 'COMPLETED'>})`
- `def allowed_targets(src: 'RunState', previous: 'RunState | None' = None) -> 'frozenset[RunState]'`
- `def is_halted(state: 'RunState') -> 'bool'`
- `def is_terminal(state: 'RunState') -> 'bool'`
- `def validate_transition(src: 'RunState', dst: 'RunState', *, previous: 'RunState | None' = None) -> 'None'`

### `app.core.event_log`

- `class BusItem`
  - `seq: int`
  - `record: EventRecord`
  - `def __init__(self, seq: 'int', record: 'EventRecord') -> None`
- `class ChainVerification`
  - `ok: bool`
  - `checked: int`
  - `first_bad_seq: int | None`
  - `reason: str | None`
  - `def __init__(self, ok: 'bool', checked: 'int', first_bad_seq: 'int | None', reason: 'str | None') -> None`
- `class EventBus`
  - `def __init__(self, *, capacity: 'int' = 5000) -> 'None'`
  - `def subscribe(self, callback: 'Callable[[BusItem], None]') -> 'Callable[[], None]'`
  - `def publish(self, record: 'EventRecord') -> 'BusItem'`
  - `def recent(self, since_seq: 'int' = 0, project_id: 'str | None' = None) -> 'list[BusItem]'`
  - `def subscriber_count(self) -> 'int'`
- `class EventLog`
  - `def __init__(self, jsonl_dir: 'Path', redactor: 'Redactor', bus: 'EventBus | None' = None) -> 'None'`
  - `@property def bus(self)`
  - `@property def jsonl_dir(self)`
  - `@property def redactor(self)`
  - `def append(self, session: 'Session', *, project_id: 'str', type: 'str', payload: 'Mapping[str, object]') -> 'EventRecord'`
  - `def publish(self, record: 'EventRecord') -> 'BusItem | None'`
  - `def verify_chain(self, session: 'Session', project_id: 'str') -> 'ChainVerification'`
  - `def verify_jsonl(self, project_id: 'str') -> 'ChainVerification'`
- `class EventRecord`
  - `project_id: str`
  - `seq: int`
  - `type: str`
  - `payload: Mapping[str, object]`
  - `prev_hash: str`
  - `hash: str`
  - `created_at: datetime`
  - `def to_envelope(self, bus_seq: 'int') -> 'dict[str, object]'`
  - `def __init__(self, project_id: 'str', seq: 'int', type: 'str', payload: 'Mapping[str, object]', prev_hash: 'str', hash: 'str', created_at: 'datetime') -> None`
- `GENESIS_HASH: str = '0000000000000000000000000000000000000000000000000000000000000000'`
- `GLOBAL_PROJECT: str = 'global'`
- `def canonical_json(obj: 'Mapping[str, object]') -> 'str'`
- `def compute_hash(prev_hash: 'str', canonical: 'str') -> 'str'`

### `app.core.fsm_store`

- `class FsmStore`
  - `def __init__(self, session_factory: 'sessionmaker[Session]', event_log: 'EventLog') -> 'None'`
  - `@property def session_factory(self)`
  - `@property def event_log(self)`
  - `def get_state(self, project_id: 'str') -> 'tuple[RunState, int]'`
  - `def transition(self, project_id: 'str', dst: 'RunState', *, expected_version: 'int', reason: 'str', payload: 'Mapping[str, object] | None' = None) -> 'TransitionResult'`
- `class TransitionResult`
  - `project_id: str`
  - `previous_state: RunState`
  - `new_state: RunState`
  - `version: int`
  - `event: EventRecord`
  - `def __init__(self, project_id: 'str', previous_state: 'RunState', new_state: 'RunState', version: 'int', event: 'EventRecord') -> None`

### `app.core.auth`

- `MIN_TOKEN_LENGTH: int = 32`
- `class RateLimiter`
  - `def __init__(self, *, rate_per_s: 'float', burst: 'int', clock: 'Callable[[], float]' = <built-in function monotonic>, max_keys: 'int' = 10000) -> 'None'`
  - `def allow(self, key: 'str', cost: 'float' = 1.0) -> 'bool'`
  - `def retry_after_s(self, key: 'str', cost: 'float' = 1.0) -> 'float'`
- `class TicketStore`
  - `def __init__(self, *, ttl_s: 'float' = 30.0, max_tickets: 'int' = 1000, clock: 'Callable[[], float]' = <built-in function monotonic>) -> 'None'`
  - `def issue(self) -> 'str'`
  - `def consume(self, ticket: 'str | None') -> 'bool'`
- `class TokenAuth`
  - `def __init__(self, token: 'str | None' = None) -> 'None'`
  - `@property def token(self)`
  - `def verify(self, candidate: 'str | None') -> 'bool'`
  - `def verify_header(self, authorization: 'str | None') -> 'bool'`

### `app.core.middleware`

- `class BodySizeLimitMiddleware`
  - `def __init__(self, app: 'ASGIApp', *, max_bytes: 'int') -> 'None'`
  - `def __call__(self, scope: 'Scope', receive: 'Receive', send: 'Send') -> 'None'`
- `ERROR_STATUS: dict = {<class 'app.core.errors.AuthError'>: 401, <class 'app.core.errors.PathEscape...`
- `class HostGuardMiddleware`
  - `def __init__(self, app: 'ASGIApp', *, allowed_hosts: 'frozenset[str]') -> 'None'`
  - `def __call__(self, scope: 'Scope', receive: 'Receive', send: 'Send') -> 'None'`
- `class OriginGuardMiddleware`
  - `def __init__(self, app: 'ASGIApp', *, allowed_origins: 'frozenset[str]') -> 'None'`
  - `def __call__(self, scope: 'Scope', receive: 'Receive', send: 'Send') -> 'None'`
- `class RateLimitMiddleware`
  - `def __init__(self, app: 'ASGIApp', *, limiter: 'RateLimiter', exempt_paths: 'frozenset[str]' = frozenset()) -> 'None'`
  - `def __call__(self, scope: 'Scope', receive: 'Receive', send: 'Send') -> 'None'`
- `SECURITY_HEADERS: tuple = ((b'content-security-policy', b"default-src 'self'; frame-ancestors 'none'; o...`
- `STATE_CHANGING_METHODS: frozenset = frozenset({'PUT', 'PATCH', 'POST', 'DELETE'})`
- `class SecurityHeadersMiddleware`
  - `def __init__(self, app: 'ASGIApp') -> 'None'`
  - `def __call__(self, scope: 'Scope', receive: 'Receive', send: 'Send') -> 'None'`
- `def default_allowed_hosts(port: 'int') -> 'frozenset[str]'`
- `def default_allowed_origins(port: 'int', dev_port: 'int' = 5173) -> 'frozenset[str]'`
- `def error_body(code: 'str', message: 'str') -> 'bytes'`
- `def make_auth_dependency(token_auth: 'TokenAuth') -> 'Callable[[Request], None]'`
- `def send_json_error(send: 'Send', status: 'int', code: 'str', message: 'str', extra_headers: 'Sequence[tuple[bytes, bytes]]' = ()) -> 'None'`
- `def status_for(exc: 'GladronError') -> 'int'`

### `app.core.logging_setup`

- `HANDLER_TAG: str = 'gladron'`
- `class RedactingJsonFormatter(Formatter)`
  - `def __init__(self, redactor: 'Redactor') -> 'None'`
  - `@property def redactor(self)`
  - `def format(self, record: 'logging.LogRecord') -> 'str'`
- `STANDARD_LOGRECORD_ATTRS: frozenset = frozenset({'taskName', 'levelname', 'asctime', 'process', 'stack_info', 'mess...`
- `UTC: timezone = datetime.timezone.utc`
- `def configure_logging(logs_dir: 'Path', *, level: 'str' = 'INFO', redactor: 'Redactor | None' = None, console: 'bool' = True) -> 'None'`
- `def get_logger(name: 'str') -> 'logging.Logger'`

### `app.db.base`

- `class Base(DeclarativeBase)`
  - `def __init__(self: 'Any', **kwargs: 'Any') -> 'None'`
- `class IdMixin`
  - `id: Mapped[str]`
- `NAMING_CONVENTION: dict = {'ix': 'ix_%(column_0_label)s', 'uq': 'uq_%(table_name)s_%(column_0_name)s', ...`
- `class TimestampMixin`
  - `created_at: Mapped[datetime]`
  - `updated_at: Mapped[datetime]`
- `UTC: timezone = datetime.timezone.utc`
- `class UTCDateTime(TypeDecorator)`
  - `def process_bind_param(self, value: 'datetime | None', dialect: 'Dialect') -> 'datetime | None'`
  - `def process_result_value(self, value: 'datetime | None', dialect: 'Dialect') -> 'datetime | None'`
- `def str_enum(enum_cls: 'type[StrEnum]', name: 'str', length: 'int' = 32) -> 'sa.Enum'`

### `app.db.session`

- `def make_engine(db_path: 'Path | None' = None, *, echo: 'bool' = False) -> 'Engine'`
- `def make_session_factory(engine: 'Engine') -> 'sessionmaker[Session]'`
- `def session_scope(factory: 'sessionmaker[Session]') -> 'Iterator[Session]'`
- `def sqlite_url(db_path: 'Path') -> 'str'`

### `app.db.models_core`

- `class Attempt(Base, IdMixin, TimestampMixin)`
  - `module_id: Mapped[str]`
  - `number: Mapped[int]`
  - `ladder_level: Mapped[int]`
  - `prompt_text: Mapped[str]`
  - `context_sha256: Mapped[str]`
  - `worker_adapter: Mapped[str | None]`
  - `commit_sha: Mapped[str | None]`
  - `handoff_json: Mapped[dict[str, Any] | list[Any] | None]`
  - `failure_fingerprint: Mapped[str | None]`
  - `failure_class: Mapped[FailureClass | None]`
  - `passed: Mapped[bool | None]`
  - `started_at: Mapped[datetime | None]`
  - `finished_at: Mapped[datetime | None]`
  - `def __init__(self, **kwargs)`
- `class ChatSession(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `title: Mapped[str]`
  - `provider: Mapped[str | None]`
  - `model: Mapped[str | None]`
  - `def __init__(self, **kwargs)`
- `class GateResult(Base, IdMixin, TimestampMixin)`
  - `attempt_id: Mapped[str]`
  - `gate: Mapped[GateId]`
  - `status: Mapped[GateStatus]`
  - `findings_json: Mapped[list[Any]]`
  - `output_excerpt: Mapped[str]`
  - `duration_ms: Mapped[int]`
  - `def __init__(self, **kwargs)`
- `class Module(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `kind: Mapped[ModuleKind]`
  - `parent_id: Mapped[str | None]`
  - `order_index: Mapped[int]`
  - `title: Mapped[str]`
  - `description: Mapped[str]`
  - `acceptance_criteria: Mapped[list[Any]]`
  - `allowed_paths: Mapped[list[Any]]`
  - `allowed_dependencies: Mapped[list[Any]]`
  - `risk_tags: Mapped[list[Any]]`
  - `status: Mapped[ModuleStatus]`
  - `code_attempts: Mapped[int]`
  - `human_resume_budget: Mapped[int]`
  - `manual_override: Mapped[bool]`
  - `branch_name: Mapped[str | None]`
  - `checkpoint_ref: Mapped[str | None]`
  - `passed_ref: Mapped[str | None]`
  - `def __init__(self, **kwargs)`
- `class ModuleDependency(Base)`
  - `module_id: Mapped[str]`
  - `depends_on_module_id: Mapped[str]`
  - `def __init__(self, **kwargs)`
- `class ModuleFile(Base, TimestampMixin)`
  - `module_id: Mapped[str]`
  - `path: Mapped[str]`
  - `last_commit: Mapped[str | None]`
  - `def __init__(self, **kwargs)`
- `class Project(Base, IdMixin, TimestampMixin)`
  - `name: Mapped[str]`
  - `target_repo_path: Mapped[str]`
  - `base_branch: Mapped[str]`
  - `spec_markdown: Mapped[str]`
  - `settings_json: Mapped[dict[str, Any]]`
  - `run_state: Mapped[RunState]`
  - `run_version: Mapped[int]`
  - `resume_state: Mapped[RunState | None]`
  - `current_module_id: Mapped[str | None]`
  - `auto_pilot: Mapped[bool]`
  - `autonomy_mode: Mapped[AutonomyMode]`
  - `contract_version: Mapped[int]`
  - `modules: Mapped[list[Module]]`
  - `chat_sessions: Mapped[list[ChatSession]]`
  - `def __init__(self, **kwargs)`

### `app.db.models_ext`

- `class Adr(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `adr_key: Mapped[str]`
  - `title: Mapped[str]`
  - `status: Mapped[AdrStatus]`
  - `body_markdown: Mapped[str]`
  - `enforce_json: Mapped[dict[str, Any]]`
  - `supersedes_key: Mapped[str | None]`
  - `def __init__(self, **kwargs)`
- `class Arr(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `module_id: Mapped[str | None]`
  - `title: Mapped[str]`
  - `justification: Mapped[str]`
  - `proposed_diff: Mapped[str]`
  - `status: Mapped[ArrStatus]`
  - `decided_at: Mapped[datetime | None]`
  - `decision_note: Mapped[str]`
  - `def __init__(self, **kwargs)`
- `class CodeMapState(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `commit_sha: Mapped[str]`
  - `provider: Mapped[str]`
  - `provider_version: Mapped[str | None]`
  - `schema_version: Mapped[str | None]`
  - `built_at: Mapped[datetime]`
  - `status: Mapped[str]`
  - `stats_json: Mapped[dict[str, Any]]`
  - `def __init__(self, **kwargs)`
- `class ContractFreeze(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `contract_version: Mapped[int]`
  - `files_json: Mapped[dict[str, Any]]`
  - `module_id: Mapped[str | None]`
  - `def __init__(self, **kwargs)`
- `class CostLedger(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str | None]`
  - `provider: Mapped[str]`
  - `model: Mapped[str]`
  - `purpose: Mapped[str]`
  - `tokens_in: Mapped[int]`
  - `tokens_out: Mapped[int]`
  - `estimated_cost_usd: Mapped[float]`
  - `def __init__(self, **kwargs)`
- `class DependencyProfile(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str | None]`
  - `name: Mapped[str]`
  - `ecosystem: Mapped[str]`
  - `version: Mapped[str | None]`
  - `verdict: Mapped[Verdict]`
  - `profile_json: Mapped[dict[str, Any]]`
  - `evidence_json: Mapped[list[Any]]`
  - `def __init__(self, **kwargs)`
- `class Event(Base)`
  - `id: Mapped[int]`
  - `project_id: Mapped[str]`
  - `seq: Mapped[int]`
  - `type: Mapped[str]`
  - `payload_json: Mapped[dict[str, Any]]`
  - `prev_hash: Mapped[str]`
  - `hash: Mapped[str]`
  - `created_at: Mapped[datetime]`
  - `def __init__(self, **kwargs)`
- `class RuleProposal(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `kind: Mapped[ProposalKind]`
  - `text: Mapped[str]`
  - `reason: Mapped[str]`
  - `scope: Mapped[str]`
  - `source_event: Mapped[str]`
  - `status: Mapped[ProposalStatus]`
  - `payload_json: Mapped[dict[str, Any]]`
  - `def __init__(self, **kwargs)`
- `class StrategyOutcome(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str]`
  - `module_id: Mapped[str | None]`
  - `attempt_number: Mapped[int]`
  - `template_version: Mapped[str]`
  - `ladder_level: Mapped[int]`
  - `context_json: Mapped[dict[str, Any]]`
  - `adapter: Mapped[str | None]`
  - `tokens_in: Mapped[int]`
  - `tokens_out: Mapped[int]`
  - `attempts_to_pass: Mapped[int | None]`
  - `passed: Mapped[bool | None]`
  - `def __init__(self, **kwargs)`
- `class TechComponent(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str | None]`
  - `component_id: Mapped[str]`
  - `kind: Mapped[str]`
  - `pinned: Mapped[str | None]`
  - `latest_stable: Mapped[str | None]`
  - `status: Mapped[str]`
  - `license: Mapped[str | None]`
  - `data_json: Mapped[dict[str, Any]]`
  - `def __init__(self, **kwargs)`
- `class UpdateProposal(Base, IdMixin, TimestampMixin)`
  - `project_id: Mapped[str | None]`
  - `component_id: Mapped[str]`
  - `current_version: Mapped[str | None]`
  - `proposed_version: Mapped[str]`
  - `severity: Mapped[str]`
  - `status: Mapped[ProposalStatus]`
  - `evidence_json: Mapped[list[Any]]`
  - `def __init__(self, **kwargs)`

### `app.db.migrate`

- `def alembic_config(db_url: 'str') -> 'Config'`
- `def current_revision(db_path: 'Path') -> 'str | None'`
- `def run_migrations(db_path: 'Path') -> 'None'`

### `app.api.health`

- `def build_health_router(token_auth: 'TokenAuth', ticket_store: 'TicketStore') -> 'APIRouter'`

### `app.api.ws`

- `def build_ws_router(ticket_store: 'TicketStore', event_bus: 'EventBus') -> 'APIRouter'`

### `app.main`

- `def create_app(*, settings: 'Settings', token_auth: 'TokenAuth | None' = None, event_bus: 'EventBus | None' = None, routers: 'Sequence[Any]' = (), lifespan: 'Lifespan[FastAPI] | None' = None) -> 'FastAPI'`

### `app.__main__`

- `def assert_loopback(host: 'str') -> 'None'`
- `def build_app(settings: 'Settings', dirs: 'DataDirs', *, token: 'str | None' = None) -> 'tuple[FastAPI, TokenAuth]'`
- `def main(argv: 'Sequence[str] | None' = None) -> 'int'`

## 6. As-built public API of Module 2 (generated)

### app.memory.actor

- class UserActor
  - def __init__(self, name: 'str', channel: "Literal['api', 'cli', 'tray']") -> None
- VALID_CHANNELS: frozenset = frozenset({'api', 'tray', 'cli'})
- def require_user(actor: 'object') -> 'UserActor'

### app.memory.brain_store

- class BrainStore
  - def __init__(self, root: 'Path', *, redactor: 'Redactor | None' = None, lock_timeout_s: 'float' = 10.0) -> 'None'
  - def append_text(self, rel: 'str', text: 'str') -> 'str'
  - def delete(self, rel: 'str') -> 'bool'
  - def exists(self, rel: 'str') -> 'bool'
  - def for_project(projects_dir: 'Path', project_id: 'str', *, redactor: 'Redactor | None' = None) -> 'BrainStore'
  - def job_lock(self, name: 'str', *, wait_s: 'float' = 0.0, stale_after_s: 'float' = 900.0) -> 'Iterator[bool]'
  - def list_files(self, rel_dir: 'str' = '', *, suffix: 'str | None' = None) -> 'list[str]'
  - def read_bytes(self, rel: 'str', *, max_bytes: 'int' = 5000000) -> 'bytes'
  - def read_text(self, rel: 'str', *, max_bytes: 'int' = 2000000) -> 'str'
  - def resolve(self, rel: 'str') -> 'Path'
  - def scaffold(self) -> 'list[str]'
  - def tree(self, *, max_entries: 'int' = 500) -> 'list[str]'
  - def write_bytes(self, rel: 'str', data: 'bytes') -> 'str'
  - def write_core(self, text: 'str', *, actor: 'UserActor', confirmed: 'bool') -> 'str'
  - def write_protected(self, rel: 'str', text: 'str', *, actor: 'UserActor') -> 'str'
  - def write_text(self, rel: 'str', text: 'str', *, redact: 'bool' = True) -> 'str'
- DEFAULT_CORE_MD: str = '# Core invariants\n\n1. You are the Worker. The Gladron ...
- LOCK_DIR: str = '.locks'
- MAX_BINARY_BYTES: int = 5000000
- MAX_FILE_BYTES: int = 2000000
- PROTECTED_RELS: frozenset = frozenset({'Rules.md', 'Core.md', 'knowledge/rules-archiv...
- class UserActor
  - def __init__(self, name: 'str', channel: "Literal['api', 'cli', 'tray']") -> None
- def make_brain_for(projects_dir: 'Path', *, redactor: 'Redactor | None' = None) -> 'Callable[[str], BrainStore]'
- def require_user(actor: 'object') -> 'UserActor'
- def validate_project_id(project_id: 'str') -> 'str'

### app.memory.rules

- ARCHIVE_REL: str = 'knowledge/rules-archive.md'
- class BrainStore
  - def __init__(self, root: 'Path', *, redactor: 'Redactor | None' = None, lock_timeout_s: 'float' = 10.0) -> 'None'
  - def append_text(self, rel: 'str', text: 'str') -> 'str'
  - def delete(self, rel: 'str') -> 'bool'
  - def exists(self, rel: 'str') -> 'bool'
  - def for_project(projects_dir: 'Path', project_id: 'str', *, redactor: 'Redactor | None' = None) -> 'BrainStore'
  - def job_lock(self, name: 'str', *, wait_s: 'float' = 0.0, stale_after_s: 'float' = 900.0) -> 'Iterator[bool]'
  - def list_files(self, rel_dir: 'str' = '', *, suffix: 'str | None' = None) -> 'list[str]'
  - def read_bytes(self, rel: 'str', *, max_bytes: 'int' = 5000000) -> 'bytes'
  - def read_text(self, rel: 'str', *, max_bytes: 'int' = 2000000) -> 'str'
  - def resolve(self, rel: 'str') -> 'Path'
  - def scaffold(self) -> 'list[str]'
  - def tree(self, *, max_entries: 'int' = 500) -> 'list[str]'
  - def write_bytes(self, rel: 'str', data: 'bytes') -> 'str'
  - def write_core(self, text: 'str', *, actor: 'UserActor', confirmed: 'bool') -> 'str'
  - def write_protected(self, rel: 'str', text: 'str', *, actor: 'UserActor') -> 'str'
  - def write_text(self, rel: 'str', text: 'str', *, redact: 'bool' = True) -> 'str'
- RULES_REL: str = 'Rules.md'
- RULE_CAP: int = 60
- class Rule
  - rule_id: str
  - text: str
  - reason: str
  - scope: str
  - source: RuleSource
  - added: date
- class RuleSource
  - def __init__(self, *args, **kwds)
- class RulesStore
  - def __init__(self, brain: 'BrainStore') -> 'None'
  - def add(self, text: 'str', *, reason: 'str' = '', scope: 'str' = 'all', source: 'RuleSource', actor: 'UserActor') -> 'Rule'
  - def archive(self, rule_ids: 'Sequence[str]', *, actor: 'UserActor') -> 'list[str]'
  - def archive_candidates(self, count: 'int' = 10) -> 'list[Rule]'
  - def get(self, rule_id: 'str') -> 'Rule'
  - def list_active(self, scopes: 'Collection[str]' = ('all',)) -> 'list[Rule]'
  - def malformed_lines(self) -> 'list[str]'
- SIMILARITY_THRESHOLD: float = 0.85
- class UserActor
  - def __init__(self, name: 'str', channel: "Literal['api', 'cli', 'tray']") -> None
- def format_rule_line(rule: 'Rule') -> 'str'
- def normalize_for_similarity(text: 'str') -> 'str'
- def parse_rule_line(line: 'str') -> 'Rule | None'
- def parse_rules(markdown: 'str') -> 'tuple[list[Rule], list[str]]'
- def render_for_prompt(rules: 'Sequence[Rule]') -> 'str'
- def require_user(actor: 'object') -> 'UserActor'
- def sanitize_rule_text(value: 'str') -> 'str'
- def similarity(a: 'str', b: 'str') -> 'float'

### app.memory.proposals

- class ProposalKind
  - def __init__(self, *args, **kwds)
- class ProposalService
  - def __init__(self, session_factory: 'sessionmaker[Session]', *, brain_for: 'Callable[[str], BrainStore]', clock: 'Callable[[], datetime]' = <function utcnow at 0x0000020BB8AF45E0>) -> 'None'
  - def approve(self, proposal_id: 'str', *, actor: 'UserActor', edited_text: 'str | None' = None, edited_scope: 'str | None' = None) -> 'ProposalView'
  - def create(self, *, project_id: 'str', kind: 'ProposalKind', text: 'str', reason: 'str' = '', scope: 'str' = 'all', source_event: 'str', payload: 'Mapping[str, object] | None' = None) -> 'ProposalView'
  - def get(self, proposal_id: 'str') -> 'ProposalView'
  - def list(self, project_id: 'str', *, status: 'ProposalStatus | None' = None, kind: 'ProposalKind | None' = None, limit: 'int' = 200) -> 'list[ProposalView]'
  - def pending_count(self, project_id: 'str') -> 'int'
  - def propose_archive(self, project_id: 'str', *, count: 'int' = 10) -> 'ProposalView | None'
  - def reject(self, proposal_id: 'str', *, actor: 'UserActor', note: 'str' = '') -> 'ProposalView'
- class ProposalStatus
  - def __init__(self, *args, **kwds)
- class ProposalView
  - id: str
  - project_id: str
  - kind: ProposalKind
  - text: str
  - reason: str
  - scope: str
  - source_event: str
  - status: ProposalStatus
  - payload: dict
  - created_at: datetime
- class UserActor
  - def __init__(self, name: 'str', channel: "Literal['api', 'cli', 'tray']") -> None
- def require_user(actor: 'object') -> 'UserActor'

### app.memory.hook_engine

- class AttemptFacts
  - def __init__(self, number: 'int', ladder_level: 'int', passed: 'bool | None', failure_fingerprint: 'str | None', adapter: 'str | None', finished_at: 'str | None') -> None
- class CorrectionHit
  - def __init__(self, kind: 'CorrectionKind', language: "Literal['en', 'tr']", statement: 'str') -> None
- class CorrectionKind
  - def __init__(self, *args, **kwds)
- class CorrectionOutcome
  - def __init__(self, status: "Literal['ignored', 'no_match', 'proposal_created', 'proposal_exists', 'rule_saved']", proposal_id: 'str | None', rule_id: 'str | None', hit: 'CorrectionHit | None') -> None
- FAILURE_PATTERN_MIN_COUNT: int = 3
- FAILURE_PATTERN_MIN_MODULES: int = 2
- class HookEngine
  - def __init__(self, *, session_factory: 'sessionmaker[Session]', brain_for: 'Callable[[str], BrainStore]', proposals: 'ProposalService', scheduler: 'Callable[[str], None] | None' = None) -> 'None'
  - def on_failure_pattern(self, project_id: 'str', fingerprint: 'str', count: 'int', *, module_ids: 'Sequence[str]', sample_message: 'str') -> 'ProposalView | None'
  - def on_module_end(self, project_id: 'str', module_id: 'str') -> 'list[str]'
  - def on_session_start(self, project_id: 'str') -> 'list[str]'
  - def on_user_correction(self, project_id: 'str', text: 'str', *, origin: 'str', source_event: 'str', actor: 'UserActor | None' = None, save_as_rule: 'bool' = False) -> 'CorrectionOutcome'
- class ModuleFacts
  - def __init__(self, order_index: 'int', title: 'str', kind: 'str', status: 'str', code_attempts: 'int', files: 'tuple[str, ...]', summary: 'str', open_questions: 'tuple[str, ...]') -> None
- USER_ORIGIN: str = 'user_chat'
- def detect_correction(text: 'str') -> 'CorrectionHit | None'
- def normalize_tr(text: 'str') -> 'str'
- def render_last_session(project_name: 'str', module: 'ModuleFacts | None', attempts: 'Sequence[AttemptFacts]') -> 'str'
- def render_threads(modules: 'Sequence[ModuleFacts]') -> 'str'

### app.memory.adr

- ADR_TRANSITIONS: dict = {<AdrStatus.PROPOSED: 'PROPOSED'>: frozenset({<AdrStatus....
- class AdrDoc
  - key: str
  - title: str
  - status: AdrStatus
  - date: date
  - supersedes: str | None
  - enforce: EnforceRules
  - body_markdown: str
- class AdrService
  - def __init__(self, session_factory: 'sessionmaker[Session]', *, brain_for: 'Callable[[str], BrainStore]') -> 'None'
  - def accept(self, project_id: 'str', key: 'str', *, actor: 'UserActor') -> 'AdrDoc'
  - def create(self, project_id: 'str', doc: 'AdrDoc') -> 'AdrDoc'
  - def enforce_rules_for(self, project_id: 'str', module_id: 'str | None' = None) -> 'EnforceRules'
  - def get(self, project_id: 'str', key: 'str') -> 'AdrDoc'
  - def import_from_markdown(self, project_id: 'str', markdown: 'str') -> 'AdrDoc'
  - def list(self, project_id: 'str', *, status: 'AdrStatus | None' = None) -> 'list[AdrDoc]'
  - def next_key(self, project_id: 'str') -> 'str'
  - def reject(self, project_id: 'str', key: 'str', *, actor: 'UserActor') -> 'AdrDoc'
  - def repo_files(self, project_id: 'str', key: 'str') -> 'dict[str, str]'
  - def supersede(self, project_id: 'str', old_key: 'str', new_key: 'str', *, actor: 'UserActor') -> 'AdrDoc'
  - def update_draft(self, project_id: 'str', key: 'str', *, actor: 'UserActor', title: 'str | None' = None, body_markdown: 'str | None' = None, enforce: 'EnforceRules | None' = None) -> 'AdrDoc'
- class EnforceRules
  - forbidden_dependencies: tuple
  - required_layers: tuple
  - forbidden_imports: tuple
  - runtime_constraints: dict
  - no_network_at_runtime_for: tuple
  - def is_empty(self) -> 'bool'
- def adr_filename(doc: 'AdrDoc') -> 'str'
- def apply_polished_body(doc: 'AdrDoc', polished: 'str') -> 'AdrDoc'
- def draft_from_facts(*, key: 'str', module_order: 'int', module_title: 'str', diff_stat: 'str', decisions: 'Sequence[str]', findings_summary: 'Sequence[str]', new_dependencies: 'Sequence[str]', on: 'date') -> 'AdrDoc'
- def merge_enforce(items: 'Sequence[EnforceRules]') -> 'EnforceRules'
- def parse_adr(markdown: 'str') -> 'AdrDoc'
- def render_adr(doc: 'AdrDoc') -> 'str'
- def slugify(title: 'str') -> 'str'

### app.memory.context_builder

- class BuiltContext
  - def __init__(self, text: 'str', sha256: 'str', tokens: 'int', sections: 'tuple[SectionReport, ...]', over_budget: 'bool', failed_providers: 'tuple[str, ...]') -> None
- class ContextBuilder
  - def __init__(self, providers: 'Iterable[ContextSectionProvider]' = ()) -> 'None'
  - def build(self, request: 'ContextRequest') -> 'BuiltContext'
  - def register(self, provider: 'ContextSectionProvider') -> 'None'
- class ContextRequest
  - def __init__(self, project_id: 'str', module_id: 'str | None', purpose: 'str', attempt: 'int' = 1, budget_tokens: 'int' = 24000, extras: 'Mapping[str, object]' = <factory>) -> None
- class ContextSectionProvider
  - def __init__(self, *args, **kwargs)
  - def render(self, request: 'ContextRequest') -> 'Section | None'
- PRIORITY: dict = {'INVARIANTS': 0, 'MODULE_SPEC': 5, 'ACTIVE_RULES': 10, '...
- SECTION_ORDER: tuple = ('INVARIANTS', 'ACTIVE_RULES', 'ADR_CONSTRAINTS', 'TECH_L...
- SECTION_TITLES: dict = {'INVARIANTS': 'Invariants', 'ACTIVE_RULES': 'Active rule...
- class SectionReport
  - def __init__(self, name: 'str', priority: 'int', tokens: 'int', truncated: 'bool', dropped: 'bool') -> None
- TRUNCATION_MARKER: str = '\n[... truncated by Gladron to fit the context budget ...]'
- def estimate_tokens(text: 'str') -> 'int'
- def fence_untrusted(label: 'str', text: 'str', *, max_chars: 'int' = 20000) -> 'str'

### app.memory.providers

- class ActiveRulesProvider
  - def __init__(self, brain_for: 'Callable[[str], BrainStore]') -> 'None'
  - def render(self, request: 'ContextRequest') -> 'Section | None'
- class AdrConstraintsProvider
  - def __init__(self, adrs: 'AdrService') -> 'None'
  - def render(self, request: 'ContextRequest') -> 'Section | None'
- class FailureContextProvider
  - def __init__(self) -> 'None'
  - def render(self, request: 'ContextRequest') -> 'Section | None'
- class InvariantsProvider
  - def __init__(self, brain_for: 'Callable[[str], BrainStore]') -> 'None'
  - def render(self, request: 'ContextRequest') -> 'Section | None'
- class ModuleSpecProvider
  - def __init__(self, session_factory: 'sessionmaker[Session]', *, protected_paths: 'Callable[[str], Sequence[str]]') -> 'None'
  - def render(self, request: 'ContextRequest') -> 'Section | None'
- class ThreadSummaryProvider
  - def __init__(self, brain_for: 'Callable[[str], BrainStore]') -> 'None'
  - def render(self, request: 'ContextRequest') -> 'Section | None'
- def default_providers(*, brain_for: 'Callable[[str], BrainStore]', adrs: 'AdrService', session_factory: 'sessionmaker[Session]', protected_paths: 'Callable[[str], Sequence[str]]') -> 'list[ContextSectionProvider]'

### app.memory.mirror

- ALLOWED_TARGETS: tuple = ('AGENTS.md', '.agents/rules/gladron-rules.md')
- BLOCK_NOTE: str = '<!-- Gladron Core regenerates this block (rules, code-ma...
- MARKER_BEGIN: str = '<!-- GLADRON:BEGIN generated-rules -->'
- MARKER_END: str = '<!-- GLADRON:END generated-rules -->'
- class MirrorInputs
  - def __init__(self, rules: 'Sequence[Rule]', codemap_text: 'str | None' = None, techlock_text: 'str | None' = None, adr_lines: 'Sequence[str]' = ()) -> None
- class MirrorWriter
  - def __init__(self, *, repo_for: 'Callable[[str], Path]', brain_for: 'Callable[[str], BrainStore]', adrs: 'AdrService | None' = None, targets: 'Sequence[str]' = ('AGENTS.md',)) -> 'None'
  - def build_inputs(self, project_id: 'str', *, codemap_text: 'str | None' = None, techlock_text: 'str | None' = None) -> 'MirrorInputs'
  - def write(self, project_id: 'str', inputs: 'MirrorInputs') -> 'list[str]'
- STANDING_DIRECTIVES: tuple = ('Optimize for performance and memory.', 'Secure by defau...
- def merge_block(existing: 'str', block: 'str') -> 'str'
- def render_block(inputs: 'MirrorInputs') -> 'str'

### app.memory.telemetry

- class LadderStats
  - def __init__(self, ladder_level: 'int', attempts: 'int', passes: 'int', pass_rate: 'float') -> None
- MIN_SAMPLE_FOR_COMPARISON: int = 10
- class TelemetryStore
  - def __init__(self, session_factory: 'sessionmaker[Session]', *, brain_for: 'Callable[[str], BrainStore]') -> 'None'
  - def by_ladder_level(self, project_id: 'str') -> 'list[LadderStats]'
  - def by_template(self, project_id: 'str') -> 'list[TemplateStats]'
  - def compare_templates(self, project_id: 'str', a: 'str', b: 'str') -> 'TemplateComparison | None'
  - def export_rows(self, project_id: 'str', *, limit: 'int' = 1000) -> 'list[dict[str, object]]'
  - def finalize(self, project_id: 'str', module_id: 'str', *, passed: 'bool', attempts_to_pass: 'int | None') -> 'int'
  - def mark_attempt(self, project_id: 'str', module_id: 'str', attempt_number: 'int', *, passed: 'bool') -> 'None'
  - def record_attempt(self, project_id: 'str', module_id: 'str', attempt_number: 'int', *, template_version: 'str', ladder_level: 'int', sections: 'Mapping[str, int]', adapter: 'str | None', tokens_in: 'int' = 0, tokens_out: 'int' = 0) -> 'str'
- class TemplateComparison
  - def __init__(self, a: 'str', b: 'str', modules_a: 'int', modules_b: 'int', mean_attempts_a: 'float', mean_attempts_b: 'float', difference: 'float') -> None
- class TemplateStats
  - def __init__(self, template_version: 'str', modules: 'int', passed_modules: 'int', mean_attempts_to_pass: 'float | None', mean_tokens: 'float') -> None

### app.memory.llm_protocol

- class DisabledLLM
  - def complete(self, *, purpose: 'str', system: 'str', user: 'str', max_tokens: 'int' = 1000) -> 'str'
- class FakeLLM
  - def __init__(self, responses: 'Sequence[str | Exception]' = (), *, default: 'str' = '') -> 'None'
  - def complete(self, *, purpose: 'str', system: 'str', user: 'str', max_tokens: 'int' = 1000) -> 'str'
- class FakeLLMCall
  - def __init__(self, purpose: 'str', system: 'str', user: 'str', max_tokens: 'int') -> None
- class LLMClient
  - def __init__(self, *args, **kwargs)
  - def complete(self, *, purpose: 'str', system: 'str', user: 'str', max_tokens: 'int' = 1000) -> 'str'
- LLM_TIMEOUT_S: float = 60.0
- def complete_with_timeout(client: 'LLMClient', *, timeout_s: 'float' = 60.0, purpose: 'str', system: 'str', user: 'str', max_tokens: 'int' = 1000) -> 'str'

### app.memory.jobs

- class CompileResult
  - def __init__(self, status: "Literal['compiled', 'skipped_already_ran', 'busy']", index_path: 'str', concept_path: 'str | None', llm: "Literal['written', 'skipped', 'failed']") -> None
- class DailyFlush
  - def __init__(self, *, session_factory: 'sessionmaker[Session]', brain_for: 'Callable[[str], BrainStore]', llm: 'LLMClient | None' = None, clock: 'Callable[[], datetime]' = <function utcnow at 0x0000020BB8AF45E0>, timeout_s: 'float' = 60.0) -> 'None'
  - def run(self, project_id: 'str', *, day: 'date | None' = None) -> 'FlushResult'
- class FlushResult
  - def __init__(self, status: "Literal['written', 'busy']", path: 'str', llm_summary: "Literal['written', 'skipped', 'failed']") -> None
- class JobScheduler
  - def __init__(self, flush: 'DailyFlush', compiler: 'KnowledgeCompiler') -> 'None'
  - def schedule(self, project_id: 'str') -> 'None'
- class KnowledgeCompiler
  - def __init__(self, *, session_factory: 'sessionmaker[Session]', brain_for: 'Callable[[str], BrainStore]', llm: 'LLMClient | None' = None, clock: 'Callable[[], datetime]' = <function utcnow at 0x0000020BB8AF45E0>, timeout_s: 'float' = 60.0) -> 'None'
  - def run(self, project_id: 'str', *, force: 'bool' = False) -> 'CompileResult'
- LLM_BEGIN: str = '<!-- GLADRON:LLM-SUMMARY:BEGIN -->'
- LLM_END: str = '<!-- GLADRON:LLM-SUMMARY:END -->'

### app.api.memory

- class AdrDetail
  - key: str
  - title: str
  - status: AdrStatus
  - date: date
  - supersedes: str | None
  - enforce: EnforceRules
  - body_markdown: str
  - markdown: str
- class AdrDoc
  - key: str
  - title: str
  - status: AdrStatus
  - date: date
  - supersedes: str | None
  - enforce: EnforceRules
  - body_markdown: str
- class AdrService
  - def __init__(self, session_factory: 'sessionmaker[Session]', *, brain_for: 'Callable[[str], BrainStore]') -> 'None'
  - def accept(self, project_id: 'str', key: 'str', *, actor: 'UserActor') -> 'AdrDoc'
  - def create(self, project_id: 'str', doc: 'AdrDoc') -> 'AdrDoc'
  - def enforce_rules_for(self, project_id: 'str', module_id: 'str | None' = None) -> 'EnforceRules'
  - def get(self, project_id: 'str', key: 'str') -> 'AdrDoc'
  - def import_from_markdown(self, project_id: 'str', markdown: 'str') -> 'AdrDoc'
  - def list(self, project_id: 'str', *, status: 'AdrStatus | None' = None) -> 'list[AdrDoc]'
  - def next_key(self, project_id: 'str') -> 'str'
  - def reject(self, project_id: 'str', key: 'str', *, actor: 'UserActor') -> 'AdrDoc'
  - def repo_files(self, project_id: 'str', key: 'str') -> 'dict[str, str]'
  - def supersede(self, project_id: 'str', old_key: 'str', new_key: 'str', *, actor: 'UserActor') -> 'AdrDoc'
  - def update_draft(self, project_id: 'str', key: 'str', *, actor: 'UserActor', title: 'str | None' = None, body_markdown: 'str | None' = None, enforce: 'EnforceRules | None' = None) -> 'AdrDoc'
- class ApproveProposalRequest
  - text: str | None
  - scope: str | None
- class BrainFileResponse
  - path: str
  - content: str
  - truncated: bool
- class BrainStore
  - def __init__(self, root: 'Path', *, redactor: 'Redactor | None' = None, lock_timeout_s: 'float' = 10.0) -> 'None'
  - def append_text(self, rel: 'str', text: 'str') -> 'str'
  - def delete(self, rel: 'str') -> 'bool'
  - def exists(self, rel: 'str') -> 'bool'
  - def for_project(projects_dir: 'Path', project_id: 'str', *, redactor: 'Redactor | None' = None) -> 'BrainStore'
  - def job_lock(self, name: 'str', *, wait_s: 'float' = 0.0, stale_after_s: 'float' = 900.0) -> 'Iterator[bool]'
  - def list_files(self, rel_dir: 'str' = '', *, suffix: 'str | None' = None) -> 'list[str]'
  - def read_bytes(self, rel: 'str', *, max_bytes: 'int' = 5000000) -> 'bytes'
  - def read_text(self, rel: 'str', *, max_bytes: 'int' = 2000000) -> 'str'
  - def resolve(self, rel: 'str') -> 'Path'
  - def scaffold(self) -> 'list[str]'
  - def tree(self, *, max_entries: 'int' = 500) -> 'list[str]'
  - def write_bytes(self, rel: 'str', data: 'bytes') -> 'str'
  - def write_core(self, text: 'str', *, actor: 'UserActor', confirmed: 'bool') -> 'str'
  - def write_protected(self, rel: 'str', text: 'str', *, actor: 'UserActor') -> 'str'
  - def write_text(self, rel: 'str', text: 'str', *, redact: 'bool' = True) -> 'str'
- class BrainTreeResponse
  - files: list
- class ContextBuilder
  - def __init__(self, providers: 'Iterable[ContextSectionProvider]' = ()) -> 'None'
  - def build(self, request: 'ContextRequest') -> 'BuiltContext'
  - def register(self, provider: 'ContextSectionProvider') -> 'None'
- class ContextRequest
  - def __init__(self, project_id: 'str', module_id: 'str | None', purpose: 'str', attempt: 'int' = 1, budget_tokens: 'int' = 24000, extras: 'Mapping[str, object]' = <factory>) -> None
- class ContextResponse
  - text: str
  - sha256: str
  - tokens: int
  - sections: list
  - over_budget: bool
- class CorrectionHitModel
  - kind: str
  - language: str
  - statement: str
- class CorrectionRequest
  - text: str
  - source_event: str
- class CorrectionResponse
  - status: str
  - proposal_id: str | None
  - rule_id: str | None
  - hit: app.api.memory.CorrectionHitModel | None
- class CreateRuleRequest
  - text: str
  - reason: str
  - scope: str
- class HookEngine
  - def __init__(self, *, session_factory: 'sessionmaker[Session]', brain_for: 'Callable[[str], BrainStore]', proposals: 'ProposalService', scheduler: 'Callable[[str], None] | None' = None) -> 'None'
  - def on_failure_pattern(self, project_id: 'str', fingerprint: 'str', count: 'int', *, module_ids: 'Sequence[str]', sample_message: 'str') -> 'ProposalView | None'
  - def on_module_end(self, project_id: 'str', module_id: 'str') -> 'list[str]'
  - def on_session_start(self, project_id: 'str') -> 'list[str]'
  - def on_user_correction(self, project_id: 'str', text: 'str', *, origin: 'str', source_event: 'str', actor: 'UserActor | None' = None, save_as_rule: 'bool' = False) -> 'CorrectionOutcome'
- class LadderStatsModel
  - ladder_level: int
  - attempts: int
  - passes: int
  - pass_rate: float
- MAX_FILE_PREVIEW_BYTES: int = 204800
- class ProposalService
  - def __init__(self, session_factory: 'sessionmaker[Session]', *, brain_for: 'Callable[[str], BrainStore]', clock: 'Callable[[], datetime]' = <function utcnow at 0x0000020BB8AF45E0>) -> 'None'
  - def approve(self, proposal_id: 'str', *, actor: 'UserActor', edited_text: 'str | None' = None, edited_scope: 'str | None' = None) -> 'ProposalView'
  - def create(self, *, project_id: 'str', kind: 'ProposalKind', text: 'str', reason: 'str' = '', scope: 'str' = 'all', source_event: 'str', payload: 'Mapping[str, object] | None' = None) -> 'ProposalView'
  - def get(self, proposal_id: 'str') -> 'ProposalView'
  - def list(self, project_id: 'str', *, status: 'ProposalStatus | None' = None, kind: 'ProposalKind | None' = None, limit: 'int' = 200) -> 'list[ProposalView]'
  - def pending_count(self, project_id: 'str') -> 'int'
  - def propose_archive(self, project_id: 'str', *, count: 'int' = 10) -> 'ProposalView | None'
  - def reject(self, proposal_id: 'str', *, actor: 'UserActor', note: 'str' = '') -> 'ProposalView'
- class ProposalView
  - id: str
  - project_id: str
  - kind: ProposalKind
  - text: str
  - reason: str
  - scope: str
  - source_event: str
  - status: ProposalStatus
  - payload: dict
  - created_at: datetime
- class ProposeArchiveRequest
  - count: int
- class RejectProposalRequest
  - note: str
- class Rule
  - rule_id: str
  - text: str
  - reason: str
  - scope: str
  - source: RuleSource
  - added: date
- class RuleSource
  - def __init__(self, *args, **kwds)
- class RulesResponse
  - rules: list
  - malformed: list
- class RulesStore
  - def __init__(self, brain: 'BrainStore') -> 'None'
  - def add(self, text: 'str', *, reason: 'str' = '', scope: 'str' = 'all', source: 'RuleSource', actor: 'UserActor') -> 'Rule'
  - def archive(self, rule_ids: 'Sequence[str]', *, actor: 'UserActor') -> 'list[str]'
  - def archive_candidates(self, count: 'int' = 10) -> 'list[Rule]'
  - def get(self, rule_id: 'str') -> 'Rule'
  - def list_active(self, scopes: 'Collection[str]' = ('all',)) -> 'list[Rule]'
  - def malformed_lines(self) -> 'list[str]'
- class SectionReportModel
  - name: str
  - priority: int
  - tokens: int
  - truncated: bool
  - dropped: bool
- class TelemetryStore
  - def __init__(self, session_factory: 'sessionmaker[Session]', *, brain_for: 'Callable[[str], BrainStore]') -> 'None'
  - def by_ladder_level(self, project_id: 'str') -> 'list[LadderStats]'
  - def by_template(self, project_id: 'str') -> 'list[TemplateStats]'
  - def compare_templates(self, project_id: 'str', a: 'str', b: 'str') -> 'TemplateComparison | None'
  - def export_rows(self, project_id: 'str', *, limit: 'int' = 1000) -> 'list[dict[str, object]]'
  - def finalize(self, project_id: 'str', module_id: 'str', *, passed: 'bool', attempts_to_pass: 'int | None') -> 'int'
  - def mark_attempt(self, project_id: 'str', module_id: 'str', attempt_number: 'int', *, passed: 'bool') -> 'None'
  - def record_attempt(self, project_id: 'str', module_id: 'str', attempt_number: 'int', *, template_version: 'str', ladder_level: 'int', sections: 'Mapping[str, int]', adapter: 'str | None', tokens_in: 'int' = 0, tokens_out: 'int' = 0) -> 'str'
- class TelemetrySummaryResponse
  - by_template: list
  - by_ladder_level: list
- class TemplateStatsModel
  - template_version: str
  - modules: int
  - passed_modules: int
  - mean_attempts_to_pass: float | None
  - mean_tokens: float
- class UserActor
  - def __init__(self, name: 'str', channel: "Literal['api', 'cli', 'tray']") -> None
- def build_memory_router(*, token_auth: 'TokenAuth', brain_for: 'Callable[[str], BrainStore]', proposals: 'ProposalService', adrs: 'AdrService', context_builder: 'ContextBuilder', session_factory: 'sessionmaker[Session]', hooks: 'HookEngine | None' = None, telemetry: 'TelemetryStore | None' = None) -> 'APIRouter'
- def render_adr(doc: 'AdrDoc') -> 'str'
- def validate_project_id(project_id: 'str') -> 'str'

Later modules must not change these signatures without updating this catalog first.

### Section Priority and Ordering

| Section Name | Priority | Title | Truncatable |
|---|---|---|---|
| INVARIANTS | 0 | Invariants | No |
| MODULE_SPEC | 5 | Module spec | Yes |
| ACTIVE_RULES | 10 | Active rules | No |
| FAILURE_CONTEXT | 15 | Failure context | Yes |
| ADR_CONSTRAINTS | 20 | Architecture decisions (binding) | Yes |
| TECH_LOCK | 30 | Tech lock | Yes |
| CODE_MAP | 60 | Code map | Yes |
| THREAD_SUMMARY | 70 | Thread summary | Yes |
| INTERFACE_SKELETON | 80 | Interface skeleton (signatures only) | Yes |


## 7. As-built M14 surface (generated appendix)

### 7.1 Endpoints added in M14

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/llm/brands` | 10 provider brands with key presence (never values) and catalog status |
| GET | `/api/llm/catalog` | `{brands, models}` merged live/seed catalog |
| GET | `/api/projects/{project_id}/llm/usage` | `{by_model, items, totals, spent_today_usd, daily_budget_usd}` |
| PUT | `/api/projects/{project_id}/llm/routes` | Per-project routes including `fallback_provider` / `fallback_model` |
| POST | `/api/workspace/pick-folder` | `{cancelled, path}` native folder picker |
| POST | `/api/workspace/inspect` | `{path}` -> bounded folder inspection |
| POST | `/api/workspace/roots` | `{path}` -> `{added, roots}` |
| GET | `/api/projects/{pid}/analysis` | `{status, inspection, summary_markdown, error_code}` |
| POST | `/api/projects/{pid}/analysis/approve` | `{init_git, initial_commit}` -> `{status}` |
| GET/POST | `/api/projects/{pid}/chats` | list (auto-creates `Chat 1`) / create `{title?}` |
| PATCH/DELETE | `/api/projects/{pid}/chats/{chat_id}` | rename `{title}` / delete (last chat replaced by `Chat 1`) |
| GET/POST | `/api/projects/{pid}/chats/{chat_id}/messages` | cursor page `before`, `limit` 1..200 / send `{content}` |

`POST /api/projects` now returns `onboarding_status` (`ready` or `pending_approval`) and
`is_existing_codebase` (both default to `ready` / `false` for older clients).

### 7.2 Value types and defaults

- `RouteEntry`: `provider`, `model`, `custom?`, `fallback_provider?: str | None = None`, `fallback_model?: str | None = None`.
- `ProviderBrand`: `id`, `label`, `keyless`, `local`, `key_set`, `models`, `status`, `fetched_at`.
- `FolderInspection`: `exists`, `is_empty`, `file_count`, `truncated`, `has_git`, `languages`, `manifests`, `size_bytes`, `requires_approval`.
- `AnalysisState`: `status` in `pending_approval|analyzing|ready|failed`, `inspection`, `summary_markdown`, `error_code`.
- `ChatSession`: `id`, `title`, `provider`, `model`, `created_at`, `updated_at`.
- `ChatMessage`: `id`, `role` in `user|assistant|system`, `content`, `provider`, `model`, `used_fallback`, `tokens_in`, `tokens_out`, `created_at`.
- `SendMessageResponse`: `user_message`, `assistant_message | null` (never faked), `system_message | null`.
- `app.llm.router.classify_quota(exc) -> bool`: rate-limit/quota keywords, with non-quota exceptions excluded; quota-only routing records `used_fallback=True` on the fallback response.

### 7.3 Workspace roots and inspection

- `class WorkspaceRoots(Sequence[Path])`: `__getitem__/__len__/__iter__`, `add(path) -> Path` (validates then persists via `save_settings`). Initial items are `Settings.allowed_project_roots` plus `DataDirs.projects` and `DataDirs.root`.
- `check_user_folder(raw: str) -> Path`: rejects empty/NUL, UNC/`\\?\`, relative paths, drive roots, reserved device names, and anything inside `%WINDIR%`, `%ProgramFiles%`, `%ProgramFiles(x86)%`, `%ProgramData%`, `%APPDATA%`, `%LOCALAPPDATA%`, or the Gladron data dir; resolves junctions and re-checks case-insensitively.
- `inspect_folder(path: str | Path) -> FolderInspection`: bounded at 20 000 entries, depth 8, 3 s; skips `.git node_modules .venv venv __pycache__ dist build target .next`; ignores `.git .gladron_brain Thumbs.db desktop.ini .DS_Store` for emptiness.
- `app.api.workspace.build_workspace_router(*, token_auth, roots, session_factory, map_manager, brain_for, folder_picker)` and `app.api.chats.build_chats_router(*, token_auth, session_factory, router, brain_for)` are registered by `bootstrap.build_runtime`.

### 7.4 Frontend stores (Zustand)

- `useProjectsStore`: `projects`, `activeProjectId`, `analysis: Record<pid, AnalysisState>`, `inspect/pickFolder/addRoot`, `loadAnalysis`, `approveAnalysis` (1.5 s poll only while `analyzing`, stops on ready/failed/switch/unmount, 10 min cap), `stopAnalysisPolling`.
- `useChatsStore`: `byProject[pid] = {sessions, activeId, messages, hasMore, sending}` with `load/create/rename/remove/select/loadMore/send`; sends are optimistic with rollback.
- `useSettingsStore`: `catalog`, `syncModels`, `usageByProject`, `routesByProject` plus `routes` (selected project view), `putKey(provider, value)` writing `vaultKeyFor(provider) = "llm.<provider>"`.
