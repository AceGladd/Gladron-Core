"""Out-of-band NDJSON StreamJsonWatchdog for Antigravity CLI stream-json supervision (V8-P3)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.errors import GladronError
from app.core.types import FrozenModel

__all__ = [
    "StreamJsonWatchdog",
    "StreamWatchdogTelemetry",
    "WatchdogAbortEvent",
    "WatchdogAbortedError",
    "WatchdogConfig",
    "WatchdogReasonCode",
]

WatchdogReasonCode = Literal[
    "LOOP_DETECTED",
    "THRASH_DETECTED",
    "ZERO_PROGRESS",
    "RUNAWAY_OUTPUT",
    "DENIED_ACTION_BURST",
    "STALL_TIMEOUT",
]

_READ_ONLY_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "grep_search",
        "find_by_name",
        "list_dir",
        "search_files",
        "glob",
        "read",
    }
)
_EDIT_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "patch_file",
        "gladron_edit",
    }
)
_TEST_CMD_MARKERS: Final[tuple[str, ...]] = ("pytest", "vitest", "jest", "mypy", "ruff", "tsc", "npm test")


class WatchdogConfig(FrozenModel):
    """Configurable thresholds for StreamJsonWatchdog (Enforce ON by default)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enforce: bool = True
    stall_timeout_s: float = Field(default=180.0, gt=0.0)
    max_output_chars: int = Field(default=1_000_000, ge=1_000)
    max_identical_consecutive: int = Field(default=3, ge=2)
    max_identical_in_window: int = Field(default=5, ge=3)
    window_size: int = Field(default=10, ge=4)
    max_edit_test_thrash: int = Field(default=4, ge=2)
    max_read_burst: int = Field(default=12, ge=3)
    max_denied_actions: int = Field(default=2, ge=1)


class WatchdogAbortEvent(FrozenModel):
    """Structured abort event emitted when StreamJsonWatchdog terminates a runaway worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason_code: WatchdogReasonCode
    offending_pattern: str
    tool_calls_observed: int = Field(default=0, ge=0)
    estimated_tokens_saved: int = Field(default=0, ge=0)
    detail: str = ""


class WatchdogAbortedError(GladronError):
    """Raised when StreamJsonWatchdog aborts a looping, thrashing, or stalled worker."""

    code = "WATCHDOG_ABORTED"

    def __init__(self, event: WatchdogAbortEvent) -> None:
        self.event = event
        super().__init__(
            f"[WATCHDOG ABORTED: {event.reason_code}] {event.detail or event.offending_pattern}",
            details=event.model_dump(mode="json"),
        )


class StreamWatchdogTelemetry(FrozenModel):
    """Aggregated telemetry collected live from an NDJSON stream-json session."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_calls_count: int = Field(default=0, ge=0)
    denied_actions: list[dict[str, object]] = Field(default_factory=list)
    files_touched_claimed: list[str] = Field(default_factory=list)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    tokens_cache_read: int = Field(default=0, ge=0)
    tokens_cache_write: int = Field(default=0, ge=0)
    output_chars: int = Field(default=0, ge=0)
    final_text: str = ""
    conversation_id: str | None = None
    status: str = ""
    raw_final_payload: dict[str, object] | None = None


def _canonical_args_sha(args: object) -> str:
    try:
        serialized = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except TypeError:
        serialized = str(args)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


def _int_val(obj: Mapping[str, object], *keys: str) -> int:
    for k in keys:
        v = obj.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    return 0


class StreamJsonWatchdog:
    """Line-by-line NDJSON supervisor that kills runaway CLI loops in real time."""

    def __init__(self, config: WatchdogConfig | None = None) -> None:
        self._cfg = config if config is not None else WatchdogConfig()
        self._tool_calls_count = 0
        self._recent_calls: deque[tuple[str, str]] = deque(maxlen=self._cfg.window_size)
        self._consecutive_key: tuple[str, str] | None = None
        self._consecutive_count = 0
        self._consecutive_reads = 0
        self._last_edited_file: str | None = None
        self._thrash_file: str | None = None
        self._thrash_cycles = 0
        self._last_test_error_count: int | None = None
        self._denied_actions: list[dict[str, object]] = []
        self._files_touched: list[str] = []
        self._tokens_in = 0
        self._tokens_out = 0
        self._tokens_cache_read = 0
        self._tokens_cache_write = 0
        self._output_chars = 0
        self._text_parts: list[str] = []
        self._final_response_text = ""
        self._conversation_id: str | None = None
        self._status = ""
        self._raw_final_payload: dict[str, object] | None = None
        self.shadow_events: list[WatchdogAbortEvent] = []

    def _trigger(
        self,
        reason_code: WatchdogReasonCode,
        offending_pattern: str,
        detail: str,
    ) -> WatchdogAbortEvent:
        est_saved = max(2_000, self._tool_calls_count * 800)
        ev = WatchdogAbortEvent(
            reason_code=reason_code,
            offending_pattern=offending_pattern,
            tool_calls_observed=self._tool_calls_count,
            estimated_tokens_saved=est_saved,
            detail=detail,
        )
        if self._cfg.enforce:
            raise WatchdogAbortedError(ev)
        self.shadow_events.append(ev)
        return ev

    def _ingest_usage(self, data: Mapping[str, object]) -> None:
        stats = data.get("stats") or data.get("usage")
        if isinstance(stats, Mapping):
            t_in = _int_val(stats, "input_tokens", "prompt_tokens", "tokens_in")
            t_out = _int_val(stats, "output_tokens", "completion_tokens", "tokens_out")
            t_cr = _int_val(
                stats,
                "cache_read_tokens",
                "cached_tokens",
                "cache_read_input_tokens",
                "tokens_cache_read",
            )
            t_cw = _int_val(stats, "cache_creation_input_tokens", "tokens_cache_write")
            if t_in:
                self._tokens_in = max(self._tokens_in, t_in)
            if t_out:
                self._tokens_out = max(self._tokens_out, t_out)
            if t_cr:
                self._tokens_cache_read = max(self._tokens_cache_read, t_cr)
            if t_cw:
                self._tokens_cache_write = max(self._tokens_cache_write, t_cw)

    def feed_line(
        self,
        line: str,
        *,
        mode: str = "accept-edits",
    ) -> WatchdogAbortEvent | None:
        """Process one NDJSON line; raises WatchdogAbortedError if enforce=True and rule trips."""
        self._output_chars += len(line)
        if self._output_chars > self._cfg.max_output_chars:
            return self._trigger(
                "RUNAWAY_OUTPUT",
                f"output_chars={self._output_chars}>{self._cfg.max_output_chars}",
                f"Streamed output exceeded safety cap ({self._cfg.max_output_chars} chars).",
            )

        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            return None
        try:
            raw_obj = json.loads(stripped)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw_obj, dict):
            return None

        # Unwrap `agy --output-format stream-json` event envelopes:
        #   {"event": "result", "result": {"status": "SUCCESS", "response": "...", ...}}
        #   {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": ..., ...}}
        obj: dict[str, object] = raw_obj
        event_kind = raw_obj.get("event")
        if event_kind == "result" and isinstance(raw_obj.get("result"), dict):
            obj = dict(raw_obj["result"])
        elif event_kind == "step_update" and isinstance(raw_obj.get("step_update"), dict):
            obj = dict(raw_obj["step_update"])

        self._ingest_usage(obj)
        conv_id = (
            obj.get("conversation_id")
            or obj.get("session_id")
            or raw_obj.get("conversation_id")
            or raw_obj.get("session_id")
        )
        if isinstance(conv_id, str) and conv_id.strip():
            self._conversation_id = conv_id.strip()

        status = obj.get("status")
        if isinstance(status, str) and status.strip():
            self._status = status.strip()
            self._raw_final_payload = dict(obj)

        # Collect response text deltas or final response
        resp_val = obj.get("response")
        text_delta_val = obj.get("text_delta")
        delta_val = obj.get("delta")
        text_val = obj.get("text")
        if isinstance(resp_val, str) and resp_val.strip():
            self._final_response_text = resp_val.strip()
        elif isinstance(text_delta_val, str) and text_delta_val:
            self._text_parts.append(text_delta_val)
        elif isinstance(delta_val, str):
            self._text_parts.append(delta_val)
        elif obj.get("type") in ("text", "message", "assistant") and isinstance(text_val, str):
            self._text_parts.append(text_val)

        # Collect denied_actions
        denied_raw = obj.get("denied_actions")
        if isinstance(denied_raw, list):
            for item in denied_raw:
                if isinstance(item, Mapping):
                    self._denied_actions.append(dict(item))
                elif isinstance(item, str):
                    self._denied_actions.append({"tool": item, "reason": "denied"})
        elif obj.get("type") == "denied_action":
            self._denied_actions.append(dict(obj))

        if len(self._denied_actions) >= self._cfg.max_denied_actions:
            return self._trigger(
                "DENIED_ACTION_BURST",
                f"denied_actions={len(self._denied_actions)}",
                f"Worker hit {len(self._denied_actions)} denied tool actions.",
            )

        # Tool call event inspection
        ev_type = str(obj.get("type") or "").lower()
        tool_name = str(obj.get("tool") or obj.get("tool_name") or obj.get("name") or "").strip()
        is_tool_call = ev_type in ("tool_call", "tool_use", "function_call") or (
            bool(tool_name) and ("args" in obj or "arguments" in obj or "input" in obj)
        )
        if is_tool_call and tool_name:
            self._tool_calls_count += 1
            args = obj.get("args") or obj.get("arguments") or obj.get("input") or {}
            args_sha = _canonical_args_sha(args)
            call_key = (tool_name.lower(), args_sha)

            if call_key == self._consecutive_key:
                self._consecutive_count += 1
            else:
                self._consecutive_key = call_key
                self._consecutive_count = 1
            self._recent_calls.append(call_key)
            window_repeats = sum(1 for item in self._recent_calls if item == call_key)

            if (
                self._consecutive_count >= self._cfg.max_identical_consecutive
                or window_repeats >= self._cfg.max_identical_in_window
            ):
                return self._trigger(
                    "LOOP_DETECTED",
                    f"{tool_name}#{args_sha}",
                    (
                        f"Identical tool call {tool_name!r} repeated "
                        f"{max(self._consecutive_count, window_repeats)} times."
                    ),
                )

            low_tool = tool_name.lower()
            if low_tool in _EDIT_TOOLS:
                self._consecutive_reads = 0
                fpath = ""
                if isinstance(args, Mapping):
                    fpath = str(args.get("path") or args.get("TargetFile") or args.get("file") or "")
                if fpath:
                    if fpath not in self._files_touched:
                        self._files_touched.append(fpath)
                    self._last_edited_file = fpath
            elif low_tool in _READ_ONLY_TOOLS:
                if mode in ("accept-edits", "auto"):
                    self._consecutive_reads += 1
                    if self._consecutive_reads >= self._cfg.max_read_burst:
                        return self._trigger(
                            "ZERO_PROGRESS",
                            f"consecutive_reads={self._consecutive_reads}",
                            (
                                f"{self._consecutive_reads} consecutive read/search calls "
                                "with 0 edits in agent mode."
                            ),
                        )
            else:
                # Check if this is a test execution result/call for edit-test thrash
                cmd_str = ""
                if isinstance(args, Mapping):
                    raw_cmd = args.get("command") or args.get("CommandLine") or args.get("cmd") or ""
                    cmd_str = str(raw_cmd).lower()
                if any(m in cmd_str for m in _TEST_CMD_MARKERS) and obj.get("failed") is True:
                    err_cnt = _int_val(obj, "error_count", "failed_count")
                    if self._last_edited_file:
                        if self._thrash_file == self._last_edited_file:
                            if self._last_test_error_count is None or err_cnt >= self._last_test_error_count:
                                self._thrash_cycles += 1
                            else:
                                self._thrash_cycles = 1
                        else:
                            self._thrash_file = self._last_edited_file
                            self._thrash_cycles = 1
                        self._last_test_error_count = err_cnt
                        if self._thrash_cycles >= self._cfg.max_edit_test_thrash:
                            return self._trigger(
                                "THRASH_DETECTED",
                                f"{self._thrash_file}:cycles={self._thrash_cycles}",
                                (
                                    f"Edit-test thrash loop ({self._thrash_cycles} failed cycles) "
                                    f"on {self._thrash_file!r} without reducing errors."
                                ),
                            )

        # Also handle explicit tool_result failure events for edit-test thrash
        if ev_type == "tool_result" and obj.get("failed") is True and self._last_edited_file:
            tool_res_name = str(obj.get("tool") or obj.get("name") or "").lower()
            if any(m in tool_res_name for m in ("test", "bash", "run_command", "pytest", "vitest")):
                err_cnt = _int_val(obj, "error_count", "failed_count")
                if self._thrash_file == self._last_edited_file:
                    if self._last_test_error_count is None or err_cnt >= self._last_test_error_count:
                        self._thrash_cycles += 1
                    else:
                        self._thrash_cycles = 1
                else:
                    self._thrash_file = self._last_edited_file
                    self._thrash_cycles = 1
                self._last_test_error_count = err_cnt
                if self._thrash_cycles >= self._cfg.max_edit_test_thrash:
                    return self._trigger(
                        "THRASH_DETECTED",
                        f"{self._thrash_file}:cycles={self._thrash_cycles}",
                        (
                            f"Edit-test thrash loop ({self._thrash_cycles} failed cycles) "
                            f"on {self._thrash_file!r} without reducing errors."
                        ),
                    )

        return None

    def telemetry(self) -> StreamWatchdogTelemetry:
        """Return immutable telemetry snapshot collected so far."""
        final_text = self._final_response_text or "".join(self._text_parts).strip()
        return StreamWatchdogTelemetry(
            tool_calls_count=self._tool_calls_count,
            denied_actions=list(self._denied_actions),
            files_touched_claimed=list(self._files_touched),
            tokens_in=self._tokens_in,
            tokens_out=self._tokens_out,
            tokens_cache_read=self._tokens_cache_read,
            tokens_cache_write=self._tokens_cache_write,
            output_chars=self._output_chars,
            final_text=final_text,
            conversation_id=self._conversation_id,
            status=self._status,
            raw_final_payload=self._raw_final_payload,
        )

    async def supervise_stream(
        self,
        lines: AsyncIterator[str],
        *,
        mode: str = "accept-edits",
        on_abort: Callable[[WatchdogAbortEvent], Awaitable[None] | None] | None = None,
    ) -> StreamWatchdogTelemetry:
        """Supervise an async NDJSON line stream with stall timeout and live abort hooks."""
        aiter = lines.__aiter__()
        while True:
            try:
                line = await asyncio.wait_for(
                    aiter.__anext__(),
                    timeout=self._cfg.stall_timeout_s,
                )
            except StopAsyncIteration:
                break
            except TimeoutError:
                ev = WatchdogAbortEvent(
                    reason_code="STALL_TIMEOUT",
                    offending_pattern=f"idle>{self._cfg.stall_timeout_s}s",
                    tool_calls_observed=self._tool_calls_count,
                    estimated_tokens_saved=max(2_000, self._tool_calls_count * 500),
                    detail=f"No stream bytes received for {self._cfg.stall_timeout_s:.1f}s.",
                )
                if on_abort is not None:
                    res = on_abort(ev)
                    if asyncio.iscoroutine(res):
                        await res
                if self._cfg.enforce:
                    raise WatchdogAbortedError(ev) from None
                self.shadow_events.append(ev)
                break

            try:
                self.feed_line(line, mode=mode)
            except WatchdogAbortedError as exc:
                if on_abort is not None:
                    res = on_abort(exc.event)
                    if asyncio.iscoroutine(res):
                        await res
                raise

        return self.telemetry()
