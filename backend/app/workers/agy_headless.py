"""Antigravity CLI headless worker adapter, facts configuration loader, and stream parser."""

from __future__ import annotations

import contextlib
import json
import shutil
import threading
import tomllib
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from app.core.enums import FailureClass
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run
from app.core.types import ProbeResult
from app.llm.providers.antigravity_cli import resolve_agy_binary
from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerAdapter,
    WorkerPoll,
    WorkerState,
    classify_text,
    write_task_file,
)
from app.workers.process import ManagedProcess


@dataclass(frozen=True, slots=True)
class AgyFacts:
    source: str
    reviewed: bool
    executable: tuple[str, ...]
    print_flag: str
    json_flag: str
    stream_flag: str
    prompt_via: str
    model_flag: str
    cwd_mode: str
    needs_tty: bool | str
    quota_patterns: tuple[str, ...]
    auth_patterns: tuple[str, ...]
    type_key: str
    final_types: tuple[str, ...]
    error_types: tuple[str, ...]
    text_key: str
    missing: tuple[str, ...]
    mode_flags: tuple[str, ...] = ()
    permission_flag: str = ""


def load_agy_facts(path: Path | None = None) -> AgyFacts:
    """Load agy CLI configuration facts from TOML file, recording missing required keys."""
    target_path = path if path is not None else Path(__file__).parent / "agy_cli_facts.toml"
    with target_path.open("rb") as f:
        data = tomllib.load(f)

    meta = data.get("meta", {})
    source = str(meta.get("source", ""))
    reviewed = bool(meta.get("reviewed", False))

    cli = data.get("cli", {})
    raw_exe = cli.get("executable", [])
    executable = tuple(str(x) for x in raw_exe) if isinstance(raw_exe, list) else ()
    print_flag = str(cli.get("print_flag", ""))
    json_flag = str(cli.get("json_flag", ""))
    stream_flag = str(cli.get("stream_flag", ""))
    prompt_via = str(cli.get("prompt_via", ""))
    model_flag = str(cli.get("model_flag", ""))
    cwd_mode = str(cli.get("cwd_mode", ""))
    raw_needs_tty = cli.get("needs_tty", "")
    needs_tty: bool | str = raw_needs_tty if isinstance(raw_needs_tty, bool) else str(raw_needs_tty)
    raw_mode_flags = cli.get("mode_flags", [])
    mode_flags = tuple(str(x) for x in raw_mode_flags) if isinstance(raw_mode_flags, list) else ()
    permission_flag = str(cli.get("permission_flag", ""))

    patterns = data.get("patterns", {})
    raw_quota = patterns.get("quota", [])
    quota_patterns = tuple(str(x) for x in raw_quota) if isinstance(raw_quota, list) else ()
    raw_auth = patterns.get("auth", [])
    auth_patterns = tuple(str(x) for x in raw_auth) if isinstance(raw_auth, list) else ()

    stream = data.get("stream", {})
    type_key = str(stream.get("type_key", ""))
    raw_final = stream.get("final_types", [])
    final_types = tuple(str(x) for x in raw_final) if isinstance(raw_final, list) else ()
    raw_error = stream.get("error_types", [])
    error_types = tuple(str(x) for x in raw_error) if isinstance(raw_error, list) else ()
    text_key = str(stream.get("text_key", ""))

    missing_keys: list[str] = []
    if not executable:
        missing_keys.append("executable")
    if not print_flag:
        missing_keys.append("print_flag")
    if prompt_via not in ("arg", "stdin", "file"):
        missing_keys.append("prompt_via")
    if cwd_mode not in ("process_cwd", "flag"):
        missing_keys.append("cwd_mode")
    if not type_key:
        missing_keys.append("type_key")
    if not final_types:
        missing_keys.append("final_types")

    return AgyFacts(
        source=source,
        reviewed=reviewed,
        executable=executable,
        print_flag=print_flag,
        json_flag=json_flag,
        stream_flag=stream_flag,
        prompt_via=prompt_via,
        model_flag=model_flag,
        cwd_mode=cwd_mode,
        needs_tty=needs_tty,
        quota_patterns=quota_patterns,
        auth_patterns=auth_patterns,
        type_key=type_key,
        final_types=final_types,
        error_types=error_types,
        text_key=text_key,
        missing=tuple(missing_keys),
        mode_flags=mode_flags,
        permission_flag=permission_flag,
    )


class AgyHeadlessAdapter(WorkerAdapter):
    """Worker adapter for executing tasks via the headless Antigravity CLI."""

    name: Final[str] = "agy_headless"

    def __init__(
        self,
        *,
        facts: AgyFacts,
        model: str | None = None,
        dangerously_skip_permissions: bool = False,
        runner_factory: Callable[..., ManagedProcess] = ManagedProcess,
        env_allowlist: Iterable[str] = DEFAULT_ENV_ALLOWLIST,
    ) -> None:
        self._facts: Final[AgyFacts] = facts
        self._model: Final[str | None] = model
        self._dangerously_skip_permissions: Final[bool] = dangerously_skip_permissions
        self._runner_factory: Final[Callable[..., ManagedProcess]] = runner_factory
        self._env_allowlist: Final[tuple[str, ...]] = tuple(env_allowlist)
        self._handles: dict[str, ManagedProcess] = {}
        self._lock: threading.Lock = threading.Lock()

    def _resolve_executable(self) -> list[str]:
        exe_list = [part for part in self._facts.executable if part]
        if (
            len(exe_list) == 1
            and Path(exe_list[0]).stem.lower() in ("agy", "antigravity")
            and shutil.which(exe_list[0]) is None
        ):
            resolved = resolve_agy_binary(exe_list)
            if resolved is not None:
                return [resolved]
        return exe_list

    def probe(self) -> ProbeResult:
        """Probe agy CLI readiness, checking for missing facts, TTY requirements, and version."""
        if self._facts.missing:
            keys_str = ", ".join(self._facts.missing)
            return ProbeResult(
                name=self.name,
                ok=False,
                detail=f"missing required facts: {keys_str}",
            )

        if self._facts.needs_tty is True:
            return ProbeResult(
                name=self.name,
                ok=False,
                detail="UNVERIFIED: ConPTY not implemented",
            )

        cmd = [*self._resolve_executable(), "--version"]
        try:
            res = safe_run(cmd, cwd=Path.cwd(), timeout_s=15.0, env_allowlist=self._env_allowlist)
            if res.returncode != 0 or res.timed_out:
                detail_err = res.stderr.strip() or res.stdout.strip()
                return ProbeResult(
                    name=self.name,
                    ok=False,
                    detail=f"version check failed (exit {res.returncode}): {detail_err}".strip(),
                )
            ver = (res.stdout.strip() or res.stderr.strip() or "ok").splitlines()[0]
            return ProbeResult(name=self.name, ok=True, detail=ver, version=ver)
        except Exception as err:
            return ProbeResult(
                name=self.name,
                ok=False,
                detail=f"cannot execute agy binary: {err}",
            )

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        """Serialize task prompt and dispatch headless agy process inside task.cwd."""
        write_task_file(task)

        try:
            rel_prompt = task.prompt_path.relative_to(task.cwd).as_posix()
        except ValueError:
            rel_prompt = str(task.prompt_path)

        short_instruction = f"Read the file {rel_prompt} and execute it exactly."

        argv: list[str] = self._resolve_executable()
        stdin_text: str | None = None

        if self._facts.print_flag:
            argv.append(self._facts.print_flag)

        if self._facts.prompt_via == "arg":
            argv.append(short_instruction)
        elif self._facts.prompt_via == "stdin":
            stdin_text = short_instruction
        elif self._facts.prompt_via == "file":
            argv.append(rel_prompt)

        if self._facts.json_flag:
            argv.append(self._facts.json_flag)
        if self._facts.stream_flag:
            argv.append(self._facts.stream_flag)

        argv.extend(flag for flag in self._facts.mode_flags if flag)
        if self._dangerously_skip_permissions and self._facts.permission_flag:
            argv.append(self._facts.permission_flag)

        effective_model = (
            task.model.strip()
            if task.model and task.model.strip()
            else self._model
        )
        if effective_model and self._facts.model_flag:
            argv.append(self._facts.model_flag)
            argv.append(effective_model)

        handle_id = f"agy_{uuid.uuid4().hex[:12]}"
        proc = self._runner_factory(
            argv,
            cwd=task.cwd,
            env_allowlist=self._env_allowlist,
            stdin_text=stdin_text,
        )
        pid = proc.start()

        with self._lock:
            self._handles[handle_id] = proc

        return DispatchHandle(
            handle_id=handle_id,
            adapter=self.name,
            started_at=datetime.now(UTC),
            pid=pid,
            extra={"prompt_path": str(task.prompt_path), "argv": " ".join(argv)},
        )

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        """Poll running agy process, classifying completion, final events, or failures."""
        with self._lock:
            proc = self._handles.get(handle.handle_id)

        if proc is None:
            return WorkerPoll(
                state=WorkerState.UNKNOWN,
                failure_class=None,
                detail="unknown handle",
                exit_code=None,
                output_tail="",
            )

        if proc.is_running:
            out = proc.stdout_tail()
            last_event_detail = ""
            for line in reversed(out.splitlines()):
                line_str = line.strip()
                if not line_str:
                    continue
                data: object = None
                with contextlib.suppress(json.JSONDecodeError, ValueError):
                    data = json.loads(line_str)
                if isinstance(data, dict):
                    last_event_detail = json.dumps(data)
                    break

            return WorkerPoll(
                state=WorkerState.RUNNING,
                failure_class=None,
                detail=last_event_detail or "process running",
                exit_code=None,
                output_tail=out,
            )

        exit_code = proc.poll()
        out_tail = proc.stdout_tail()
        err_tail = proc.stderr_tail()

        parsed_events: list[dict[str, object]] = []
        for line in out_tail.splitlines():
            line_str = line.strip()
            if not line_str:
                continue
            item_data: object = None
            with contextlib.suppress(json.JSONDecodeError, ValueError):
                item_data = json.loads(line_str)
            if isinstance(item_data, dict):
                parsed_events.append(item_data)

        non_success_finals = [
            evt
            for evt in parsed_events
            if str(evt.get(self._facts.type_key, "")).strip() in self._facts.final_types
            and str(evt.get("status") or "").strip().upper()
            not in ("", "SUCCESS", "OK", "COMPLETED")
        ]
        has_error_event = bool(non_success_finals) or any(
            str(evt.get(self._facts.type_key, "")) in self._facts.error_types
            for evt in parsed_events
        )

        if (exit_code is not None and exit_code != 0) or has_error_event:
            combined = f"{out_tail}\n{err_tail}"
            fc = classify_text(
                combined,
                quota_patterns=self._facts.quota_patterns,
                auth_patterns=self._facts.auth_patterns,
            )
            failure_class = (
                FailureClass.QUOTA if fc == FailureClass.QUOTA else FailureClass.INFRA
            )
            detail = (
                f"Process failed (exit {exit_code}, status={non_success_finals[-1].get('status')})"
                if non_success_finals
                else f"Process failed (exit {exit_code})"
            )
            return WorkerPoll(
                state=WorkerState.FAILED,
                failure_class=failure_class,
                detail=detail,
                exit_code=exit_code,
                output_tail=out_tail or err_tail,
            )

        has_final_event = any(
            str(evt.get(self._facts.type_key, "")) in self._facts.final_types
            for evt in parsed_events
        )
        if has_final_event:
            return WorkerPoll(
                state=WorkerState.FINISHED,
                failure_class=None,
                detail="process finished with final event",
                exit_code=0,
                output_tail=out_tail,
            )

        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="no final event; relying on commit/handoff signals",
            exit_code=0,
            output_tail=out_tail,
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        """Cancel and terminate running agy process, removing it from active handles."""
        with self._lock:
            proc = self._handles.pop(handle.handle_id, None)
        if proc is not None:
            proc.close()
