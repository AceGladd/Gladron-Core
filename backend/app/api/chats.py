"""Project-scoped chat API: session CRUD, message history, and grounded completions."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Protocol

from fastapi import APIRouter, Depends, Query
from pydantic import Field, ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.health import register_active_task_counter
from app.core.auth import TokenAuth
from app.core.errors import ConfigError, GladronError, NotFoundError, ValidationFailure
from app.core.event_log import EventLog
from app.core.flight_log import FlightRecorder
from app.core.ids import sha256_hex, to_iso_z
from app.core.middleware import make_auth_dependency
from app.core.preflight import PreflightBlockedError, run_preflight_check
from app.core.redactor import get_redactor
from app.core.task_loop import (
    AutonomousTaskLoop,
    GateCheckSummary,
    PendingRetryTicket,
    TaskStageEvent,
    load_retry_ticket,
    save_retry_ticket,
)
from app.core.types import FrozenModel
from app.db import models_core
from app.db.models_chat import ChatMessage, ChatSession
from app.db.models_ext import CodeMapState
from app.db.session import session_scope
from app.llm.providers.antigravity_cli import (
    DEFAULT_AGY_AGENT_TIMEOUT_S,
    TaskCancelledError,
    cancel_cli_processes,
    reset_cli_execution_scope,
    set_cli_execution_scope,
)
from app.llm.router import Route
from app.llm.types import (
    CompletionResponse,
    LLMAuthError,
    LLMMessage,
    PrivacyBlocked,
    Purpose,
)
from app.memory.brain_store import BrainStore
from app.memory.checkpoint import run_session_checkpoint
from app.memory.context_builder import (
    BatchCompactionPolicy,
    CompactionState,
    HistoryTurn,
    compile_cache_stable_prompt,
    estimate_tokens,
    lint_zone_a_prefix,
    mask_turn_observations,
)
from app.memory.global_rules import merge_global_and_project_rules, read_rules_file
from app.memory.hook_engine import USER_ORIGIN, HookEngine
from app.memory.lesson_store import LessonStore, SecretInLessonError, load_brain_profile
from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever, is_ack_message

logger = logging.getLogger(__name__)

__all__ = [
    "ChatCompleter",
    "ChatExchangeResponse",
    "ChatSummary",
    "CreateChatRequest",
    "DeleteChatResponse",
    "MessageView",
    "PendingRetryTicket",
    "PostMessageRequest",
    "RenameChatRequest",
    "RetryApprovalRequest",
    "active_chat_job_count",
    "build_chats_router",
    "cancel_chat_jobs",
    "has_active_chat_job",
]

DEFAULT_CHAT_TITLE: Final[str] = "New chat"
FIRST_CHAT_TITLE: Final[str] = "Chat 1"
MAX_CONTENT_CHARS: Final[int] = 32_000
MAX_CONTEXT_FILE_CHARS: Final[int] = 200_000
MAX_HISTORY_ROWS: Final[int] = 500
CONTEXT_TOKEN_CAP: Final[int] = 3_500
CONTEXT_SOURCE_TOKEN_CAP: Final[int] = 1_400
CONTEXT_MAP_TOKEN_CAP: Final[int] = 600
CONTEXT_CONVENTIONS_TOKEN_CAP: Final[int] = 400
HISTORY_TOKEN_CAP: Final[int] = 4_000
HISTORY_VERBATIM_TURNS: Final[int] = 6
OLDER_TURN_TOKEN_CAP: Final[int] = 240
DEFAULT_CHAT_COMPACTION_POLICY: Final[BatchCompactionPolicy] = BatchCompactionPolicy(
    trigger_tokens=12_000,
    target_tokens=4_000,
    keep_recent_turns=4,
)
_CHAT_CACHE_STATE_DIR: Final[str] = ".chat_cache_state"
_SAFE_CHAT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_OLDER_TURN_COMPACT_MARKER: Final[str] = "\n[... older turn compacted ...]"
_FENCED_CODE_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"```([^\n`]*)\n(.*?)```",
    re.DOTALL,
)
_LONG_LINE_CHARS: Final[int] = 360
DEFAULT_PAGE_LIMIT: Final[int] = 50
MAX_PAGE_LIMIT: Final[int] = 200
ANALYSIS_REL: Final[str] = "PROJECT_ANALYSIS.md"
ANALYSIS_DIR: Final[str] = ".gladron_brain"
GRAPH_REPORT_REL: Final[tuple[str, str]] = ("graphify-out", "GRAPH_REPORT.md")
TITLE_MAX_CHARS: Final[int] = 60

NO_ROUTE_INSTRUCTION: Final[str] = (
    "No model is configured for this project. "
    "Configure this project's model in Settings \u2192 Models, then send the message again."
)
AUTH_INSTRUCTION: Final[str] = (
    "The configured provider key is missing or invalid. "
    "Add a valid key in Settings \u2192 Models, then send the message again."
)
PRIVACY_INSTRUCTION: Final[str] = (
    "Privacy policy blocked this request. "
    "Choose a permitted or local model in Settings \u2192 Models, then send the message again."
)

_PREAMBLE: Final[str] = (
    "You are Gladron's project assistant. Answer using the project context below. "
    "If the context is insufficient, say so plainly."
)
_TRUNCATION_MARKER: Final[str] = "\n[... context truncated to fit the budget ...]"


class ChatCompleter(Protocol):
    """Structural subset of `LLMRouter` used for chat completions."""

    async def complete(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int = 1000,
        timeout_s: float = 60.0,
        cwd: Path | None = None,
        execution_mode: Literal["plan", "accept-edits"] = "plan",
    ) -> CompletionResponse: ...


_ACTIVE_JOBS_LOCK: threading.Lock = threading.Lock()
_ACTIVE_CHAT_JOBS: dict[tuple[str, str], set[asyncio.Task[ChatExchangeResponse]]] = {}
_ACTIVE_CHAT_STARTED_AT: dict[tuple[str, str], str] = {}

_ERROR_RECOVERY_HINTS: dict[str, str] = {
    "TASK_CANCELLED": "Execution paused or stopped by user.",
    "LLM_TIMEOUT": (
        "Execution exceeded the active runtime ceiling. "
        "Consider splitting the task into smaller steps."
    ),
    "LLM_QUOTA_EXHAUSTED": (
        "Provider quota exhausted. Wait for quota reset or switch model/provider in Settings."
    ),
    "LLM_RATE_LIMITED": (
        "Rate limit persisted after automatic retries. "
        "Wait briefly or switch provider/model in Settings."
    ),
    "LLM_PROVIDER_DOWN": (
        "Provider or CLI remained unreachable after health-check retries. "
        "Run Doctor or check Settings."
    ),
    "LLM_BAD_REQUEST": "Invalid model or request payload. Check the selected model in Settings.",
    "BUDGET_EXCEEDED": "Project daily budget limit reached. Adjust budget settings to continue.",
    "EXEC_ERROR": "Subprocess execution failed. Inspect workspace permissions and Doctor diagnostics.",
    "EXEC_TIMEOUT": "Subprocess command timed out. Check for stalled child commands or retry.",
}


def has_active_chat_job(project_id: str, chat_id: str) -> bool:
    """Return True if a background automation turn is currently running for `(project_id, chat_id)`."""
    with _ACTIVE_JOBS_LOCK:
        return bool(_ACTIVE_CHAT_JOBS.get((project_id, chat_id)))


def active_chat_job_count(project_id: str | None = None) -> int:
    """Return total active background chat automation turns globally or for a project."""
    with _ACTIVE_JOBS_LOCK:
        if project_id is None:
            return sum(len(tasks) for tasks in _ACTIVE_CHAT_JOBS.values())
        return sum(
            len(tasks)
            for (pid, _), tasks in _ACTIVE_CHAT_JOBS.items()
            if pid == project_id
        )


def active_chat_started_at(project_id: str, chat_id: str) -> str | None:
    """Return ISO-8601 UTC start timestamp for an active background chat turn, if running."""
    with _ACTIVE_JOBS_LOCK:
        if not _ACTIVE_CHAT_JOBS.get((project_id, chat_id)):
            return None
        return _ACTIVE_CHAT_STARTED_AT.get((project_id, chat_id))


def _register_chat_job(
    project_id: str,
    chat_id: str,
    task: asyncio.Task[ChatExchangeResponse],
) -> None:
    with _ACTIVE_JOBS_LOCK:
        bucket = _ACTIVE_CHAT_JOBS.setdefault((project_id, chat_id), set())
        bucket.add(task)
        _ACTIVE_CHAT_STARTED_AT.setdefault((project_id, chat_id), to_iso_z(datetime.now(UTC)))


def _unregister_chat_job(
    project_id: str,
    chat_id: str,
    task: asyncio.Task[ChatExchangeResponse],
) -> None:
    with _ACTIVE_JOBS_LOCK:
        bucket = _ACTIVE_CHAT_JOBS.get((project_id, chat_id))
        if bucket is not None:
            bucket.discard(task)
            if not bucket:
                _ACTIVE_CHAT_JOBS.pop((project_id, chat_id), None)
                _ACTIVE_CHAT_STARTED_AT.pop((project_id, chat_id), None)


def cancel_chat_jobs(project_id: str | None = None, chat_id: str | None = None) -> int:
    """Cancel active CLI subprocesses and background chat tasks for a project, chat, or all."""
    cli_cancelled = cancel_cli_processes(project_id=project_id, chat_id=chat_id)
    with _ACTIVE_JOBS_LOCK:
        tasks: list[asyncio.Task[ChatExchangeResponse]] = []
        for (pid, cid), bucket in _ACTIVE_CHAT_JOBS.items():
            if project_id is not None and pid != project_id:
                continue
            if chat_id is not None and cid != chat_id:
                continue
            tasks.extend(t for t in bucket if not t.done())

    task_cancelled = 0
    for task in tasks:
        try:
            loop = task.get_loop()
            loop.call_soon_threadsafe(task.cancel)
            task_cancelled += 1
        except RuntimeError:
            if task.cancel():
                task_cancelled += 1
    return max(cli_cancelled, task_cancelled)


def _format_halted_system_message(exc: BaseException) -> str:
    """Format an unrecoverable error into a deterministic diagnostic chat notice."""
    redactor = get_redactor()
    if isinstance(exc, PreflightBlockedError):
        return redactor.redact(exc.message).strip()
    if isinstance(exc, asyncio.CancelledError):
        return (
            "[AUTOMATION HALTED — ERROR_CODE: TASK_CANCELLED] "
            "Execution paused or stopped by user."
        )
    if isinstance(exc, ConfigError):
        return f"[AUTOMATION HALTED — ERROR_CODE: {exc.code}] {NO_ROUTE_INSTRUCTION}"
    if isinstance(exc, LLMAuthError):
        return f"[AUTOMATION HALTED — ERROR_CODE: {exc.code}] {AUTH_INSTRUCTION}"
    if isinstance(exc, PrivacyBlocked):
        return f"[AUTOMATION HALTED — ERROR_CODE: {exc.code}] {PRIVACY_INSTRUCTION}"
    if isinstance(exc, GladronError):
        code = exc.code or "GLADRON_ERROR"
        detail = redactor.redact(exc.message).strip() or code
        hint = _ERROR_RECOVERY_HINTS.get(code, "")
        suffix = f" {hint}" if hint and hint.lower() not in detail.lower() else ""
        return f"[AUTOMATION HALTED — ERROR_CODE: {code}] {detail}{suffix}"
    return (
        "[AUTOMATION HALTED — ERROR_CODE: INTERNAL_ERROR] "
        f"Unexpected execution failure ({type(exc).__name__}). Check local flight logs for details."
    )


class ChatSummary(FrozenModel):
    id: str
    title: str
    provider: str | None
    model: str | None
    created_at: str
    updated_at: str
    active_job: bool = False
    active_job_started_at: str | None = None


class MessageView(FrozenModel):
    id: str
    role: str
    content: str
    provider: str | None
    model: str | None
    used_fallback: bool
    tokens_in: int
    tokens_out: int
    tokens_cache_read: int = 0
    tokens_cache_write: int = 0
    cache_hit_ratio: float = 0.0
    cache_savings_usd: float = 0.0
    active_tier: str | None = None
    tiers_used: list[str] = Field(default_factory=list)
    runner_kind: str | None = None
    quota_5h_used_pct: float | None = None
    quota_7d_used_pct: float | None = None
    created_at: str


class CreateChatRequest(FrozenModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)


class RenameChatRequest(FrozenModel):
    title: str = Field(min_length=1, max_length=120)


class DeleteChatResponse(FrozenModel):
    deleted: bool


class AskModelSelection(FrozenModel):
    provider: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class PostMessageRequest(FrozenModel):
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    mode: Literal["agent", "ask"] = "agent"
    ask_model: AskModelSelection | None = None


class RetryApprovalRequest(FrozenModel):
    """Explicit human confirmation to retry a halted task once or abort permanently."""

    ticket_id: str = Field(min_length=1, max_length=64)
    decision: Literal["retry", "abort"]
    additional_guidance: str | None = Field(default=None, max_length=2_000)


class TaskVerificationSummary(FrozenModel):
    """Compact verification & token economy summary attached to verified chat turns."""

    status: str
    attempts: int
    max_attempts: int
    files_changed: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    gate_results: list[GateCheckSummary] = Field(default_factory=list)
    worker_tool: str = "antigravity_cli"
    model_tier: Literal["primary", "small_fast"] = "primary"
    active_tier: str = "tier2_coder"
    tiers_used: list[str] = Field(default_factory=list)
    runner_kind: str = "CLI"
    gear_used: str = "gear2_cli"
    tier0_autofix_saves: int = 0
    need_context_count: int = 0
    diff_coverage_pct: float | None = None
    estimated_cost_usd: float = 0.0
    prompt_tokens_estimated: int = 0
    raw_log_tokens: int = 0
    sliced_log_tokens: int = 0
    brain_updated: bool = False
    halt_reason: str | None = None
    retry_ticket: PendingRetryTicket | None = None


class ChatExchangeResponse(FrozenModel):
    user_message: MessageView
    assistant_message: MessageView | None = None
    system_message: MessageView | None = None
    tokens_cache_read: int = 0
    tokens_cache_write: int = 0
    cache_hit_ratio: float = 0.0
    cache_savings_usd: float = 0.0
    session_tokens_cache_read: int = 0
    session_tokens_cache_write: int = 0
    session_cache_hit_ratio: float = 0.0
    session_cache_savings_usd: float = 0.0
    compaction_performed: bool = False
    zone_a_sha256: str | None = None
    verification: TaskVerificationSummary | None = None


class _MessageCacheMetrics(FrozenModel):
    tokens_cache_read: int = 0
    tokens_cache_write: int = 0
    cache_hit_ratio: float = 0.0
    cache_savings_usd: float = 0.0
    active_tier: str | None = None
    tiers_used: list[str] = Field(default_factory=list)
    runner_kind: str | None = None
    quota_5h_used_pct: float | None = None
    quota_7d_used_pct: float | None = None


class _ChatCacheState(FrozenModel):
    compacted_up_to_message_id: str | None = None
    compacted_summary: str | None = None
    session_tokens_in: int = 0
    session_tokens_cache_read: int = 0
    session_tokens_cache_write: int = 0
    session_cache_savings_usd: float = 0.0
    message_cache: dict[str, _MessageCacheMetrics] = Field(default_factory=dict)

    @property
    def session_cache_hit_ratio(self) -> float:
        total_in = (
            self.session_tokens_in
            + self.session_tokens_cache_read
            + self.session_tokens_cache_write
        )
        if total_in <= 0:
            return 0.0
        return self.session_tokens_cache_read / total_in


def _chat_cache_state_path(brain: BrainStore, chat_id: str) -> Path | None:
    if not _SAFE_CHAT_ID_RE.fullmatch(chat_id):
        return None
    return brain.root / _CHAT_CACHE_STATE_DIR / f"{chat_id}.json"


def _load_chat_cache_state(brain: BrainStore, chat_id: str) -> _ChatCacheState:
    path = _chat_cache_state_path(brain, chat_id)
    if path is None or not path.is_file():
        return _ChatCacheState()
    try:
        raw = path.read_text(encoding="utf-8")
        return _ChatCacheState.model_validate(json.loads(raw))
    except (OSError, json.JSONDecodeError, ValidationError):
        return _ChatCacheState()


def _save_chat_cache_state(brain: BrainStore, chat_id: str, state: _ChatCacheState) -> None:
    path = _chat_cache_state_path(brain, chat_id)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f"{path.name}.tmp.{uuid.uuid4().hex}"
        tmp.write_text(
            json.dumps(state.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(path)
    except OSError as exc:
        logger.debug("Unable to persist chat cache state for %s: %s", chat_id, exc)


def _delete_chat_cache_state(brain: BrainStore, chat_id: str) -> None:
    path = _chat_cache_state_path(brain, chat_id)
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("Unable to remove chat cache state for %s: %s", chat_id, exc)


def _chat_summary(
    chat: ChatSession,
    *,
    active_job: bool = False,
    active_job_started_at: str | None = None,
) -> ChatSummary:
    return ChatSummary(
        id=chat.id,
        title=chat.title,
        provider=chat.provider,
        model=chat.model,
        created_at=to_iso_z(chat.created_at),
        updated_at=to_iso_z(chat.updated_at),
        active_job=active_job,
        active_job_started_at=active_job_started_at if active_job else None,
    )


def _message_view(
    message: ChatMessage,
    *,
    cache_metrics: _MessageCacheMetrics | None = None,
) -> MessageView:
    metrics = cache_metrics if cache_metrics is not None else _MessageCacheMetrics()
    return MessageView(
        id=message.id,
        role=message.role,
        content=message.content,
        provider=message.provider,
        model=message.model,
        used_fallback=message.used_fallback,
        tokens_in=message.tokens_in,
        tokens_out=message.tokens_out,
        tokens_cache_read=metrics.tokens_cache_read,
        tokens_cache_write=metrics.tokens_cache_write,
        cache_hit_ratio=metrics.cache_hit_ratio,
        cache_savings_usd=metrics.cache_savings_usd,
        active_tier=metrics.active_tier,
        tiers_used=list(metrics.tiers_used),
        runner_kind=metrics.runner_kind,
        quota_5h_used_pct=metrics.quota_5h_used_pct,
        quota_7d_used_pct=metrics.quota_7d_used_pct,
        created_at=to_iso_z(message.created_at),
    )


def _cap_tokens(text: str, cap: int) -> str:
    """Trim text to at most `cap` estimated tokens, appending a visible marker."""
    if estimate_tokens(text) <= cap:
        return text
    max_chars = max(0, cap * 4 - len(_TRUNCATION_MARKER))
    return text[:max_chars] + _TRUNCATION_MARKER


def _read_optional_text(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(MAX_CONTEXT_FILE_CHARS)
    except OSError:
        return ""


_GLOBAL_CONCISE_ENGLISH_RULE: Final[str] = (
    "MANDATORY FINAL RESPONSE RULE (ALL PROJECTS): Respond strictly in English in at most "
    "200 characters total. No markdown essays or bullet lists."
)


def _mode_preamble(repo_path: Path, mode: Literal["agent", "ask"]) -> str:
    if mode == "agent":
        return (
            f"You are Gladron's project agent running directly inside the repository at {repo_path}. "
            "You can inspect, search, edit, create, and delete files in this repository as requested "
            "and answer the user directly. Do not claim you cannot modify files. "
            "Strictly obey EVERY rule in Active Rules without skipping any (including output "
            f"language, format, and character limits). {_GLOBAL_CONCISE_ENGLISH_RULE} "
            "Use the project context below when helpful."
        )
    return (
        f"You are Gladron's project assistant running in read-only Ask mode inside {repo_path}. "
        "Strictly obey EVERY rule in Active Rules without skipping any (including output "
        f"language, format, and character limits). {_GLOBAL_CONCISE_ENGLISH_RULE} "
        f"{_PREAMBLE}"
    )


_MAX_CONTEXT_TOP_LEVEL_DIRS: Final[int] = 15
_ANALYSIS_SKIP_META_PREFIXES: Final[tuple[str, ...]] = (
    "- repository:",
    "- analyzed_at:",
    "- files:",
    "- size_bytes:",
    "- truncated:",
    "- git:",
)


def _split_analysis_sections(
    markdown: str,
    map_headings: frozenset[str],
) -> tuple[str, str]:
    """Split PROJECT_ANALYSIS.md into priority map summary and remaining overview text."""
    map_lines: list[str] = []
    overview_lines: list[str] = []
    in_map_section = False
    for raw in markdown.splitlines():
        stripped = raw.strip()
        if stripped.startswith("## "):
            in_map_section = stripped[3:].strip().lower() in map_headings
            target = map_lines if in_map_section else overview_lines
            target.append(stripped)
            continue
        if stripped.startswith("# "):
            in_map_section = False
            overview_lines.append(stripped)
            continue
        target = map_lines if in_map_section else overview_lines
        if stripped or (target and target[-1] != ""):
            target.append(raw if not in_map_section else stripped)
    return "\n".join(map_lines).strip(), "\n".join(overview_lines).strip()


def _compact_rules(rules: str, repo_path: Path) -> str:
    """Filter root-guide duplicates, drop redundant headings, and fold policy/verify lists."""
    root_docs = [name for name in ("AGENTS.md", "CLAUDE.md") if (repo_path / name).is_file()]
    prefixes = tuple(f"- [{doc}]" for doc in root_docs)
    filtered: list[str] = []
    policy_items: list[str] = []
    verify_cmds: list[str] = []
    in_verify = False
    for raw in rules.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("# ") and stripped[2:].strip().lower() in {"rules", "active rules"}:
            in_verify = False
            continue
        if stripped.startswith("## "):
            heading = stripped[3:].strip().lower()
            if heading == "verification commands":
                in_verify = True
                continue
            in_verify = False
            filtered.append(stripped)
            continue
        if in_verify:
            item = stripped.lstrip("- ").strip().strip("`")
            if item:
                verify_cmds.append(item)
            continue
        if prefixes and stripped.startswith(prefixes):
            continue
        if stripped.startswith("- [policy.toml] "):
            policy_items.append(stripped[len("- [policy.toml] ") :].strip())
            continue
        filtered.append(raw.rstrip())
    if policy_items:
        filtered.append(f"- [policy.toml] {'; '.join(policy_items)}")
    if verify_cmds:
        filtered.append(f"- Verification commands: {', '.join(verify_cmds)}")
    text = "\n".join(filtered).strip()
    if not root_docs:
        return text
    missing_docs = [doc for doc in root_docs if doc not in text]
    if not missing_docs:
        return text
    note = f"- Root guides: {', '.join(missing_docs)} (loaded by CLI)."
    return f"{note}\n{text}".strip() if text else note


def _analysis_section_headings(analysis: str) -> frozenset[str]:
    """Return lowercased H2 heading titles present in a PROJECT_ANALYSIS.md document."""
    return frozenset(
        raw.strip()[3:].strip().lower()
        for raw in analysis.splitlines()
        if raw.strip().startswith("## ")
    )


def _filter_redundant_conventions(
    conventions: str,
    *,
    analysis: str,
    rules: str,
) -> str:
    """Drop CONVENTIONS.md lines already covered by PROJECT_ANALYSIS.md or Rules.md."""
    analysis_headings = _analysis_section_headings(analysis)
    has_verify_in_rules = "verification commands" in rules.lower()
    redundant_prefixes: list[str] = []
    if "languages" in analysis_headings:
        redundant_prefixes.append("- languages:")
    if "manifests" in analysis_headings:
        redundant_prefixes.append("- manifests:")
    if "entry points" in analysis_headings:
        redundant_prefixes.append("- entry points:")
    if "test frameworks" in analysis_headings:
        redundant_prefixes.append("- test frameworks:")
    if has_verify_in_rules:
        redundant_prefixes.append("- verify gates:")

    kept: list[str] = []
    for raw in conventions.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("# ") and stripped[2:].strip().lower() == "conventions":
            continue
        lowered = stripped.lower()
        if any(lowered.startswith(prefix) for prefix in redundant_prefixes):
            continue
        kept.append(raw.rstrip())
    return "\n".join(kept).strip()


def _compact_top_level_tree(
    tree_lines: Sequence[str],
    *,
    max_dirs: int = _MAX_CONTEXT_TOP_LEVEL_DIRS,
) -> str:
    """Collapse a depth-2 tree block into a single line of top-level directory names."""
    dirs: list[str] = []
    for raw in tree_lines:
        if raw.startswith((" ", "\t")):
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("```"):
            continue
        if stripped.endswith("/"):
            dirs.append(stripped)
    if not dirs:
        return ""
    if len(dirs) > max_dirs:
        return f"- Top-level dirs: {', '.join(dirs[:max_dirs])}, ..."
    return f"- Top-level dirs: {', '.join(dirs)}"


def _compact_map_sections(map_text: str) -> str:
    """Fold entry points, test frameworks, and unique key modules into compact lines."""
    buckets: dict[str, list[str]] = {}
    order: list[str] = []
    current = ""
    for raw in map_text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("## "):
            current = stripped[3:].strip().lower()
            if current not in buckets:
                buckets[current] = []
                order.append(current)
            continue
        item = stripped[2:].strip() if stripped.startswith("- ") else stripped
        if item:
            buckets.setdefault(current, []).append(item)
            if current not in order:
                order.append(current)

    entry_paths = set(buckets.get("entry points", ()))
    lines: list[str] = []
    for key in order:
        items = buckets.get(key, [])
        if not items:
            continue
        if key == "entry points":
            lines.append(f"- Entry points: {', '.join(items)}")
        elif key == "test frameworks":
            lines.append(f"- Test frameworks: {', '.join(items)}")
        elif key == "key architectural modules":
            unique_mods = [
                item for item in items if item.split(" (", 1)[0].strip() not in entry_paths
            ]
            selected = unique_mods if unique_mods else items
            lines.append(f"- Key modules: {', '.join(selected)}")
        elif key == "code map":
            lines.append(f"- Code map: {' | '.join(items)}")
        else:
            label = key.title() if key else "Map"
            lines.append(f"- {label}: {', '.join(items)}")
    return "\n".join(lines).strip()


def _compact_analysis_overview(overview: str) -> str:
    """Compact PROJECT_ANALYSIS.md overview sections and collapse depth-2 directory trees."""
    lines: list[str] = []
    current_heading = ""
    section_lines: list[str] = []

    def _flush() -> None:
        if not section_lines:
            return
        if current_heading == "languages":
            items = [ln.strip()[2:].strip() for ln in section_lines if ln.strip().startswith("- ")]
            if items:
                lines.append(f"- Languages: {', '.join(items)}")
        elif current_heading == "manifests":
            items = [ln.strip()[2:].strip() for ln in section_lines if ln.strip().startswith("- ")]
            if items:
                lines.append(f"- Manifests: {', '.join(items)}")
        elif current_heading.startswith("top-level tree"):
            compact_tree = _compact_top_level_tree(section_lines)
            if compact_tree:
                lines.append(compact_tree)
        elif current_heading:
            lines.append(f"## {current_heading.title()}")
            lines.extend(ln.rstrip() for ln in section_lines if ln.strip())
        else:
            for ln in section_lines:
                stripped = ln.strip()
                if not stripped or stripped.startswith("# "):
                    continue
                if stripped.lower().startswith(_ANALYSIS_SKIP_META_PREFIXES):
                    continue
                lines.append(stripped)

    for raw in overview.splitlines():
        stripped = raw.strip()
        if stripped.startswith("## "):
            _flush()
            current_heading = stripped[3:].strip().lower()
            section_lines = []
            continue
        section_lines.append(raw)
    _flush()
    return "\n".join(lines).strip()


def _has_meaningful_markdown(text: str, empty_headings: frozenset[str]) -> bool:
    """Return True if markdown has at least one non-empty line besides default headings."""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip().lower()
            if title in empty_headings:
                continue
        return True
    return False


def _merge_rules_markdown(internal_rules: str, repo_rules: str) -> str:
    """Merge internal Brain Rules.md and repo .gladron_brain/Rules.md without duplicates.

    Prioritizes repo ``.gladron_brain/Rules.md`` updates while preserving unique rules
    from internal Brain storage.
    """
    empty_titles = frozenset({"rules", "active rules"})
    has_repo = _has_meaningful_markdown(repo_rules, empty_titles)
    has_internal = _has_meaningful_markdown(internal_rules, empty_titles)
    if has_repo and not has_internal:
        return repo_rules.strip()
    if has_internal and not has_repo:
        return internal_rules.strip()
    if not has_repo and not has_internal:
        return ""

    merged: list[str] = []
    seen_lines: set[str] = set()
    for source in (repo_rules, internal_rules):
        for raw in source.splitlines():
            stripped = raw.strip()
            if not stripped:
                if merged and merged[-1] != "":
                    merged.append("")
                continue
            key = " ".join(stripped.split())
            if stripped.startswith("#") and stripped.lstrip("#").strip().lower() in empty_titles:
                if "# Rules" in seen_lines:
                    continue
                seen_lines.add("# Rules")
                merged.append(stripped)
                continue
            if key in seen_lines:
                continue
            seen_lines.add(key)
            merged.append(raw.rstrip())
    return "\n".join(merged).strip()


def _format_codemap_state(state: CodeMapState | None) -> str:
    """Format the latest CodeMapState row into a concise single-line markdown status block."""
    if state is None:
        return ""
    parts = [
        f"provider: {state.provider}",
        f"status: {state.status.lower()}",
        f"commit: {state.commit_sha[:12]}",
    ]
    stats = state.stats_json
    if isinstance(stats, dict):
        nodes = stats.get("node_count") or stats.get("nodes")
        edges = stats.get("edge_count") or stats.get("edges")
        if isinstance(nodes, int):
            parts.append(f"nodes: {nodes}")
        if isinstance(edges, int):
            parts.append(f"edges: {edges}")
    return f"- {' | '.join(parts)}"


def _strip_markdown_section(markdown: str, heading: str) -> str:
    """Remove a level-2 markdown section matching ``heading`` (case-insensitive)."""
    target = heading.strip().lower()
    kept: list[str] = []
    skipping = False
    for raw in markdown.splitlines():
        stripped = raw.strip()
        if stripped.startswith("## "):
            skipping = stripped[3:].strip().lower() == target
            if skipping:
                continue
        elif stripped.startswith("# "):
            skipping = False
        if not skipping:
            kept.append(raw)
    return "\n".join(kept).strip()


def _build_context(
    repo_path: Path,
    brain: BrainStore,
    *,
    mode: Literal["agent", "ask"] = "agent",
    live_codemap_summary: str | None = None,
    global_rules_path: Path | None = None,
) -> str:
    """Compose a token-optimized context (<= 3,500 tokens) with map summary, rules & conventions."""
    sections: list[str] = [_mode_preamble(repo_path, mode)]
    try:
        internal_rules = brain.read_text("Rules.md")
    except GladronError:
        internal_rules = ""
    repo_rules = _read_optional_text(repo_path / ANALYSIS_DIR / "Rules.md")
    project_rules = _merge_rules_markdown(internal_rules, repo_rules)
    global_rules = read_rules_file(global_rules_path)
    merged_rules = merge_global_and_project_rules(global_rules, project_rules)
    compact_rules = _compact_rules(merged_rules, repo_path) if merged_rules else ""
    if compact_rules:
        sections.append("## Active rules\n" + _cap_tokens(compact_rules, CONTEXT_SOURCE_TOKEN_CAP))

    analysis = _read_optional_text(repo_path / ANALYSIS_DIR / ANALYSIS_REL)

    repo_conventions = _read_optional_text(repo_path / ANALYSIS_DIR / "CONVENTIONS.md")
    if _has_meaningful_markdown(repo_conventions, frozenset({"conventions"})):
        conventions = repo_conventions.strip()
    else:
        try:
            internal_conventions = brain.read_text("CONVENTIONS.md")
        except GladronError:
            internal_conventions = ""
        conventions = (
            internal_conventions.strip()
            if _has_meaningful_markdown(internal_conventions, frozenset({"conventions"}))
            else ""
        )
    if conventions:
        unique_conventions = _filter_redundant_conventions(
            conventions,
            analysis=analysis,
            rules=compact_rules,
        )
        if unique_conventions:
            sections.append(
                "## Project conventions\n"
                + _cap_tokens(unique_conventions, CONTEXT_CONVENTIONS_TOKEN_CAP)
            )

    live_map_parts: list[str] = []
    if live_codemap_summary and live_codemap_summary.strip():
        live_map_parts.append(live_codemap_summary.strip())
    graph_report = _read_optional_text(repo_path / GRAPH_REPORT_REL[0] / GRAPH_REPORT_REL[1])
    if graph_report.strip():
        live_map_parts.append(graph_report.strip())
    has_live_map = bool(live_map_parts)
    if has_live_map:
        sections.append(
            "## Live code map\n" + _cap_tokens("\n\n".join(live_map_parts), CONTEXT_MAP_TOKEN_CAP)
        )

    if analysis.strip():
        analysis_for_context = (
            _strip_markdown_section(analysis, "code map") if has_live_map else analysis
        )
        map_headings = (
            frozenset({"entry points", "key architectural modules", "test frameworks"})
            if has_live_map
            else frozenset({"entry points", "key architectural modules", "code map", "test frameworks"})
        )
        map_text, overview_text = _split_analysis_sections(
            analysis_for_context,
            map_headings,
        )
        compact_map = _compact_map_sections(map_text) if map_text else ""
        if compact_map:
            sections.append(
                "## Key files & symbol map\n" + _cap_tokens(compact_map, CONTEXT_MAP_TOKEN_CAP)
            )
        compact_overview = _compact_analysis_overview(overview_text) if overview_text else ""
        if compact_overview:
            sections.append(
                "## Project analysis\n" + _cap_tokens(compact_overview, CONTEXT_SOURCE_TOKEN_CAP)
            )
    return _cap_tokens("\n\n".join(sections), CONTEXT_TOKEN_CAP)


def _auto_title(content: str) -> str:
    lines = content.splitlines()
    first_line = lines[0] if lines else content
    cleaned = " ".join(first_line.split())
    return cleaned[:TITLE_MAX_CHARS] or DEFAULT_CHAT_TITLE


def _compact_older_history_message(content: str) -> str:
    """Compact an older conversation turn with zero-token observation masking."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""

    compacted = mask_turn_observations(normalized)

    cleaned_lines: list[str] = []
    blank_run = 0
    for raw_line in compacted.splitlines():
        stripped = raw_line.rstrip()
        if not stripped:
            blank_run += 1
            if blank_run <= 1:
                cleaned_lines.append("")
            continue
        blank_run = 0
        if len(stripped) > _LONG_LINE_CHARS:
            cleaned_lines.append(stripped[:_LONG_LINE_CHARS].rstrip() + " [...]")
        else:
            cleaned_lines.append(stripped)

    result = "\n".join(cleaned_lines).strip()
    if estimate_tokens(result) <= OLDER_TURN_TOKEN_CAP:
        return result
    max_chars = max(0, OLDER_TURN_TOKEN_CAP * 4 - len(_OLDER_TURN_COMPACT_MARKER))
    return result[:max_chars].rstrip() + _OLDER_TURN_COMPACT_MARKER


def _history_messages(
    session: Session,
    chat_id: str,
    *,
    token_cap: int = HISTORY_TOKEN_CAP,
    verbatim_turns: int = HISTORY_VERBATIM_TURNS,
) -> list[tuple[str, str]]:
    """Return newest turns (oldest first): last N turns verbatim, older turns compacted."""
    rows = session.scalars(
        select(ChatMessage)
        .where(
            ChatMessage.session_id == chat_id,
            ChatMessage.role.in_(("user", "assistant")),
        )
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(MAX_HISTORY_ROWS)
    ).all()

    selected: list[tuple[str, str]] = []
    total = 0
    for idx, row in enumerate(rows):
        text = row.content if idx < verbatim_turns else _compact_older_history_message(row.content)
        cost = estimate_tokens(text)
        if selected and total + cost > token_cap:
            break
        selected.append((row.role, text))
        total += cost
    return list(reversed(selected))


_HISTORICAL_FILE_REF_RE: Final[re.Pattern[str]] = re.compile(
    r"`([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})`"
)


def _compact_historical_user_turn(content: str, max_chars: int = 800) -> str:
    """Deterministically compact oversized prior user prompts for cache-stable Zone B history."""
    clean = content.strip()
    if len(clean) <= max_chars:
        return clean
    refs = list(dict.fromkeys(_HISTORICAL_FILE_REF_RE.findall(clean)))[:6]
    suffix = " [earlier prompt compacted]"
    if refs:
        suffix = f" [files: {', '.join(refs)}]{suffix}"
    budget = max(120, max_chars - len(suffix) - 3)
    collapsed = " ".join(clean.split())
    prefix = collapsed[:budget].rstrip()
    if " " in prefix and len(prefix) > 40:
        prefix = prefix.rsplit(" ", 1)[0].rstrip(" ,;:-")
    result = f"{prefix}...{suffix}"
    return result[:max_chars]


def _prior_history_turns(
    session: Session,
    chat_id: str,
    *,
    exclude_message_id: str,
) -> list[HistoryTurn]:
    """Load prior user/assistant turns in chronological order (oldest first) for Zone B."""
    rows = session.scalars(
        select(ChatMessage)
        .where(
            ChatMessage.session_id == chat_id,
            ChatMessage.role.in_(("user", "assistant")),
            ChatMessage.id != exclude_message_id,
        )
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(MAX_HISTORY_ROWS)
    ).all()
    turns: list[HistoryTurn] = []
    for row in reversed(list(rows)):
        if row.role == "user":
            turn_role: Literal["user", "assistant"] = "user"
        elif row.role == "assistant":
            turn_role = "assistant"
        else:
            continue
        if row.content and row.content.strip():
            turn_content = (
                _compact_historical_user_turn(row.content)
                if turn_role == "user"
                else row.content
            )
            turns.append(HistoryTurn(role=turn_role, content=turn_content, message_id=row.id))
    return turns


def build_chats_router(
    *,
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    router: ChatCompleter,
    brain_for: Callable[[str], BrainStore],
    flight_recorder: FlightRecorder | None = None,
    task_loop: AutonomousTaskLoop | None = None,
    event_log: EventLog | None = None,
    global_rules_path: Path | None = None,
    quota_status_fn: Callable[[], tuple[float | None, float | None]] | None = None,
    hooks: HookEngine | None = None,
) -> APIRouter:
    """Build the authenticated project chat router."""
    brain_factory = brain_for
    register_active_task_counter("chats", active_chat_job_count)

    api_router = APIRouter(
        prefix="/api/projects/{pid}/chats",
        tags=["chats"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    def _require_project(session: Session, pid: str) -> models_core.Project:
        project = session.get(models_core.Project, pid)
        if project is None:
            raise NotFoundError(f"project '{pid}' not found")
        return project

    def _require_chat(session: Session, pid: str, chat_id: str) -> ChatSession:
        chat = session.get(ChatSession, chat_id)
        if chat is None or chat.project_id != pid:
            raise NotFoundError(f"chat '{chat_id}' not found in project '{pid}'")
        return chat

    def _ensure_first_chat(session: Session, project: models_core.Project) -> ChatSession:
        existing = session.scalars(
            select(ChatSession)
            .where(ChatSession.project_id == project.id)
            .order_by(ChatSession.created_at.asc(), ChatSession.id.asc())
            .limit(1)
        ).first()
        if existing is not None:
            return existing
        chat = ChatSession(project_id=project.id, title=FIRST_CHAT_TITLE)
        session.add(chat)
        session.flush()
        return chat

    def _list_chats(session: Session, project: models_core.Project) -> list[ChatSession]:
        return list(
            session.scalars(
                select(ChatSession)
                .where(ChatSession.project_id == project.id)
                .order_by(ChatSession.created_at.asc(), ChatSession.id.asc())
            ).all()
        )

    @api_router.get("", response_model=list[ChatSummary])
    def list_chats(pid: str) -> list[ChatSummary]:
        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            _ensure_first_chat(session, project)
            return [
                _chat_summary(
                    chat,
                    active_job=has_active_chat_job(pid, chat.id),
                    active_job_started_at=active_chat_started_at(pid, chat.id),
                )
                for chat in _list_chats(session, project)
            ]

    @api_router.post("/{chat_id}/cancel")
    def cancel_chat(pid: str, chat_id: str) -> dict[str, int]:
        with session_scope(session_factory) as session:
            _require_project(session, pid)
            _require_chat(session, pid, chat_id)
        cancelled = cancel_chat_jobs(pid, chat_id)
        return {"cancelled": cancelled}

    @api_router.post("", response_model=ChatSummary)
    def create_chat(pid: str, body: CreateChatRequest | None = None) -> ChatSummary:
        resolved_body = body if body is not None else CreateChatRequest()
        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            chat = ChatSession(
                project_id=project.id,
                title=resolved_body.title or DEFAULT_CHAT_TITLE,
            )
            session.add(chat)
            session.flush()
            return _chat_summary(chat)

    @api_router.patch("/{chat_id}", response_model=ChatSummary)
    def rename_chat(pid: str, chat_id: str, body: RenameChatRequest) -> ChatSummary:
        with session_scope(session_factory) as session:
            _require_project(session, pid)
            chat = _require_chat(session, pid, chat_id)
            chat.title = body.title
            session.flush()
            return _chat_summary(chat)

    @api_router.delete("/{chat_id}", response_model=DeleteChatResponse)
    def delete_chat(pid: str, chat_id: str) -> DeleteChatResponse:
        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            chat = _require_chat(session, pid, chat_id)
            session.delete(chat)
            session.flush()
            if not _list_chats(session, project):
                session.add(ChatSession(project_id=project.id, title=FIRST_CHAT_TITLE))
                session.flush()
        _delete_chat_cache_state(brain_factory(pid), chat_id)
        return DeleteChatResponse(deleted=True)

    @api_router.get("/{chat_id}/messages", response_model=list[MessageView])
    def list_messages(
        pid: str,
        chat_id: str,
        before: str | None = Query(default=None),
        limit: int = Query(default=DEFAULT_PAGE_LIMIT),
    ) -> list[MessageView]:
        clamped = min(max(limit, 1), MAX_PAGE_LIMIT)
        with session_scope(session_factory) as session:
            _require_project(session, pid)
            _require_chat(session, pid, chat_id)

            statement = select(ChatMessage).where(ChatMessage.session_id == chat_id)
            if before is not None:
                cursor = session.get(ChatMessage, before)
                if cursor is None or cursor.session_id != chat_id:
                    raise NotFoundError(f"message '{before}' not found in chat '{chat_id}'")
                statement = statement.where(
                    or_(
                        ChatMessage.created_at < cursor.created_at,
                        and_(
                            ChatMessage.created_at == cursor.created_at,
                            ChatMessage.id < cursor.id,
                        ),
                    )
                )
            rows = session.scalars(
                statement.order_by(
                    ChatMessage.created_at.desc(), ChatMessage.id.desc()
                ).limit(clamped)
            ).all()
            cache_state = _load_chat_cache_state(brain_factory(pid), chat_id)
            return [
                _message_view(row, cache_metrics=cache_state.message_cache.get(row.id))
                for row in reversed(list(rows))
            ]

    @api_router.post("/{chat_id}/messages", response_model=ChatExchangeResponse)
    async def post_message(
        pid: str,
        chat_id: str,
        body: PostMessageRequest,
    ) -> ChatExchangeResponse:
        content = body.content
        if not content.strip():
            raise ValidationFailure("message content must not be blank")

        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            chat = _require_chat(session, pid, chat_id)

            prior_user_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(ChatMessage)
                    .where(
                        ChatMessage.session_id == chat_id,
                        ChatMessage.role == "user",
                    )
                )
                or 0
            )

            user_message = ChatMessage(
                session_id=chat_id,
                project_id=pid,
                role="user",
                content=content,
            )
            session.add(user_message)

            if prior_user_count == 0 and chat.title in (DEFAULT_CHAT_TITLE, FIRST_CHAT_TITLE):
                chat.title = _auto_title(content)

            session.flush()
            prior_turns = _prior_history_turns(
                session,
                chat_id,
                exclude_message_id=user_message.id,
            )
            user_view = _message_view(user_message)
            repo_path = Path(project.target_repo_path)
            project_settings: dict[str, object] = (
                dict(project.settings_json) if isinstance(project.settings_json, dict) else {}
            )
            latest_map = session.scalars(
                select(CodeMapState)
                .where(CodeMapState.project_id == pid)
                .order_by(CodeMapState.built_at.desc(), CodeMapState.id.desc())
                .limit(1)
            ).first()
            live_codemap_summary = _format_codemap_state(latest_map)

        brain = brain_factory(pid)
        context = await asyncio.to_thread(
            _build_context,
            repo_path,
            brain,
            mode=body.mode,
            live_codemap_summary=live_codemap_summary,
            global_rules_path=global_rules_path,
        )
        # V3.22: CacheLint Zone A + live correction capture + incremental PassageRetriever + confirmed lessons
        zone_a_lint = lint_zone_a_prefix(context)
        context = zone_a_lint.sanitized_text or context

        if hooks is not None:
            try:
                corr_outcome = await asyncio.to_thread(
                    hooks.on_user_correction,
                    pid,
                    content,
                    origin=USER_ORIGIN,
                    source_event=f"chat:{chat_id}:{user_message.id}",
                )
                if corr_outcome.hit is not None:
                    try:
                        corr_lstore = LessonStore(brain.root, repo_path)
                        await asyncio.to_thread(
                            corr_lstore.stage_candidate,
                            slug=f"corr-{corr_outcome.hit.kind.value}-{sha256_hex(corr_outcome.hit.statement)[:8]}",
                            text=corr_outcome.hit.statement,
                            session_id=f"chat-{chat_id}",
                        )
                    except (SecretInLessonError, Exception) as cls_exc:
                        logger.debug("Correction lesson staging skipped: %s", cls_exc)
            except Exception as corr_exc:
                logger.debug("User correction capture skipped: %s", corr_exc)

        tail_content = content
        brain_context_parts: list[str] = []
        injected_items: list[tuple[str, str, str]] = []
        brain_profile = await asyncio.to_thread(load_brain_profile, brain)
        if brain_profile.profile != "manual" and brain_profile.passage_budget_tokens > 0:
            try:
                roots = [brain.root]
                repo_brain_dir = repo_path / ANALYSIS_DIR
                if repo_brain_dir.is_dir() and repo_brain_dir.resolve() != brain.root.resolve():
                    roots.append(repo_brain_dir)
                retriever = PassageRetriever(brain.root / PASSAGE_INDEX_DB, roots)
                await asyncio.to_thread(retriever.ensure_fresh_index)
                p_res = await asyncio.to_thread(
                    retriever.retrieve,
                    content,
                    max_passages=brain_profile.max_passages,
                    token_budget=brain_profile.passage_budget_tokens,
                    auto_reindex_stale=True,
                    strip_fillers=True,
                    share="balanced",
                )
                if p_res.passages:
                    passage_block = "\n\n".join(
                        f"[{p.source_path} § {p.heading}]\n{p.text}" for p in p_res.passages
                    )
                    if p_res.unmatched_terms:
                        passage_block += (
                            f"\n\n[Unmatched query terms: {', '.join(p_res.unmatched_terms[:8])}]"
                        )
                    brain_context_parts.append(f"### Relevant Brain Passages\n{passage_block}")
                    injected_items.extend(
                        (hit.source_path, hit.heading, hit.text) for hit in p_res.passages
                    )
            except Exception as pr_exc:
                logger.debug("PassageRetriever skipped for chat context: %s", pr_exc)

            try:
                lstore = LessonStore(brain.root, repo_path)
                injectable_lessons = await asyncio.to_thread(lstore.get_injectable_lessons)
                if injectable_lessons:
                    lesson_lines: list[str] = []
                    used_ltok = 0
                    for les in injectable_lessons[:6]:
                        line = f"- [{les.slug}] {les.text}"
                        cost = estimate_tokens(line)
                        if lesson_lines and used_ltok + cost > 300:
                            break
                        lesson_lines.append(line)
                        used_ltok += cost
                        injected_items.append((les.id, les.slug, les.text))
                    if lesson_lines:
                        brain_context_parts.append(
                            "### Confirmed Brain Lessons\n" + "\n".join(lesson_lines)
                        )
                for item_id, label, _body in injected_items:
                    await asyncio.to_thread(lstore.record_usage, item_id, "injected", detail=label)
            except Exception as ls_exc:
                logger.debug("LessonStore context/usage skipped: %s", ls_exc)

        brain_context_block = "\n\n".join(brain_context_parts).strip()
        if brain_context_block:
            tail_content = f"{brain_context_block}\n\n{content}"

        chat_cache_state = await asyncio.to_thread(_load_chat_cache_state, brain, chat_id)
        prior_compaction = CompactionState(
            compacted_up_to_message_id=chat_cache_state.compacted_up_to_message_id,
            compacted_summary=chat_cache_state.compacted_summary,
        )
        stable_prompt, next_compaction = compile_cache_stable_prompt(
            zone_a_system=context,
            history=prior_turns,
            current_tail=LLMMessage(role="user", content=tail_content),
            policy=DEFAULT_CHAT_COMPACTION_POLICY,
            prior_state=prior_compaction,
            strict_zone_a=False,
        )
        if stable_prompt.compaction_performed:
            chat_cache_state = chat_cache_state.model_copy(
                update={
                    "compacted_up_to_message_id": next_compaction.compacted_up_to_message_id,
                    "compacted_summary": next_compaction.compacted_summary,
                }
            )
            await asyncio.to_thread(_save_chat_cache_state, brain, chat_id, chat_cache_state)

        llm_messages = stable_prompt.to_messages()

        exec_mode: Literal["plan", "accept-edits"] = (
            "accept-edits" if body.mode == "agent" else "plan"
        )
        req_timeout_s = DEFAULT_AGY_AGENT_TIMEOUT_S if body.mode == "agent" else 600.0

        async def _emit_task_stage(ev: TaskStageEvent) -> None:
            if event_log is None:
                return
            try:
                with session_scope(session_factory) as session:
                    rec = event_log.append(
                        session,
                        project_id=pid,
                        type="chat_task_stage",
                        payload={
                            "chat_id": chat_id,
                            "stage": ev.stage,
                            "attempt": ev.attempt,
                            "max_attempts": ev.max_attempts,
                            "message": ev.message,
                            "detail": dict(ev.detail),
                        },
                    )
                event_log.publish(rec)
            except Exception as exc:
                logger.debug("Ignoring chat_task_stage emit error: %s", exc)

        def _build_quota_snapshot() -> dict[str, object] | None:
            if quota_status_fn is None:
                return None
            try:
                q5, q7 = quota_status_fn()
            except Exception:
                return {"status": "unknown"}
            windows: dict[str, dict[str, object]] = {}
            exhausted = False
            any_pos = False
            if isinstance(q5, (int, float)):
                windows["5h"] = {"used_pct": float(q5)}
                if float(q5) >= 100.0:
                    exhausted = True
                if float(q5) > 0.0:
                    any_pos = True
            if isinstance(q7, (int, float)):
                windows["7d"] = {"used_pct": float(q7)}
                if float(q7) >= 100.0:
                    exhausted = True
                if float(q7) > 0.0:
                    any_pos = True
            if exhausted:
                return {"status": "exhausted", "windows": windows}
            if not any_pos:
                return {"status": "unknown", "windows": windows}
            return {"status": "ok", "windows": windows}

        ask_route = (
            Route(provider=body.ask_model.provider, model=body.ask_model.model)
            if body.mode == "ask" and body.ask_model is not None
            else None
        )

        async def _execute_chat_turn() -> ChatExchangeResponse:
            scope_token = set_cli_execution_scope(pid, chat_id)
            verification_summary: TaskVerificationSummary | None = None
            loop_compaction_performed = stable_prompt.compaction_performed
            loop_zone_a_sha = stable_prompt.zone_a_sha256
            try:
                quota_snapshot = _build_quota_snapshot()
                # Fail-Closed Zero-Token Pre-Flight Gate for BOTH agent and ask modes!
                preflight = await asyncio.to_thread(
                    run_preflight_check,
                    repo_root=repo_path,
                    project_id=pid,
                    project_settings=project_settings,
                    brain=brain,
                    global_rules_path=global_rules_path,
                    router=router,
                    configured_provider=ask_route.provider if ask_route else None,
                    configured_model=ask_route.model if ask_route else None,
                    require_repo_writable=(body.mode == "agent"),
                    quota_status=quota_snapshot,
                    session_factory=session_factory,
                    task_loop=task_loop if body.mode == "agent" else None,
                )
                if not preflight.ok:
                    raise PreflightBlockedError(preflight)

                if body.mode == "agent" and task_loop is not None:
                    loop_res = await task_loop.execute(
                        project_id=pid,
                        repo_root=repo_path,
                        user_prompt=content,
                        history=prior_turns,
                        compaction_state=prior_compaction,
                        compaction_policy=DEFAULT_CHAT_COMPACTION_POLICY,
                        on_stage=_emit_task_stage,
                        chat_id=chat_id,
                        quota_status=quota_snapshot,
                        brain_context_block=brain_context_block,
                    )
                    verification_summary = TaskVerificationSummary(
                        status=loop_res.status,
                        attempts=loop_res.attempts,
                        max_attempts=loop_res.max_attempts,
                        files_changed=loop_res.files_changed,
                        unified_diff=loop_res.unified_diff,
                        gate_results=loop_res.gate_results,
                        worker_tool=loop_res.worker_tool,
                        model_tier=loop_res.model_tier,
                        active_tier=loop_res.active_tier,
                        tiers_used=list(loop_res.tiers_used),
                        runner_kind=loop_res.runner_kind,
                        gear_used=loop_res.gear_used,
                        tier0_autofix_saves=loop_res.tier0_autofix_saves,
                        need_context_count=loop_res.need_context_count,
                        diff_coverage_pct=loop_res.diff_coverage_pct,
                        estimated_cost_usd=loop_res.estimated_cost_usd,
                        prompt_tokens_estimated=loop_res.prompt_tokens_estimated,
                        raw_log_tokens=loop_res.raw_log_tokens,
                        sliced_log_tokens=loop_res.sliced_log_tokens,
                        brain_updated=loop_res.brain_updated,
                        halt_reason=loop_res.halt_reason,
                        retry_ticket=loop_res.retry_ticket,
                    )
                    loop_compaction_performed = loop_res.compaction_performed
                    loop_zone_a_sha = loop_res.zone_a_sha256 or loop_zone_a_sha
                    if loop_res.compaction_performed:
                        updated_comp = chat_cache_state.model_copy(
                            update={
                                "compacted_up_to_message_id": (
                                    loop_res.next_compaction_state.compacted_up_to_message_id
                                ),
                                "compacted_summary": loop_res.next_compaction_state.compacted_summary,
                            }
                        )
                        await asyncio.to_thread(_save_chat_cache_state, brain, chat_id, updated_comp)

                    from app.llm.types import Usage

                    reply_text = loop_res.assistant_summary.strip()
                    if loop_res.halt_reason:
                        reply_text = (
                            f"{reply_text}\n\n---\n**Verification Halted (`{loop_res.status}`)**: "
                            f"{loop_res.halt_reason}"
                        ).strip()
                    response = CompletionResponse(
                        text=reply_text or f"Task finished ({loop_res.status}).",
                        usage=Usage(
                            tokens_in=loop_res.total_tokens_in,
                            tokens_out=loop_res.total_tokens_out,
                            tokens_cache_read=loop_res.total_tokens_cache_read,
                            tokens_cache_write=loop_res.total_tokens_cache_write,
                        ),
                        model=loop_res.worker_model,
                        provider=loop_res.provider,
                        finish_reason=loop_res.status,
                        used_fallback=loop_res.used_fallback,
                        cache_savings_usd=loop_res.cache_savings_usd,
                    )
                else:
                    response = await router.complete(
                        pid,
                        "chat",
                        llm_messages,
                        max_tokens=4000,
                        timeout_s=req_timeout_s,
                        cwd=repo_path,
                        execution_mode=exec_mode,
                        **({"route_override": ask_route} if ask_route is not None else {}),
                    )
            except (GladronError, asyncio.CancelledError) as exc:
                if (
                    not isinstance(exc, (asyncio.CancelledError, TaskCancelledError))
                    and exc.code != "TASK_CANCELLED"
                    and isinstance(flight_recorder, FlightRecorder)
                ):
                    flight_recorder.record_error_event(
                        source="cli",
                        level="ERROR",
                        category="chat.execution",
                        component="chats_router",
                        message=exc.message or type(exc).__name__,
                        error_code=exc.code or type(exc).__name__,
                        detail={"project_id": pid, "chat_id": chat_id, "mode": body.mode},
                    )
                return _store_system_reply(
                    pid,
                    chat_id,
                    user_view,
                    _format_halted_system_message(exc),
                )
            except Exception as exc:
                logger.exception(
                    "Unexpected chat execution error for project=%s chat=%s: %s",
                    pid,
                    chat_id,
                    type(exc).__name__,
                )
                if isinstance(flight_recorder, FlightRecorder):
                    flight_recorder.record_error_event(
                        source="backend",
                        level="CRITICAL",
                        category="chat.execution",
                        component="chats_router",
                        message=f"Unexpected chat failure ({type(exc).__name__})",
                        error_code="INTERNAL_ERROR",
                        detail={"project_id": pid, "chat_id": chat_id, "mode": body.mode},
                    )
                return _store_system_reply(
                    pid,
                    chat_id,
                    user_view,
                    _format_halted_system_message(exc),
                )
            finally:
                reset_cli_execution_scope(scope_token)

            q5h: float | None = None
            q7d: float | None = None
            if quota_status_fn is not None:
                try:
                    q5h, q7d = quota_status_fn()
                except Exception as q_exc:
                    logger.debug("Quota telemetry unavailable for chat footer: %s", q_exc)

            prov_clean = (response.provider or "").strip()
            default_runner = (
                "CLI"
                if (
                    not prov_clean
                    or prov_clean in ("antigravity_cli", "antigravity")
                    or prov_clean.endswith("_cli")
                )
                else "Direct API"
            )
            eff_active_tier = (
                verification_summary.active_tier
                if verification_summary is not None
                else ("tier4_fast" if body.mode == "ask" else "tier2_coder")
            )
            eff_tiers_used = (
                list(verification_summary.tiers_used)
                if verification_summary is not None and verification_summary.tiers_used
                else [eff_active_tier]
            )
            eff_runner_kind = (
                verification_summary.runner_kind
                if verification_summary is not None
                else default_runner
            )

            msg_metrics = _MessageCacheMetrics(
                tokens_cache_read=response.usage.tokens_cache_read,
                tokens_cache_write=response.usage.tokens_cache_write,
                cache_hit_ratio=response.usage.cache_hit_ratio,
                cache_savings_usd=response.cache_savings_usd,
                active_tier=eff_active_tier,
                tiers_used=eff_tiers_used,
                runner_kind=eff_runner_kind,
                quota_5h_used_pct=q5h,
                quota_7d_used_pct=q7d,
            )

            with session_scope(session_factory) as session:
                chat = _require_chat(session, pid, chat_id)
                assistant = ChatMessage(
                    session_id=chat_id,
                    project_id=pid,
                    role="assistant",
                    content=response.text,
                    provider=response.provider,
                    model=response.model,
                    used_fallback=response.used_fallback,
                    tokens_in=response.usage.tokens_in,
                    tokens_out=response.usage.tokens_out,
                )
                session.add(assistant)
                chat.provider = response.provider
                chat.model = response.model
                session.flush()
                assistant_id = assistant.id
                assistant_view = _message_view(assistant, cache_metrics=msg_metrics)

            updated_msg_cache = dict(chat_cache_state.message_cache)
            updated_msg_cache[assistant_id] = msg_metrics
            updated_state = chat_cache_state.model_copy(
                update={
                    "session_tokens_in": chat_cache_state.session_tokens_in + response.usage.tokens_in,
                    "session_tokens_cache_read": (
                        chat_cache_state.session_tokens_cache_read + response.usage.tokens_cache_read
                    ),
                    "session_tokens_cache_write": (
                        chat_cache_state.session_tokens_cache_write + response.usage.tokens_cache_write
                    ),
                    "session_cache_savings_usd": round(
                        chat_cache_state.session_cache_savings_usd + response.cache_savings_usd,
                        10,
                    ),
                    "message_cache": updated_msg_cache,
                }
            )
            await asyncio.to_thread(_save_chat_cache_state, brain, chat_id, updated_state)

            # V3.22: Post-reply citation tracking + ask-mode auto-checkpoint
            if injected_items and response.text.strip():
                try:
                    cite_store = LessonStore(brain.root, repo_path)
                    await asyncio.to_thread(
                        cite_store.record_cited_passages, response.text, injected_items
                    )
                except Exception as cite_exc:
                    logger.debug("Post-reply citation tracking skipped: %s", cite_exc)
            if (
                body.mode == "ask"
                and brain_profile.auto_checkpoint
                and not is_ack_message(content)
                and response.text.strip()
            ):
                try:
                    q_short = " ".join(content.splitlines()[0].split())[:100]
                    await asyncio.to_thread(
                        run_session_checkpoint,
                        brain=brain,
                        session_id=f"chat-{chat_id}",
                        summary=f"Q&A: {q_short}",
                        owner="chat",
                    )
                except Exception as chk_exc:
                    logger.debug("Ask-mode session checkpoint skipped: %s", chk_exc)

            return ChatExchangeResponse(
                user_message=user_view,
                assistant_message=assistant_view,
                tokens_cache_read=msg_metrics.tokens_cache_read,
                tokens_cache_write=msg_metrics.tokens_cache_write,
                cache_hit_ratio=msg_metrics.cache_hit_ratio,
                cache_savings_usd=msg_metrics.cache_savings_usd,
                session_tokens_cache_read=updated_state.session_tokens_cache_read,
                session_tokens_cache_write=updated_state.session_tokens_cache_write,
                session_cache_hit_ratio=updated_state.session_cache_hit_ratio,
                session_cache_savings_usd=updated_state.session_cache_savings_usd,
                compaction_performed=loop_compaction_performed,
                zone_a_sha256=loop_zone_a_sha,
                verification=verification_summary,
            )

        task = asyncio.create_task(_execute_chat_turn())
        _register_chat_job(pid, chat_id, task)
        task.add_done_callback(lambda completed: _unregister_chat_job(pid, chat_id, completed))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            raise

    @api_router.post("/{chat_id}/retry-approval", response_model=ChatExchangeResponse)
    async def retry_approval(
        pid: str,
        chat_id: str,
        body: RetryApprovalRequest,
    ) -> ChatExchangeResponse:
        with session_scope(session_factory) as session:
            project = _require_project(session, pid)
            _require_chat(session, pid, chat_id)
            repo_path = Path(project.target_repo_path)
            project_settings: dict[str, object] = (
                dict(project.settings_json) if isinstance(project.settings_json, dict) else {}
            )
            prior_turns = _prior_history_turns(session, chat_id, exclude_message_id="")

        brain = brain_factory(pid)
        ticket = await asyncio.to_thread(load_retry_ticket, brain, body.ticket_id)
        if ticket is None or ticket.project_id != pid or (ticket.chat_id and ticket.chat_id != chat_id):
            raise NotFoundError(f"Retry ticket not found: {body.ticket_id}")
        if ticket.status != "pending":
            raise ValidationFailure(
                f"Retry ticket '{body.ticket_id}' is already resolved ({ticket.status})."
            )

        action_label = (
            "[Retry Approved — 1 attempt]"
            if body.decision == "retry"
            else "[Retry Aborted by User]"
        )
        if body.additional_guidance and body.additional_guidance.strip():
            action_label = f"{action_label} {body.additional_guidance.strip()}"

        with session_scope(session_factory) as session:
            _require_chat(session, pid, chat_id)
            user_message = ChatMessage(
                session_id=chat_id,
                project_id=pid,
                role="user",
                content=action_label,
            )
            session.add(user_message)
            session.flush()
            user_view = _message_view(user_message)

        if body.decision == "abort":
            aborted = ticket.model_copy(update={"status": "aborted"})
            await asyncio.to_thread(save_retry_ticket, brain, aborted)
            return _store_system_reply(
                pid,
                chat_id,
                user_view,
                "Execution aborted by user. No additional tokens spent.",
            )

        # decision == "retry": fail-closed pre-flight check BEFORE spending any tokens
        preflight = await asyncio.to_thread(
            run_preflight_check,
            repo_root=repo_path,
            project_id=pid,
            project_settings=project_settings,
            brain=brain,
            global_rules_path=global_rules_path,
            router=router,
            require_repo_writable=True,
            session_factory=session_factory,
            task_loop=task_loop,
        )
        if not preflight.ok:
            pf_exc = PreflightBlockedError(preflight)
            if isinstance(flight_recorder, FlightRecorder):
                flight_recorder.record_error_event(
                    source="backend",
                    level="ERROR",
                    category="chat.retry_approval",
                    component="chats_router",
                    message=pf_exc.message,
                    error_code=pf_exc.code,
                    detail=pf_exc.to_payload(),
                )
            return _store_system_reply(
                pid,
                chat_id,
                user_view,
                _format_halted_system_message(pf_exc),
            )

        if task_loop is None:
            raise ConfigError("AutonomousTaskLoop is not configured for retry execution")

        retried_ticket = ticket.model_copy(update={"status": "approved_retried"})
        await asyncio.to_thread(save_retry_ticket, brain, retried_ticket)

        chat_cache_state = await asyncio.to_thread(_load_chat_cache_state, brain, chat_id)
        prior_compaction = CompactionState(
            compacted_up_to_message_id=chat_cache_state.compacted_up_to_message_id,
            compacted_summary=chat_cache_state.compacted_summary,
        )

        async def _emit_retry_stage(ev: TaskStageEvent) -> None:
            if event_log is None:
                return
            try:
                with session_scope(session_factory) as session:
                    rec = event_log.append(
                        session,
                        project_id=pid,
                        type="chat_task_stage",
                        payload={
                            "chat_id": chat_id,
                            "stage": ev.stage,
                            "attempt": ev.attempt,
                            "max_attempts": ev.max_attempts,
                            "message": ev.message,
                            "detail": dict(ev.detail),
                        },
                    )
                event_log.publish(rec)
            except Exception as exc:
                logger.debug("Ignoring retry chat_task_stage emit error: %s", exc)

        scope_token = set_cli_execution_scope(pid, chat_id)
        try:
            loop_res = await task_loop.execute(
                project_id=pid,
                repo_root=repo_path,
                user_prompt=ticket.user_prompt,
                history=prior_turns,
                compaction_state=prior_compaction,
                compaction_policy=DEFAULT_CHAT_COMPACTION_POLICY,
                on_stage=_emit_retry_stage,
                chat_id=chat_id,
                require_retry_approval=True,
                allow_single_approved_retry=True,
                prior_error_context=ticket.error_output,
                additional_guidance=body.additional_guidance,
            )
        except (GladronError, asyncio.CancelledError) as exc:
            return _store_system_reply(
                pid,
                chat_id,
                user_view,
                _format_halted_system_message(exc),
            )
        finally:
            reset_cli_execution_scope(scope_token)

        verification_summary = TaskVerificationSummary(
            status=loop_res.status,
            attempts=loop_res.attempts,
            max_attempts=loop_res.max_attempts,
            files_changed=loop_res.files_changed,
            unified_diff=loop_res.unified_diff,
            gate_results=loop_res.gate_results,
            worker_tool=loop_res.worker_tool,
            model_tier=loop_res.model_tier,
            active_tier=loop_res.active_tier,
            tiers_used=list(loop_res.tiers_used),
            runner_kind=loop_res.runner_kind,
            gear_used=loop_res.gear_used,
            tier0_autofix_saves=loop_res.tier0_autofix_saves,
            need_context_count=loop_res.need_context_count,
            diff_coverage_pct=loop_res.diff_coverage_pct,
            estimated_cost_usd=loop_res.estimated_cost_usd,
            prompt_tokens_estimated=loop_res.prompt_tokens_estimated,
            raw_log_tokens=loop_res.raw_log_tokens,
            sliced_log_tokens=loop_res.sliced_log_tokens,
            brain_updated=loop_res.brain_updated,
            halt_reason=loop_res.halt_reason,
            retry_ticket=loop_res.retry_ticket,
        )
        reply_text = loop_res.assistant_summary.strip()
        if loop_res.halt_reason:
            reply_text = (
                f"{reply_text}\n\n---\n**Verification Halted (`{loop_res.status}`)**: "
                f"{loop_res.halt_reason}"
            ).strip()

        with session_scope(session_factory) as session:
            chat = _require_chat(session, pid, chat_id)
            assistant = ChatMessage(
                session_id=chat_id,
                project_id=pid,
                role="assistant",
                content=reply_text or f"Retry finished ({loop_res.status}).",
                provider=loop_res.provider,
                model=loop_res.worker_model,
                used_fallback=loop_res.used_fallback,
                tokens_in=loop_res.total_tokens_in,
                tokens_out=loop_res.total_tokens_out,
            )
            session.add(assistant)
            chat.provider = loop_res.provider
            chat.model = loop_res.worker_model
            session.flush()
            assistant_view = _message_view(assistant)

        return ChatExchangeResponse(
            user_message=user_view,
            assistant_message=assistant_view,
            tokens_cache_read=loop_res.total_tokens_cache_read,
            tokens_cache_write=loop_res.total_tokens_cache_write,
            cache_hit_ratio=loop_res.cache_hit_ratio,
            cache_savings_usd=loop_res.cache_savings_usd,
            compaction_performed=loop_res.compaction_performed,
            zone_a_sha256=loop_res.zone_a_sha256,
            verification=verification_summary,
        )

    def _store_system_reply(
        pid: str,
        chat_id: str,
        user_view: MessageView,
        instruction: str,
    ) -> ChatExchangeResponse:
        with session_scope(session_factory) as session:
            system_message = ChatMessage(
                session_id=chat_id,
                project_id=pid,
                role="system",
                content=instruction,
            )
            session.add(system_message)
            session.flush()
            return ChatExchangeResponse(
                user_message=user_view,
                assistant_message=None,
                system_message=_message_view(system_message),
            )

    return api_router
