"""ACP (Agent Client Protocol) JSON-RPC 2.0 stdio worker adapter with live permission control (V7-P4)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.enums import FailureClass
from app.core.types import FrozenModel, ProbeResult
from app.core.winapi import JobObject, is_windows
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll, WorkerState

__all__ = [
    "AcpPermissionPolicy",
    "AcpUsageSummary",
    "AcpWorkerAdapter",
    "evaluate_acp_permission",
]

_DESTRUCTIVE_CMD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:\bgit\s+push\b|\brm\s+-rf\s+/|\bdel\s+/s\s+/q\b|\bformat\s+[a-z]:|\bshutdown\b)"
)
_ROOT_GREP_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:^|\s)(?:grep\s+-[a-z]*r|rg\s+(?:--files|-n|-i|-l)?\s+[^\s]+\s+(?:\.|/|\*)\s*$|find\s+\.\s)"
)


class AcpPermissionPolicy(FrozenModel):
    """Deterministic permission rules evaluated on live ACP session/request_permission callbacks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    writable_paths: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = (".git", ".env", "tech-lock.json", ".gladron")
    already_injected_files: tuple[str, ...] = ()
    block_root_grep: bool = True
    max_tool_calls: int = Field(default=40, ge=1)


class AcpUsageSummary(FrozenModel):
    """Structured token usage reported by an ACP turn/complete or session/update notification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    tokens_cache_read: int = Field(default=0, ge=0)
    tokens_cache_write: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    denied_tool_calls: int = Field(default=0, ge=0)


def _norm_rel(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _matches_any_prefix(rel_path: str, prefixes: Sequence[str]) -> bool:
    norm = _norm_rel(rel_path).lower()
    for p in prefixes:
        np = _norm_rel(p).lower().rstrip("/")
        if not np:
            continue
        if norm == np or norm.startswith(np + "/"):
            return True
    return False


def evaluate_acp_permission(
    method: str,
    params: Mapping[str, object],
    policy: AcpPermissionPolicy,
) -> tuple[bool, str]:
    """Deterministically approve or deny an ACP tool/filesystem/terminal permission request."""
    m = method.strip().lower()

    if m in {"fs/write_text_file", "fs/delete_file", "fs/edit_file"}:
        raw_path = str(params.get("path") or params.get("file") or "")
        norm = _norm_rel(raw_path)
        if not norm or ".." in norm.split("/"):
            return False, f"Denied write to invalid/escaping path {raw_path!r}"
        if _matches_any_prefix(norm, policy.protected_paths):
            return False, f"Denied write to protected path {norm!r}"
        if policy.writable_paths and not _matches_any_prefix(norm, policy.writable_paths):
            return (
                False,
                f"Denied out-of-scope write to {norm!r}; allowed: {list(policy.writable_paths)}",
            )
        return True, f"Approved write to {norm}"

    if m == "fs/read_text_file":
        raw_path = str(params.get("path") or params.get("file") or "")
        norm = _norm_rel(raw_path)
        if _matches_any_prefix(norm, policy.already_injected_files):
            return (
                False,
                f"File {norm!r} is already injected in Zone C context; use the provided slice "
                "or call gladron_slice for a specific symbol.",
            )
        return True, f"Approved read of {norm}"

    if m in {"terminal/create", "terminal/run", "bash/run"}:
        cmd = str(params.get("command") or params.get("cmd") or "")
        if _DESTRUCTIVE_CMD_RE.search(cmd):
            return False, f"Denied destructive/forbidden command: {cmd[:80]}"
        if policy.block_root_grep and _ROOT_GREP_RE.search(cmd):
            return (
                False,
                "Denied repo-root recursive search; call MCP tool `gladron_find` instead.",
            )
        return True, "Approved terminal command"

    return True, f"Approved method {method}"


class _AcpRunState:
    def __init__(
        self,
        *,
        handle_id: str,
        process: asyncio.subprocess.Process,
        job: JobObject | None,
        task_future: asyncio.Task[None],
    ) -> None:
        self.handle_id = handle_id
        self.process = process
        self.job = job
        self.task_future = task_future
        self.session_id: str = ""
        self.state: WorkerState = WorkerState.RUNNING
        self.detail: str = "running"
        self.failure_class: FailureClass | None = None
        self.exit_code: int | None = None
        self.output_lines: list[str] = []
        self.usage: AcpUsageSummary = AcpUsageSummary()
        self.permission_log: list[dict[str, object]] = []


class AcpWorkerAdapter:
    """Newline-delimited JSON-RPC 2.0 ACP client over stdio with live permission interception."""

    name: str = "acp-stdio"

    def __init__(
        self,
        command: Sequence[str],
        *,
        policy: AcpPermissionPolicy | None = None,
        warm_session_id: str | None = None,
    ) -> None:
        self._command = tuple(command)
        self._policy = policy or AcpPermissionPolicy()
        self._warm_session_id = warm_session_id
        self._runs: dict[str, _AcpRunState] = {}

    def probe(self) -> ProbeResult:
        exe = self._command[0] if self._command else ""
        ok = bool(exe and (Path(exe).is_file() or exe in {"python", sys.executable}))
        return ProbeResult(
            name=self.name,
            ok=ok,
            detail=f"acp_cmd={self._command[0] if self._command else 'missing'}",
            version="acp-jsonrpc-2.0",
        )

    def get_usage(self, handle_id: str) -> AcpUsageSummary:
        run = self._runs.get(handle_id)
        return run.usage if run is not None else AcpUsageSummary()

    def get_session_id(self, handle_id: str) -> str:
        run = self._runs.get(handle_id)
        return run.session_id if run is not None else ""

    def get_permission_log(self, handle_id: str) -> list[dict[str, object]]:
        run = self._runs.get(handle_id)
        return list(run.permission_log) if run is not None else []

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        handle_id = f"acp-{uuid.uuid4().hex[:12]}"
        proc = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(task.cwd),
        )
        job: JobObject | None = None
        if is_windows() and proc.pid is not None:
            with contextlib.suppress(Exception):
                job = JobObject(kill_on_close=True)
                job.assign_pid(proc.pid)

        state_holder: list[_AcpRunState] = []

        async def _drive() -> None:
            run = state_holder[0]
            try:
                await asyncio.wait_for(self._drive_protocol(run, task), timeout=task.timeout_s)
            except TimeoutError:
                run.state = WorkerState.FAILED
                run.failure_class = FailureClass.INFRA
                run.detail = f"ACP turn timed out after {task.timeout_s}s"
                await self._send_cancel(run)
            except Exception as exc:
                run.state = WorkerState.FAILED
                run.failure_class = FailureClass.INFRA
                run.detail = f"ACP protocol error: {exc}"
            finally:
                with contextlib.suppress(Exception):
                    if proc.stdin is not None:
                        proc.stdin.close()
                with contextlib.suppress(Exception):
                    rc = await asyncio.wait_for(proc.wait(), timeout=3.0)
                    run.exit_code = rc
                if run.state == WorkerState.RUNNING:
                    run.state = (
                        WorkerState.FINISHED
                        if (run.exit_code in (None, 0))
                        else WorkerState.FAILED
                    )
                if job is not None:
                    with contextlib.suppress(Exception):
                        job.close()

        dummy_task = asyncio.create_task(asyncio.sleep(0))
        run_state = _AcpRunState(
            handle_id=handle_id,
            process=proc,
            job=job,
            task_future=dummy_task,
        )
        state_holder.append(run_state)
        run_state.task_future = asyncio.create_task(_drive())
        self._runs[handle_id] = run_state

        return DispatchHandle(
            handle_id=handle_id,
            adapter=self.name,
            started_at=datetime.now(UTC),
            pid=proc.pid,
            extra={"warm_session_id": self._warm_session_id or ""},
        )

    async def _write_json(self, proc: asyncio.subprocess.Process, payload: Mapping[str, object]) -> None:
        if proc.stdin is None:
            return
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        proc.stdin.write(line)
        await proc.stdin.drain()

    async def _send_cancel(self, run: _AcpRunState) -> None:
        with contextlib.suppress(Exception):
            await self._write_json(
                run.process,
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": run.session_id},
                },
            )

    async def _drive_protocol(self, run: _AcpRunState, task: TaskPackage) -> None:
        proc = run.process
        if proc.stdout is None:
            run.state = WorkerState.FAILED
            run.detail = "ACP stdout unavailable"
            return

        # 1. initialize
        await self._write_json(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientInfo": {"name": "gladron-core", "version": "7.0"}},
            },
        )
        await self._read_until_response_id(run, expected_id=1)

        # 2. session/new (or reuse warm session)
        if self._warm_session_id:
            run.session_id = self._warm_session_id
        else:
            await self._write_json(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": str(task.cwd), "moduleId": task.module_id},
                },
            )
            resp = await self._read_until_response_id(run, expected_id=2)
            result = resp.get("result")
            if isinstance(result, Mapping) and isinstance(result.get("sessionId"), str):
                run.session_id = str(result["sessionId"])
            else:
                run.session_id = f"sess-{uuid.uuid4().hex[:8]}"

        # 3. session/prompt
        await self._write_json(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": run.session_id, "prompt": task.prompt_text},
            },
        )
        prompt_resp = await self._read_until_response_id(run, expected_id=3)
        if "error" in prompt_resp:
            run.state = WorkerState.FAILED
            run.detail = f"ACP prompt error: {prompt_resp['error']}"
            return

        result = prompt_resp.get("result")
        if isinstance(result, Mapping):
            self._absorb_usage(run, result)
        run.state = WorkerState.FINISHED
        run.detail = "acp_turn_complete"

    async def _read_until_response_id(
        self,
        run: _AcpRunState,
        *,
        expected_id: int,
    ) -> dict[str, object]:
        proc = run.process
        stdout = proc.stdout
        if stdout is None:
            return {"error": "stdout unavailable"}
        tool_calls = run.usage.tool_calls
        denied_calls = run.usage.denied_tool_calls

        while True:
            raw = await stdout.readline()
            if not raw:
                return {"error": "EOF before JSON-RPC response"}
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                run.output_lines.append(line)
                continue
            if not isinstance(msg, dict):
                continue

            # Server-to-client request: live session/request_permission!
            if "method" in msg and "id" in msg:
                method = str(msg.get("method") or "")
                req_id = msg["id"]
                raw_params = msg.get("params")
                params_map: Mapping[str, object] = (
                    raw_params if isinstance(raw_params, Mapping) else {}
                )
                if method == "session/request_permission":
                    tool_calls += 1
                    inner_method = str(params_map.get("tool") or params_map.get("method") or "")
                    raw_args = params_map.get("arguments")
                    inner_params: Mapping[str, object] = (
                        raw_args if isinstance(raw_args, Mapping) else params_map
                    )
                    if tool_calls > self._policy.max_tool_calls:
                        allowed, reason = False, "max_tool_calls budget exceeded"
                    else:
                        allowed, reason = evaluate_acp_permission(
                            inner_method, inner_params, self._policy
                        )
                    if not allowed:
                        denied_calls += 1
                    run.permission_log.append(
                        {"method": inner_method, "allowed": allowed, "reason": reason}
                    )
                    run.usage = run.usage.model_copy(
                        update={"tool_calls": tool_calls, "denied_tool_calls": denied_calls}
                    )
                    await self._write_json(
                        proc,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"allowed": allowed, "reason": reason},
                        },
                    )
                continue

            # Notification (session/update or turn/complete)
            if "method" in msg and "id" not in msg:
                params = msg.get("params")
                if isinstance(params, Mapping):
                    text = params.get("text")
                    if isinstance(text, str) and text:
                        run.output_lines.append(text)
                    self._absorb_usage(run, params)
                continue

            # Response matching expected_id
            if msg.get("id") == expected_id:
                return msg

    def _absorb_usage(self, run: _AcpRunState, payload: Mapping[str, object]) -> None:
        usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else payload
        if not isinstance(usage, Mapping):
            return
        updates: dict[str, int] = {}
        for key, target in (
            ("tokens_in", "tokens_in"),
            ("input_tokens", "tokens_in"),
            ("tokens_out", "tokens_out"),
            ("output_tokens", "tokens_out"),
            ("tokens_cache_read", "tokens_cache_read"),
            ("cache_read_input_tokens", "tokens_cache_read"),
            ("tokens_cache_write", "tokens_cache_write"),
            ("cache_creation_input_tokens", "tokens_cache_write"),
        ):
            val = usage.get(key)
            if isinstance(val, int) and val >= 0:
                updates[target] = val
        if updates:
            run.usage = run.usage.model_copy(update=updates)

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        run = self._runs.get(handle.handle_id)
        if run is None:
            return WorkerPoll(
                state=WorkerState.UNKNOWN,
                failure_class=FailureClass.INFRA,
                detail="unknown handle",
                exit_code=None,
                output_tail="",
            )
        return WorkerPoll(
            state=run.state,
            failure_class=run.failure_class,
            detail=run.detail,
            exit_code=run.exit_code,
            output_tail="\n".join(run.output_lines[-20:]),
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        run = self._runs.get(handle.handle_id)
        if run is None:
            return
        await self._send_cancel(run)
        if not run.task_future.done():
            run.task_future.cancel()
        if run.job is not None:
            with contextlib.suppress(Exception):
                run.job.terminate()
                run.job.close()
        with contextlib.suppress(Exception):
            run.process.terminate()
        run.state = WorkerState.FAILED
        run.failure_class = FailureClass.INFRA
        run.detail = "canceled"
