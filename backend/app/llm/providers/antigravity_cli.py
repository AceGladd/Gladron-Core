"""Antigravity headless CLI LLM provider adapter (session quota, zero API key)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess  # nosec B404
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import ConfigDict

from app.core.errors import ExecError, GladronError
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, ExecResult, build_env, safe_run
from app.core.types import FrozenModel
from app.core.winapi import JobObject, is_windows
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    ModelInfo,
    ProviderClient,
    Usage,
    infer_model_family,
)

if TYPE_CHECKING:
    from app.workers.acp_adapter import AcpPermissionPolicy, AcpWorkerAdapter
    from app.workers.session_pool import WarmSessionPool
    from app.workers.stream_watchdog import WatchdogConfig

__all__ = [
    "DEFAULT_AGY_AGENT_TIMEOUT_S",
    "DEFAULT_AGY_HEALTH_TIMEOUT_S",
    "DEFAULT_AGY_MAX_BACKOFF_S",
    "DEFAULT_AGY_MAX_TRANSIENT_RETRIES",
    "DEFAULT_AGY_MODELS_TIMEOUT_S",
    "DEFAULT_AGY_RETRY_BASE_DELAY_S",
    "DEFAULT_AGY_TIMEOUT_S",
    "MAX_INLINE_PROMPT_CHARS",
    "AgyEffort",
    "AntigravityCliProvider",
    "QuotaSnapshot",
    "TaskCancelledError",
    "WorkerWriteDeniedError",
    "active_cli_process_count",
    "build_agy_command",
    "cancel_cli_processes",
    "get_cli_execution_scope",
    "infer_agy_model_metadata",
    "infer_model_family",
    "map_tier_to_effort",
    "parse_agy_models_output",
    "probe_agy_quota",
    "reset_cli_execution_scope",
    "resolve_agy_binary",
    "set_cli_execution_scope",
]

AgyEffort = Literal["low", "medium", "high", "xhigh", "max"]
_WRITE_ACTION_NAMES: Final[frozenset[str]] = frozenset(
    {
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "patch_file",
        "fs/write_text_file",
        "fs/edit_file",
        "delete_file",
    }
)
_QUOTA_STALE_MINUTES: Final[float] = 45.0
_HANDOFF_RESERVE_PCT: Final[float] = 5.0

DEFAULT_AGY_TIMEOUT_S: Final[float] = 120.0
DEFAULT_AGY_AGENT_TIMEOUT_S: Final[float] = 7200.0
DEFAULT_AGY_MODELS_TIMEOUT_S: Final[float] = 15.0
DEFAULT_AGY_HEALTH_TIMEOUT_S: Final[float] = 10.0
DEFAULT_AGY_MAX_TRANSIENT_RETRIES: Final[int] = 3
DEFAULT_AGY_RETRY_BASE_DELAY_S: Final[float] = 10.0
DEFAULT_AGY_MAX_BACKOFF_S: Final[float] = 150.0
DEFAULT_PROCESS_POLL_S: Final[float] = 0.1
DEFAULT_PROCESS_MAX_OUTPUT_BYTES: Final[int] = 1_000_000


class _DeniedActionEmptyResponseError(Exception):
    """Internal signal when headless agy auto-denied a tool and produced an empty response."""

    def __init__(self, denied_names: list[str]) -> None:
        self.denied_names = denied_names
        super().__init__(f"denied_actions={denied_names}")


_ASK_READONLY_GUARDRAIL: Final[str] = (
    "[READ-ONLY ASK MODE: Answer directly using only the provided context and read-only "
    "file/search tools. Do NOT run Bash/shell commands or modify any files.]\n\n"
)


class TaskCancelledError(GladronError):
    """Raised when an active CLI execution is cancelled by user pause/stop."""

    code = "TASK_CANCELLED"


class WorkerWriteDeniedError(GladronError):
    """Raised when headless agy returns exit 0 / SUCCESS but silently denied write actions."""

    code = "WORKER_WRITE_DENIED"

    def __init__(self, denied_actions: Sequence[Mapping[str, object]]) -> None:
        self.denied_actions = [dict(a) for a in denied_actions]
        names = [
            str(a.get("tool") or a.get("tool_name") or a.get("name") or "write")
            for a in self.denied_actions
        ]
        super().__init__(
            f"Antigravity CLI silently denied write action(s): {', '.join(names)}",
            details={"denied_actions": self.denied_actions},
        )


class QuotaSnapshot(FrozenModel):
    """Strict limit-style quota snapshot distinguishing ok, exhausted, and unknown."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok", "exhausted", "unknown"] = "unknown"
    stale: bool = False
    used_5h_pct: float | None = None
    used_7d_pct: float | None = None
    binding_window: Literal["5h", "7d", "none"] = "none"
    reset_in_minutes: float | None = None
    recommendation: str = ""
    handoff_reserve_warning: bool = False
    warning: str = ""


_MODEL_EFFORT_SUFFIXES: Final[tuple[tuple[str, AgyEffort], ...]] = (
    ("-xhigh", "xhigh"),
    ("-high", "high"),
    ("-medium", "medium"),
    ("-low", "low"),
    ("-max", "max"),
)


def _extract_model_effort_suffix(model: str | None) -> AgyEffort | None:
    """Return the effort tier already embedded in an `agy` model ID suffix, if any."""
    if not model:
        return None
    lower = model.strip().lower()
    for suffix, level in _MODEL_EFFORT_SUFFIXES:
        if lower.endswith(suffix):
            return level
    return None


def map_tier_to_effort(tier: str | None) -> AgyEffort:
    """Map Gladron 4-tier routing keys to verified `agy --effort` levels."""
    low = (tier or "").strip().lower()
    if low in ("tier1_architect", "architect", "xhigh"):
        return "high"
    if low in ("tier4_fast", "small_fast", "fast", "low"):
        return "low"
    if low in ("max",):
        return "max"
    return "medium"


def build_agy_command(
    *,
    binary: str,
    model: str | None,
    mode: Literal["plan", "accept-edits", "auto"] = "accept-edits",
    repo_root: Path | None = None,
    effort: AgyEffort | None = None,
    tier: str | None = None,
    output_format: Literal["stream-json", "json"] = "stream-json",
    settings_path: Path | None = None,
    timeout_s: float = DEFAULT_AGY_AGENT_TIMEOUT_S,
    conversation_id: str | None = None,
    json_schema_path: Path | None = None,
    unsafe_skip_permissions: bool = False,
    disable_slash_commands: bool = False,
    prompt_arg: str | None = None,
) -> list[str]:
    """Build a verified `agy.EXE 1.5.14+` command with mandatory `--add-dir` hook binding."""
    eff_mode = "accept-edits" if mode in ("accept-edits", "auto") else "plan"
    model_clean = model.strip() if model and model.strip() else ""
    embedded_effort = _extract_model_effort_suffix(model_clean)
    eff_level = effort if effort is not None else map_tier_to_effort(tier)

    argv: list[str] = [
        binary,
        "--output-format",
        output_format,
        "--mode",
        eff_mode,
    ]
    if embedded_effort is None:
        argv.extend(["--effort", eff_level])
    argv.extend(
        [
            "--print-timeout",
            f"{max(1, int(timeout_s))}s",
        ]
    )
    if disable_slash_commands and eff_mode == "plan":
        argv.append("--disable-slash-commands")
    if repo_root is not None:
        argv.extend(["--add-dir", str(repo_root)])
    if model_clean:
        argv.extend(["--model", model_clean])
    if settings_path is not None and eff_mode == "accept-edits":
        argv.extend(["--settings", str(settings_path)])
    if unsafe_skip_permissions and eff_mode == "accept-edits":
        argv.append("--dangerously-skip-permissions")
    if conversation_id and conversation_id.strip():
        argv.extend(["--conversation", conversation_id.strip()])
    if json_schema_path is not None:
        argv.extend(["--json-schema", str(json_schema_path)])
    if prompt_arg is not None:
        argv.extend(["-p", prompt_arg])
    return argv


def probe_agy_quota(
    snapshot: Mapping[str, object] | None = None,
    *,
    last_http_status: int | None = None,
    now: datetime | None = None,
) -> QuotaSnapshot:
    """Evaluate Antigravity quota with limit-style Unknown-Not-Empty strict honesty."""
    ref = now if now is not None else datetime.now(UTC)
    if snapshot is None:
        return QuotaSnapshot(
            status="unknown",
            stale=True,
            warning="Quota unreadable/stale — treated as UNKNOWN, not empty",
        )

    if bool(snapshot.get("error")) or bool(snapshot.get("stale")):
        return QuotaSnapshot(
            status="unknown",
            stale=True,
            warning="Quota unreadable/stale — treated as UNKNOWN, not empty",
        )

    raw_updated = snapshot.get("updated_at")
    if isinstance(raw_updated, str) and raw_updated.strip():
        iso = raw_updated.strip()
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            if (ref - dt).total_seconds() > _QUOTA_STALE_MINUTES * 60.0:
                return QuotaSnapshot(
                    status="unknown",
                    stale=True,
                    warning="Quota unreadable/stale — treated as UNKNOWN, not empty",
                )
        except ValueError:
            return QuotaSnapshot(
                status="unknown",
                stale=True,
                warning="Quota unreadable/stale — treated as UNKNOWN, not empty",
            )

    def _flt(val: object) -> float | None:
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        return None

    u5 = _flt(snapshot.get("used_5h_pct"))
    u7 = _flt(snapshot.get("used_7d_pct"))
    reset_min = _flt(snapshot.get("reset_in_minutes"))

    if (
        (u5 is None or u5 == 0.0)
        and (u7 is None or u7 == 0.0)
        and (last_http_status == 429 or str(snapshot.get("status") or "").lower() != "ok")
    ):
        return QuotaSnapshot(
            status="unknown",
            stale=True,
            used_5h_pct=u5,
            used_7d_pct=u7,
            warning="Quota unreadable/stale — treated as UNKNOWN, not empty",
        )

    valid_5h = u5 if u5 is not None else -1.0
    valid_7d = u7 if u7 is not None else -1.0
    binding: Literal["5h", "7d", "none"] = (
        "none"
        if (u5 is None and u7 is None)
        else ("5h" if valid_5h >= valid_7d else "7d")
    )
    peak = max(valid_5h, valid_7d, 0.0)
    status: Literal["ok", "exhausted", "unknown"] = "exhausted" if peak >= 100.0 else "ok"
    recommendation = ""
    if u5 is not None and u5 >= 98.0 and reset_min is not None and reset_min <= 30.0:
        recommendation = "pause_and_wait_for_reset"

    handoff_warn = (100.0 - peak) < _HANDOFF_RESERVE_PCT
    return QuotaSnapshot(
        status=status,
        stale=False,
        used_5h_pct=u5,
        used_7d_pct=u7,
        binding_window=binding,
        reset_in_minutes=reset_min,
        recommendation=recommendation,
        handoff_reserve_warning=handoff_warn,
        warning=(
            "Remaining quota below 5% handoff reserve — run session checkpoint soon."
            if handoff_warn
            else ""
        ),
    )


_CLI_EXEC_SCOPE: ContextVar[tuple[str, str] | None] = ContextVar(
    "gladron_cli_exec_scope",
    default=None,
)


def set_cli_execution_scope(
    project_id: str,
    chat_id: str | None = None,
) -> Token[tuple[str, str] | None]:
    """Bind current async/thread execution context to `(project_id, chat_id)`."""
    return _CLI_EXEC_SCOPE.set((project_id, chat_id or ""))


def reset_cli_execution_scope(token: Token[tuple[str, str] | None]) -> None:
    """Restore previous CLI execution scope token."""
    _CLI_EXEC_SCOPE.reset(token)


def get_cli_execution_scope() -> tuple[str, str] | None:
    """Return active `(project_id, chat_id)` scope if bound."""
    return _CLI_EXEC_SCOPE.get()


@dataclass
class _ActiveCliEntry:
    entry_id: int
    project_id: str
    chat_id: str
    cwd: str | None
    cancel_event: threading.Event
    process: subprocess.Popen[bytes] | None = None
    job: JobObject | None = None


_CLI_REGISTRY_LOCK: threading.Lock = threading.Lock()
_ACTIVE_CLI_ENTRIES: dict[int, _ActiveCliEntry] = {}
_NEXT_ENTRY_ID: int = 1


def _register_cli_entry(
    *,
    project_id: str,
    chat_id: str,
    cwd: str | None,
) -> _ActiveCliEntry:
    global _NEXT_ENTRY_ID
    with _CLI_REGISTRY_LOCK:
        entry_id = _NEXT_ENTRY_ID
        _NEXT_ENTRY_ID += 1
        entry = _ActiveCliEntry(
            entry_id=entry_id,
            project_id=project_id,
            chat_id=chat_id,
            cwd=cwd,
            cancel_event=threading.Event(),
        )
        _ACTIVE_CLI_ENTRIES[entry_id] = entry
        return entry


def _unregister_cli_entry(entry_id: int) -> None:
    with _CLI_REGISTRY_LOCK:
        _ACTIVE_CLI_ENTRIES.pop(entry_id, None)


def _terminate_entry_process(entry: _ActiveCliEntry) -> None:
    job = entry.job
    proc = entry.process
    if job is not None and not job.closed:
        try:
            job.terminate(exit_code=1)
        except ExecError as exc:
            logger.debug("Job terminate during CLI cancel reported: %s", exc.message)
        try:
            job.close()
        except ExecError as exc:
            logger.debug("Job close during CLI cancel reported: %s", exc.message)
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError as exc:
            logger.debug("Process kill during CLI cancel reported: %s", exc)


def cancel_cli_processes(
    *,
    project_id: str | None = None,
    chat_id: str | None = None,
) -> int:
    """Cancel active Antigravity CLI runs matching `project_id` and optional `chat_id`."""
    with _CLI_REGISTRY_LOCK:
        matches: list[_ActiveCliEntry] = []
        for entry in _ACTIVE_CLI_ENTRIES.values():
            if project_id is not None and entry.project_id != project_id:
                continue
            if chat_id is not None and entry.chat_id != chat_id:
                continue
            matches.append(entry)
    for entry in matches:
        entry.cancel_event.set()
        _terminate_entry_process(entry)
    return len(matches)


def active_cli_process_count(project_id: str | None = None) -> int:
    """Count currently running CLI executions globally or for a project."""
    with _CLI_REGISTRY_LOCK:
        if project_id is None:
            return len(_ACTIVE_CLI_ENTRIES)
        return sum(1 for entry in _ACTIVE_CLI_ENTRIES.values() if entry.project_id == project_id)


def _drain_stream_chunks(
    stream: object,
    chunks: list[bytes],
    max_bytes: int,
) -> None:
    if not hasattr(stream, "read"):
        return
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        if isinstance(chunk, str):
            raw = chunk.encode("utf-8", errors="replace")
        elif isinstance(chunk, (bytes, bytearray)):
            raw = bytes(chunk)
        else:
            break
        if total < max_bytes:
            remaining = max_bytes - total
            chunks.append(raw[:remaining])
        total += len(raw)


def _run_cancellable_subprocess(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    entry: _ActiveCliEntry | None = None,
) -> ExecResult:
    """Execute a CLI command attached to a JobObject with instant cancel polling."""
    if not args:
        raise ExecError("Command arguments must not be empty")
    if entry is not None and entry.cancel_event.is_set():
        raise TaskCancelledError("Execution cancelled by user")

    from app.workers.output_proxy import build_worker_proxy_env, detect_rtk_binary

    env = build_worker_proxy_env(build_env(DEFAULT_ENV_ALLOWLIST))
    env["GLADRON_INVOKED_BY"] = "gladron_core"
    env["GLADRON_PROJECT_ROOT"] = str(cwd)
    rtk_bin = detect_rtk_binary()
    if rtk_bin is not None:
        env["GLADRON_RTK_BINARY"] = str(rtk_bin)
    exe = shutil.which(args[0], path=env.get("PATH")) or args[0]
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | getattr(
        subprocess, "CREATE_NO_WINDOW", 0x08000000
    )

    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(  # noqa: S603  # nosec B603
            [exe, *args[1:]],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise ExecError(f"Failed spawning command {args[0]}: {exc}") from exc

    job: JobObject | None = None
    if is_windows():
        try:
            job = JobObject(kill_on_close=True)
            job.assign_pid(proc.pid)
        except ExecError as exc:
            logger.debug("Could not attach CLI process to JobObject: %s", exc.message)

    if entry is not None:
        with _CLI_REGISTRY_LOCK:
            entry.process = proc
            entry.job = job
        if entry.cancel_event.is_set():
            _terminate_entry_process(entry)
            raise TaskCancelledError("Execution cancelled by user")

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    t_out = threading.Thread(
        target=_drain_stream_chunks,
        args=(proc.stdout, stdout_chunks, DEFAULT_PROCESS_MAX_OUTPUT_BYTES),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stream_chunks,
        args=(proc.stderr, stderr_chunks, DEFAULT_PROCESS_MAX_OUTPUT_BYTES),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    timed_out = False
    returncode: int | None = None
    try:
        while True:
            polled = proc.poll()
            if polled is not None:
                returncode = polled
                break
            if entry is not None and entry.cancel_event.is_set():
                _terminate_entry_process(entry)
                raise TaskCancelledError("Execution cancelled by user")
            elapsed = time.monotonic() - t0
            if timeout_s > 0 and elapsed >= timeout_s:
                timed_out = True
                if job is not None and not job.closed:
                    try:
                        job.terminate(exit_code=1)
                    except ExecError as exc:
                        logger.debug("Job terminate on timeout failed: %s", exc.message)
                try:
                    proc.kill()
                except OSError as exc:
                    logger.debug("Process kill on timeout reported: %s", exc)
                break
            if entry is not None:
                entry.cancel_event.wait(DEFAULT_PROCESS_POLL_S)
            else:
                time.sleep(DEFAULT_PROCESS_POLL_S)

        if entry is not None and entry.cancel_event.is_set():
            _terminate_entry_process(entry)
            raise TaskCancelledError("Execution cancelled by user")
    finally:
        if entry is not None:
            with _CLI_REGISTRY_LOCK:
                entry.process = None
                entry.job = None
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if job is not None and not job.closed:
            try:
                job.close()
            except ExecError as exc:
                logger.debug("Job close in cleanup reported: %s", exc.message)

    duration_s = time.monotonic() - t0
    stdout_bytes = b"".join(stdout_chunks)
    stderr_bytes = b"".join(stderr_chunks)
    return ExecResult(
        args=tuple(args),
        returncode=returncode if returncode is not None else -1,
        stdout=stdout_bytes.decode("utf-8", errors="replace"),
        stderr=stderr_bytes.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        truncated=(
            len(stdout_bytes) >= DEFAULT_PROCESS_MAX_OUTPUT_BYTES
            or len(stderr_bytes) >= DEFAULT_PROCESS_MAX_OUTPUT_BYTES
        ),
        duration_s=duration_s,
    )
MAX_INLINE_PROMPT_CHARS: Final[int] = 16000
JSON_HINT: Final[str] = "Respond with a single valid JSON value and nothing else."
logger = logging.getLogger(__name__)

_QUOTA_PATTERNS: Final[tuple[str, ...]] = (
    r"quota\s+exceeded",
    r"resource[_\s]+exhausted",
    r"usage\s+limit",
    r"limit\s+reached",
    r"insufficient\s+quota",
)
_RATE_LIMIT_PATTERNS: Final[tuple[str, ...]] = (
    r"rate[_\s]+limit",
    r"too\s+many\s+requests",
    r"\b429\b",
)
_AUTH_PATTERNS: Final[tuple[str, ...]] = (
    r"authentication\s+required",
    r"please\s+log\s*in",
    r"not\s+logged\s*in",
    r"unauthenticated",
    r"unauthorized",
    r"sign\s*in",
    r"\b401\b",
)
_BAD_REQUEST_PATTERNS: Final[tuple[str, ...]] = (
    r"invalid\s+model",
    r"unknown\s+model",
    r"schema\s+is\s+not\s+valid",
    r"invalid\s+--",
)


def resolve_agy_binary(executable: Sequence[str] = ("agy",)) -> str | None:
    """Resolve the Antigravity CLI executable via PATH or %LOCALAPPDATA%\\agy\\bin\\agy.exe."""
    for name in executable:
        clean = name.strip()
        if not clean:
            continue
        found = shutil.which(clean)
        if found is not None:
            return str(Path(found))
        candidate = Path(clean)
        if candidate.is_file():
            return str(candidate)

    if any(Path(name.strip()).stem.lower() in ("agy", "antigravity") for name in executable if name.strip()):
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data and local_app_data.strip():
            fallback = Path(local_app_data.strip()) / "agy" / "bin" / "agy.exe"
            if fallback.is_file():
                return str(fallback)
    return None


def infer_agy_model_metadata(model_id: str) -> tuple[int, list[str]]:
    """Infer context window and capability tags for an Antigravity CLI model identifier."""
    lower = model_id.strip().lower()
    tags: list[str] = ["coding", "reasoning"]
    if "low" in lower or "flash" in lower or "mini" in lower:
        tags.append("cheap")

    if lower.startswith("gemini"):
        return 1_048_576, tags
    if lower.startswith("claude"):
        return 200_000, tags
    return 128_000, tags


def parse_agy_models_output(raw_stdout: str) -> list[ModelInfo]:
    """Parse tab-separated `<model_id>\\t<display_name>` output from `agy models`."""
    models: list[ModelInfo] = []
    seen: set[str] = set()
    for line in raw_stdout.splitlines():
        stripped = line.strip()
        if not stripped or "\t" not in line:
            continue
        model_id_raw, _display_name = line.split("\t", 1)
        model_id = model_id_raw.strip()
        if not model_id or any(ch.isspace() for ch in model_id) or model_id in seen:
            continue
        seen.add(model_id)
        context_window, tags = infer_agy_model_metadata(model_id)
        models.append(
            ModelInfo(
                id=model_id,
                provider="antigravity_cli",
                context_window=context_window,
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
                tags=tags,
            )
        )
    return models


def _format_messages_as_prompt(
    messages: Sequence[LLMMessage],
    *,
    has_json_schema: bool,
) -> str:
    sys_parts = [m.content.strip() for m in messages if m.role == "system" and m.content.strip()]
    conv_msgs = [m for m in messages if m.role != "system"]
    sections: list[str] = []

    if sys_parts:
        sections.append("[SYSTEM INSTRUCTIONS]\n" + "\n\n".join(sys_parts))

    if len(conv_msgs) == 1 and conv_msgs[0].role == "user":
        sections.append(conv_msgs[0].content)
    elif conv_msgs:
        turns: list[str] = []
        for msg in conv_msgs:
            label = msg.role.upper()
            turns.append(f"[{label}]\n{msg.content}")
        sections.append("\n\n".join(turns))

    prompt = "\n\n".join(sections).strip()
    if has_json_schema and JSON_HINT not in prompt:
        prompt = f"{prompt}\n\n{JSON_HINT}" if prompt else JSON_HINT
    return prompt


def _extract_json_object(raw_stdout: str) -> Mapping[str, Any] | None:
    stripped = raw_stdout.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError as exc:
        logger.debug("Full-stdout JSON parse failed; falling back to NDJSON tail scan: %s", exc)

    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not (candidate.startswith("{") and candidate.endswith("}")):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as exc:
            logger.debug("Skipping non-JSON stdout line during extraction: %s", exc)
            continue
    return None


def _matches_any(text: str, patterns: Sequence[str]) -> bool:
    return any(re.search(pat, text, re.IGNORECASE) for pat in patterns)


def _classify_cli_failure(
    returncode: int | None,
    combined_text: str,
    status: str = "",
) -> Exception:
    probe_text = f"{status}\n{combined_text}".strip()
    excerpt = probe_text[:400] if probe_text else f"exit code {returncode}"
    if _matches_any(probe_text, _AUTH_PATTERNS):
        return LLMAuthError(f"Antigravity CLI authentication required: {excerpt}")
    if _matches_any(probe_text, _QUOTA_PATTERNS):
        return LLMQuotaExhausted(f"Antigravity CLI quota exhausted: {excerpt}")
    if _matches_any(probe_text, _RATE_LIMIT_PATTERNS):
        return LLMRateLimited(f"Antigravity CLI rate limited: {excerpt}")
    if _matches_any(probe_text, _BAD_REQUEST_PATTERNS):
        return LLMBadRequest(f"Antigravity CLI rejected request: {excerpt}")
    return LLMProviderDown(f"Antigravity CLI failed (exit={returncode}): {excerpt}")


def _to_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except ValueError:
            return 0
    return 0


class AntigravityCliProvider(ProviderClient):
    """LLM ProviderClient backed by headless `agy.exe` using Antigravity session quota."""

    name: str = "antigravity_cli"
    keyless: bool = True

    def __init__(
        self,
        *,
        binary_path: str | None = None,
        binary_resolver: Callable[[], str | None] | None = None,
        runner: Callable[..., ExecResult] | None = None,
        health_runner: Callable[..., ExecResult] | None = None,
        default_timeout_s: float = DEFAULT_AGY_TIMEOUT_S,
        agent_timeout_s: float = DEFAULT_AGY_AGENT_TIMEOUT_S,
        max_inline_prompt_chars: int = MAX_INLINE_PROMPT_CHARS,
        max_transient_retries: int = DEFAULT_AGY_MAX_TRANSIENT_RETRIES,
        retry_base_delay_s: float = DEFAULT_AGY_RETRY_BASE_DELAY_S,
        max_total_backoff_s: float = DEFAULT_AGY_MAX_BACKOFF_S,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        transport: Literal["stream_json", "acp"] = "stream_json",
        unsafe_skip_permissions: bool = False,
        watchdog_config: WatchdogConfig | None = None,
        session_pool: WarmSessionPool | None = None,
    ) -> None:
        self._fixed_binary = binary_path
        self._binary_resolver = binary_resolver
        self._custom_runner = runner is not None
        self._runner: Callable[..., ExecResult] = runner if runner is not None else safe_run
        self._health_runner = health_runner
        self._default_timeout_s = default_timeout_s
        self._agent_timeout_s = agent_timeout_s
        self._max_inline_prompt_chars = max_inline_prompt_chars
        self._max_transient_retries = max(0, max_transient_retries)
        self._retry_base_delay_s = max(0.0, retry_base_delay_s)
        self._max_total_backoff_s = max(0.0, max_total_backoff_s)
        self._sleep_fn = sleep_fn
        self._transport = transport
        self._unsafe_skip_permissions = unsafe_skip_permissions
        self._watchdog_config = watchdog_config
        self._session_pool = session_pool
        self.key_getter: Callable[[], str | None] = lambda: None

    @property
    def transport(self) -> Literal["stream_json", "acp"]:
        """Active CLI transport mode (`stream_json` default, or `acp`)."""
        return self._transport

    @property
    def session_pool(self) -> WarmSessionPool:
        """Warm persistent stream-json session pool."""
        if self._session_pool is None:
            from app.workers.session_pool import WarmSessionPool

            self._session_pool = WarmSessionPool()
        return self._session_pool

    def create_acp_adapter(
        self,
        *,
        policy: AcpPermissionPolicy | None = None,
        warm_session_id: str | None = None,
    ) -> AcpWorkerAdapter:
        """Instantiate an AcpWorkerAdapter backed by the resolved `agy acp` binary."""
        from app.workers.acp_adapter import AcpWorkerAdapter

        binary = self.resolve_binary() or "agy"
        return AcpWorkerAdapter(
            [binary, "acp"],
            policy=policy,
            warm_session_id=warm_session_id,
        )

    def __repr__(self) -> str:
        return f"AntigravityCliProvider(name={self.name!r}, keyless={self.keyless!r})"

    def _resolve_timeout_s(self, request: CompletionRequest, effective_mode: str) -> float:
        if effective_mode == "accept-edits" and request.timeout_s == 60.0:
            return self._agent_timeout_s
        if request.timeout_s > 0:
            return float(request.timeout_s)
        return self._agent_timeout_s if effective_mode == "accept-edits" else self._default_timeout_s

    def _probe_health(self, binary: str) -> bool:
        probe_runner = self._health_runner or (self._runner if self._custom_runner else None)
        argv = [binary, "--version"]
        cwd = Path.cwd()
        try:
            if probe_runner is not None:
                res = probe_runner(argv, cwd=cwd, timeout_s=DEFAULT_AGY_HEALTH_TIMEOUT_S)
            else:
                res = _run_cancellable_subprocess(
                    argv,
                    cwd=cwd,
                    timeout_s=DEFAULT_AGY_HEALTH_TIMEOUT_S,
                )
        except (ExecError, TaskCancelledError, OSError):
            return False
        return (not res.timed_out) and res.returncode == 0

    async def _sleep_interruptible(
        self,
        delay_s: float,
        cancel_event: threading.Event,
    ) -> None:
        if cancel_event.is_set():
            raise TaskCancelledError("Execution cancelled by user")
        if delay_s <= 0:
            return
        if self._sleep_fn is not None:
            await self._sleep_fn(delay_s)
            if cancel_event.is_set():
                raise TaskCancelledError("Execution cancelled by user")
            return
        deadline = time.monotonic() + delay_s
        while True:
            if cancel_event.is_set():
                raise TaskCancelledError("Execution cancelled by user")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.25, remaining))

    async def _run_cli_with_entry(
        self,
        argv: list[str],
        *,
        work_cwd: Path,
        timeout_s: float,
        entry: _ActiveCliEntry,
    ) -> ExecResult:
        if entry.cancel_event.is_set():
            raise TaskCancelledError("Execution cancelled by user")
        if not self._custom_runner:
            return await asyncio.to_thread(
                _run_cancellable_subprocess,
                argv,
                cwd=work_cwd,
                timeout_s=timeout_s + 30.0,
                entry=entry,
            )
        res = await asyncio.to_thread(
            self._runner,
            argv,
            cwd=work_cwd,
            timeout_s=timeout_s + 5.0,
        )
        if entry.cancel_event.is_set():
            raise TaskCancelledError("Execution cancelled by user")
        return res

    def resolve_binary(self) -> str | None:
        """Resolve `agy.exe` path dynamically or via test override."""
        if self._fixed_binary is not None:
            clean = self._fixed_binary.strip()
            return clean if clean else None
        if self._binary_resolver is not None:
            return self._binary_resolver()
        return resolve_agy_binary(("agy",))

    def is_available(self) -> bool:
        """Return True when the headless `agy` executable can be resolved."""
        return self.resolve_binary() is not None

    async def list_models(self) -> list[ModelInfo]:
        """Query live Antigravity quota models via `agy models`."""
        binary = self.resolve_binary()
        if binary is None:
            return []

        with tempfile.TemporaryDirectory(
            prefix="gladron_agy_models_",
            ignore_cleanup_errors=True,
        ) as tmp_dir:
            cwd = Path(tmp_dir)
            try:
                res = await asyncio.to_thread(
                    self._runner,
                    [binary, "models"],
                    cwd=cwd,
                    timeout_s=DEFAULT_AGY_MODELS_TIMEOUT_S,
                )
            except ExecError as exc:
                raise LLMProviderDown(f"Failed running agy models: {exc.message}") from exc

        if res.timed_out:
            raise LLMTimeout("Timed out listing Antigravity CLI models")
        if res.returncode != 0:
            raise _classify_cli_failure(res.returncode, f"{res.stdout}\n{res.stderr}")
        return parse_agy_models_output(res.stdout)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Execute a completion via headless `agy.exe --output-format json`."""
        binary = self.resolve_binary()
        if binary is None:
            raise LLMAuthError(
                "Antigravity CLI (agy.exe) not found on PATH or %LOCALAPPDATA%\\agy\\bin"
            )

        prompt = _format_messages_as_prompt(
            request.messages,
            has_json_schema=request.json_schema is not None,
        )
        if not prompt.strip():
            raise LLMBadRequest("Prompt must contain at least one non-empty message")

        effective_mode: Literal["plan", "accept-edits"] = (
            "accept-edits"
            if request.execution_mode == "accept-edits" and request.json_schema is None
            else "plan"
        )
        timeout_s = self._resolve_timeout_s(request, effective_mode)
        scope = get_cli_execution_scope()
        project_id, chat_id = scope if scope is not None else ("", "")
        entry = _register_cli_entry(
            project_id=project_id,
            chat_id=chat_id,
            cwd=str(request.cwd) if request.cwd is not None else None,
        )
        total_slept = 0.0
        denied_recovery_used = False
        active_prompt = (
            f"{_ASK_READONLY_GUARDRAIL}{prompt}"
            if effective_mode == "plan" and request.json_schema is None
            else prompt
        )
        try:
            for attempt in range(self._max_transient_retries + 1):
                if entry.cancel_event.is_set():
                    raise TaskCancelledError("Execution cancelled by user")
                try:
                    return await self._complete_once(
                        request=request,
                        binary=binary,
                        effective_mode=effective_mode,
                        prompt=active_prompt,
                        timeout_s=timeout_s,
                        entry=entry,
                    )
                except _DeniedActionEmptyResponseError as exc:
                    if denied_recovery_used:
                        tools_label = ", ".join(exc.denied_names) or "restricted tool"
                        raise LLMBadRequest(
                            f"empty completion (headless CLI denied {tools_label})"
                        ) from exc
                    denied_recovery_used = True
                    tools_label = ", ".join(exc.denied_names) or "Bash/command"
                    logger.warning(
                        "Antigravity CLI returned empty response after denied_actions=%s; "
                        "retrying once with explicit no-shell recovery instruction.",
                        exc.denied_names,
                    )
                    recovery_note = (
                        f"[HEADLESS RECOVERY: Your previous attempt tried to invoke {tools_label}, "
                        "which is auto-denied in headless read-only mode. Do NOT invoke any "
                        "shell, terminal, bash, or write tools. Answer the user's question "
                        "directly in plain text using only the provided context.]\n\n"
                    )
                    try:
                        return await self._complete_once(
                            request=request,
                            binary=binary,
                            effective_mode="plan",
                            prompt=f"{recovery_note}{prompt}",
                            timeout_s=timeout_s,
                            entry=entry,
                            force_isolated_cwd=True,
                        )
                    except _DeniedActionEmptyResponseError as retry_exc:
                        retry_label = ", ".join(retry_exc.denied_names) or tools_label
                        raise LLMBadRequest(
                            f"empty completion (headless CLI denied {retry_label})"
                        ) from retry_exc
                except (
                    LLMAuthError,
                    LLMQuotaExhausted,
                    LLMBadRequest,
                    LLMTimeout,
                    TaskCancelledError,
                    WorkerWriteDeniedError,
                ):
                    raise
                except GladronError as exc:
                    if exc.code == "WATCHDOG_ABORTED":
                        raise
                    if isinstance(exc, (LLMRateLimited, LLMProviderDown)):
                        if attempt >= self._max_transient_retries:
                            raise
                        remaining_budget = self._max_total_backoff_s - total_slept
                        if self._max_total_backoff_s > 0.0 and remaining_budget <= 0.0:
                            raise

                        healthy = await asyncio.to_thread(self._probe_health, binary)
                        logger.warning(
                            "Antigravity CLI transient failure on attempt %d/%d (health_ok=%s): %s",
                            attempt + 1,
                            self._max_transient_retries + 1,
                            healthy,
                            exc.code,
                        )
                        delay = self._retry_base_delay_s * (3**attempt)
                        if isinstance(exc, LLMRateLimited) and exc.retry_after_s is not None:
                            delay = max(delay, float(exc.retry_after_s))
                        if self._max_total_backoff_s > 0.0:
                            delay = min(delay, remaining_budget)
                        await self._sleep_interruptible(delay, entry.cancel_event)
                        total_slept += delay
                    else:
                        raise

            raise LLMProviderDown("Antigravity CLI exhausted retries without a completion")
        finally:
            _unregister_cli_entry(entry.entry_id)

    async def _complete_once(
        self,
        *,
        request: CompletionRequest,
        binary: str,
        effective_mode: Literal["plan", "accept-edits"],
        prompt: str,
        timeout_s: float,
        entry: _ActiveCliEntry,
        force_isolated_cwd: bool = False,
    ) -> CompletionResponse:
        use_repo_cwd = (
            not force_isolated_cwd
            and request.cwd is not None
            and request.cwd.is_dir()
        )

        with tempfile.TemporaryDirectory(
            prefix="gladron_agy_llm_",
            ignore_cleanup_errors=True,
        ) as tmp_dir:
            temp_dir = Path(tmp_dir)
            work_cwd = request.cwd if use_repo_cwd and request.cwd is not None else temp_dir

            settings_path: Path | None = None
            if effective_mode == "accept-edits":
                settings_path = temp_dir / "ephemeral_settings.json"
                ephemeral_settings = {
                    "permissions": {
                        "allow": [
                            "command(*)",
                        ],
                    },
                }
                settings_path.write_text(
                    json.dumps(ephemeral_settings, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                    newline="\n",
                )

            schema_path: Path | None = None
            if request.json_schema is not None:
                schema_path = temp_dir / "schema.json"
                schema_json = json.dumps(dict(request.json_schema), ensure_ascii=False)
                schema_path.write_text(schema_json + "\n", encoding="utf-8", newline="\n")

            if len(prompt) > self._max_inline_prompt_chars:
                prompt_file = temp_dir / "prompt.md"
                prompt_file.write_text(prompt + "\n", encoding="utf-8", newline="\n")
                location = (
                    "prompt.md in the current working directory"
                    if not use_repo_cwd
                    else str(prompt_file)
                )
                if effective_mode == "accept-edits":
                    arg_prompt = (
                        f"Read {location} completely and respond according to its instructions."
                    )
                else:
                    arg_prompt = (
                        f"Read {location} completely and respond "
                        "according to its instructions without modifying any files."
                    )
            else:
                arg_prompt = f"\n{prompt}" if prompt.startswith("-") else prompt

            argv = build_agy_command(
                binary=binary,
                model=request.model,
                mode=effective_mode,
                repo_root=work_cwd,
                output_format="stream-json",
                settings_path=settings_path,
                timeout_s=timeout_s,
                conversation_id=request.conversation_id,
                json_schema_path=schema_path,
                unsafe_skip_permissions=self._unsafe_skip_permissions,
                disable_slash_commands=(
                    request.json_schema is not None
                    or (effective_mode == "plan" and not use_repo_cwd)
                ),
                prompt_arg=arg_prompt,
            )

            hook_policy_written = False
            if effective_mode == "accept-edits" and use_repo_cwd and request.cwd is not None:
                from app.workers.acp_adapter import AcpPermissionPolicy
                from app.workers.hook_policies import (
                    cleanup_transient_hook_policy,
                    write_transient_hook_policy,
                )

                write_transient_hook_policy(
                    work_cwd,
                    tool_id="antigravity",
                    policy=AcpPermissionPolicy(),
                )
                hook_policy_written = True

            try:
                res = await self._run_cli_with_entry(
                    argv,
                    work_cwd=work_cwd,
                    timeout_s=timeout_s,
                    entry=entry,
                )
            except ExecError as exc:
                raise LLMProviderDown(f"Failed executing agy CLI: {exc.message}") from exc
            finally:
                if hook_policy_written:
                    from app.workers.hook_policies import cleanup_transient_hook_policy

                    cleanup_transient_hook_policy(work_cwd)

        if res.timed_out:
            raise LLMTimeout(f"Antigravity CLI timed out after {timeout_s:.1f}s")

        # Supervise NDJSON stream output (also handles single-JSON fallback seamlessly)
        from app.workers.stream_watchdog import StreamJsonWatchdog

        watchdog = StreamJsonWatchdog(self._watchdog_config)
        for raw_line in res.stdout.splitlines():
            watchdog.feed_line(raw_line, mode=effective_mode)
        wd_tel = watchdog.telemetry()

        payload = wd_tel.raw_final_payload or _extract_json_object(res.stdout)
        if isinstance(payload, Mapping) and payload.get("event") == "result":
            inner_res = payload.get("result")
            if isinstance(inner_res, Mapping):
                payload = dict(inner_res)
        combined_err = f"{res.stderr}\n{res.stdout}".strip()
        if payload is None:
            if res.returncode != 0:
                raise _classify_cli_failure(res.returncode, combined_err)
            if wd_tel.final_text:
                payload = {"status": "SUCCESS", "response": wd_tel.final_text}
            else:
                raise LLMBadRequest("Antigravity CLI returned non-JSON response")

        # Audit denied_actions even on exit 0 / SUCCESS in agent/accept-edits mode!
        if effective_mode == "accept-edits" and wd_tel.denied_actions:
            write_denials = [
                a
                for a in wd_tel.denied_actions
                if str(a.get("tool") or a.get("tool_name") or a.get("name") or "").lower()
                in _WRITE_ACTION_NAMES
                or "write" in str(a.get("tool") or a.get("reason") or "").lower()
                or "edit" in str(a.get("tool") or a.get("reason") or "").lower()
            ]
            if write_denials:
                raise WorkerWriteDeniedError(write_denials)

        raw_status = payload.get("status")
        status = str(raw_status).strip() if raw_status is not None else ""
        if status.upper() != "SUCCESS":
            err_detail = str(
                payload.get("error")
                or payload.get("message")
                or payload.get("response")
                or combined_err
            )
            raise _classify_cli_failure(res.returncode, err_detail, status=status)

        if res.returncode not in (0, None):
            raise _classify_cli_failure(res.returncode, combined_err, status=status)

        text_out = ""
        structured = payload.get("structured_output")
        if request.json_schema is not None and structured is not None:
            text_out = json.dumps(structured, ensure_ascii=False)
        else:
            raw_resp = payload.get("response")
            if isinstance(raw_resp, str):
                text_out = raw_resp.strip()

        if not text_out.strip():
            denied_raw = payload.get("denied_actions")
            denied_names: list[str] = []
            if isinstance(denied_raw, list):
                for item in denied_raw:
                    if isinstance(item, Mapping):
                        name = str(item.get("display_name") or item.get("action") or "").strip()
                        if name:
                            denied_names.append(name)
            if denied_names or "auto-denied" in res.stderr.lower():
                raise _DeniedActionEmptyResponseError(denied_names or ["command"])
            raise LLMBadRequest("empty completion")

        usage_raw = payload.get("usage")
        tokens_in = 0
        tokens_out = 0
        tokens_cache_read = 0
        tokens_cache_write = 0
        if isinstance(usage_raw, Mapping):
            tokens_in = _to_int(usage_raw.get("input_tokens"))
            tokens_out = _to_int(usage_raw.get("output_tokens"))
            thinking_tokens = _to_int(usage_raw.get("thinking_tokens"))
            if tokens_out == 0 and thinking_tokens > 0:
                tokens_out = thinking_tokens
            tokens_cache_read = (
                _to_int(usage_raw.get("cache_read_tokens"))
                or _to_int(usage_raw.get("cache_read_input_tokens"))
                or _to_int(usage_raw.get("cached_tokens"))
                or _to_int(usage_raw.get("tokens_cache_read"))
            )
            tokens_cache_write = (
                _to_int(usage_raw.get("cache_creation_input_tokens"))
                or _to_int(usage_raw.get("tokens_cache_write"))
            )

        raw_id = payload.get("conversation_id")
        return CompletionResponse(
            text=text_out,
            usage=Usage(
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_cache_read=tokens_cache_read,
                tokens_cache_write=tokens_cache_write,
            ),
            model=request.model,
            provider=self.name,
            finish_reason=status or "SUCCESS",
            raw_id=str(raw_id) if raw_id is not None else None,
        )
