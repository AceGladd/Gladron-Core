"""Generic CLI worker adapter driven by a declarative manifest configuration."""

from __future__ import annotations

import asyncio
import math
import shutil
import threading
import tomllib
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from app.core.enums import FailureClass
from app.core.errors import ValidationFailure
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, safe_run
from app.core.types import ProbeResult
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

FORBIDDEN_SHELLS: Final[frozenset[str]] = frozenset(
    {"cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "sh", "bash"}
)


def _assert_not_shell_executable(exe: str, *, field_name: str = "command[0]") -> str:
    clean = exe.strip()
    if not clean:
        raise ValidationFailure(f"manifest {field_name} must be non-empty")
    if "\x00" in clean or "\r" in clean or "\n" in clean:
        raise ValidationFailure(f"manifest {field_name} contains invalid control characters")
    exe_name = Path(clean).name.lower()
    exe_stem = Path(clean).stem.lower()
    if exe_name in FORBIDDEN_SHELLS or exe_stem in FORBIDDEN_SHELLS or clean.lower() in FORBIDDEN_SHELLS:
        raise ValidationFailure(f"shell executable not permitted as {field_name}: {clean}")
    return clean


@dataclass(frozen=True, slots=True)
class CliManifest:
    """Declarative CLI adapter configuration specification."""

    name: str
    command: tuple[str, ...]
    prompt_via: Literal["arg", "stdin", "file"]
    cwd_mode: Literal["process_cwd"]
    quota_patterns: tuple[str, ...]
    auth_patterns: tuple[str, ...]
    version_args: tuple[str, ...]
    timeout_s: float
    display_name: str | None = None
    default_model: str = ""
    compatible_providers: tuple[str, ...] = ()
    docs_url: str = ""
    env_var_name: str = ""
    requires_api_key: bool = False
    auth_mode: str = "cli_manifest"
    model_flag: str = ""


def parse_manifest_mapping(data: Mapping[str, object]) -> CliManifest:
    """Validate and construct a CliManifest from a parsed dictionary mapping."""

    def _get(key: str, default: object = None) -> object:
        if key in data:
            return data[key]
        for section in ("manifest", "cli"):
            sub = data.get(section)
            if isinstance(sub, Mapping) and key in sub:
                return sub[key]
        return default

    name_raw = _get("name")
    if not isinstance(name_raw, str) or not name_raw.strip():
        raise ValidationFailure("manifest missing valid name")
    name = name_raw.strip()

    command_raw = _get("command")
    if not isinstance(command_raw, (list, tuple)) or not command_raw:
        raise ValidationFailure("manifest command must be a non-empty list of strings")
    command = tuple(str(x) for x in command_raw)
    if not command:
        raise ValidationFailure("manifest command cannot be empty")
    for idx, arg in enumerate(command):
        if "\x00" in arg or "\r" in arg or "\n" in arg:
            raise ValidationFailure(f"manifest command[{idx}] contains invalid control characters")
    _assert_not_shell_executable(command[0], field_name="command[0]")

    prompt_via_raw = _get("prompt_via", "file")
    if prompt_via_raw not in ("arg", "stdin", "file"):
        raise ValidationFailure(f"invalid prompt_via: {prompt_via_raw!r}")
    prompt_via: Literal["arg", "stdin", "file"] = prompt_via_raw

    cwd_mode_raw = _get("cwd_mode", "process_cwd")
    if cwd_mode_raw != "process_cwd":
        raise ValidationFailure(f"unsupported cwd_mode: {cwd_mode_raw!r}")
    cwd_mode: Literal["process_cwd"] = "process_cwd"

    quota_raw = _get("quota_patterns", [])
    quota_patterns = (
        tuple(str(x) for x in quota_raw if str(x).strip())
        if isinstance(quota_raw, (list, tuple))
        else ()
    )

    auth_raw = _get("auth_patterns", [])
    auth_patterns = (
        tuple(str(x) for x in auth_raw if str(x).strip())
        if isinstance(auth_raw, (list, tuple))
        else ()
    )

    ver_raw = _get("version_args")
    if isinstance(ver_raw, (list, tuple)) and ver_raw:
        version_args = tuple(str(x) for x in ver_raw)
        for idx, arg in enumerate(version_args):
            if "\x00" in arg or "\r" in arg or "\n" in arg:
                raise ValidationFailure(
                    f"manifest version_args[{idx}] contains invalid control characters"
                )
        _assert_not_shell_executable(version_args[0], field_name="version_args[0]")
    else:
        version_args = (command[0], "--version")

    timeout_raw = _get("timeout_s", 60.0)
    try:
        timeout_s = float(timeout_raw)  # type: ignore[arg-type]  # validated immediately below
    except (TypeError, ValueError) as exc:
        raise ValidationFailure(f"invalid timeout_s: {timeout_raw!r}") from exc

    if not math.isfinite(timeout_s) or timeout_s <= 0 or timeout_s > 3600.0:
        raise ValidationFailure(f"timeout_s must be positive, got {timeout_s}")

    display_raw = _get("display_name")
    display_name = (
        display_raw.strip() if isinstance(display_raw, str) and display_raw.strip() else None
    )
    default_model_raw = _get("default_model", "")
    default_model = default_model_raw.strip() if isinstance(default_model_raw, str) else ""

    compat_raw = _get("compatible_providers", [])
    compatible_providers = (
        tuple(str(x).strip() for x in compat_raw if str(x).strip())
        if isinstance(compat_raw, (list, tuple))
        else ()
    )
    docs_raw = _get("docs_url", "")
    docs_url = docs_raw.strip() if isinstance(docs_raw, str) else ""
    env_raw = _get("env_var_name", "")
    env_var_name = env_raw.strip() if isinstance(env_raw, str) else ""
    req_key_raw = _get("requires_api_key", False)
    requires_api_key = bool(req_key_raw) if isinstance(req_key_raw, bool) else False
    auth_mode_raw = _get("auth_mode", "api_key" if requires_api_key else "cli_manifest")
    auth_mode = (
        auth_mode_raw.strip()
        if isinstance(auth_mode_raw, str) and auth_mode_raw.strip()
        else "cli_manifest"
    )
    model_flag_raw = _get("model_flag", "")
    model_flag = model_flag_raw.strip() if isinstance(model_flag_raw, str) else ""
    if "\x00" in model_flag or "\r" in model_flag or "\n" in model_flag:
        raise ValidationFailure("manifest model_flag contains invalid control characters")

    return CliManifest(
        name=name,
        command=command,
        prompt_via=prompt_via,
        cwd_mode=cwd_mode,
        quota_patterns=quota_patterns,
        auth_patterns=auth_patterns,
        version_args=version_args,
        timeout_s=timeout_s,
        display_name=display_name,
        default_model=default_model,
        compatible_providers=compatible_providers,
        docs_url=docs_url,
        env_var_name=env_var_name,
        requires_api_key=requires_api_key,
        auth_mode=auth_mode,
        model_flag=model_flag,
    )


def load_manifest(path: Path) -> CliManifest:
    """Load and validate CLI manifest configuration from TOML file."""
    if not path.is_file():
        raise ValidationFailure(f"manifest file not found: {path}")

    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except Exception as exc:
        raise ValidationFailure(f"failed to parse manifest TOML {path}: {exc}") from exc

    if not isinstance(data, Mapping):
        raise ValidationFailure(f"manifest root must be a table: {path}")
    return parse_manifest_mapping(data)


def _resolve_cli_executable(executable: str) -> str:
    """Resolve CLI executable safely on Windows, preferring .exe/.cmd over .ps1 shims."""
    found = shutil.which(executable)
    if found is None:
        return executable
    found_path = Path(found)
    if found_path.suffix.lower() == ".ps1":
        for ext in (".exe", ".cmd", ".bat"):
            sibling = found_path.with_suffix(ext)
            if sibling.is_file():
                return str(sibling)
    return str(found_path)


class GenericCliAdapter(WorkerAdapter):
    """Worker adapter driven entirely by a declarative CliManifest configuration."""

    def __init__(
        self,
        manifest: CliManifest,
        *,
        runner_factory: Callable[..., ManagedProcess] = ManagedProcess,
        env_allowlist: Iterable[str] = DEFAULT_ENV_ALLOWLIST,
    ) -> None:
        self._manifest: Final[CliManifest] = manifest
        self.name: Final[str] = manifest.name
        self._runner_factory: Final[Callable[..., ManagedProcess]] = runner_factory
        self._env_allowlist: Final[tuple[str, ...]] = tuple(env_allowlist)
        self._handles: dict[str, ManagedProcess] = {}
        self._lock: threading.Lock = threading.Lock()

    def probe(self) -> ProbeResult:
        """Probe executable readiness by running configured version_args."""
        cmd = list(self._manifest.version_args)
        if not cmd:
            return ProbeResult(name=self.name, ok=False, detail="empty version_args")
        cmd[0] = _resolve_cli_executable(cmd[0])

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
                detail=f"cannot execute version check: {err}",
            )

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        """Serialize task prompt and dispatch managed child process with substituted command."""
        await asyncio.to_thread(write_task_file, task)

        try:
            rel_prompt = task.prompt_path.relative_to(task.cwd).as_posix()
        except ValueError:
            rel_prompt = str(task.prompt_path)

        instruction = f"Read the file {rel_prompt} and execute it exactly."

        has_prompt_file = any("{prompt_file}" in arg for arg in self._manifest.command)
        has_instruction = any(
            ("{instruction}" in arg or "{prompt}" in arg) for arg in self._manifest.command
        )
        has_model_placeholder = any("{model}" in arg for arg in self._manifest.command)

        model_value = (task.model or self._manifest.default_model or "").strip()
        argv: list[str] = [
            arg.replace("{prompt_file}", rel_prompt)
            .replace("{instruction}", instruction)
            .replace("{prompt}", instruction)
            .replace("{cwd}", str(task.cwd))
            .replace("{model}", model_value)
            for arg in self._manifest.command
        ]
        if argv:
            argv[0] = _resolve_cli_executable(argv[0])

        if self._manifest.model_flag and model_value and not has_model_placeholder:
            argv.extend([self._manifest.model_flag, model_value])

        stdin_text: str | None = None
        if self._manifest.prompt_via == "stdin":
            stdin_text = instruction
        elif self._manifest.prompt_via == "arg" and not (has_instruction or has_prompt_file):
            argv.append(instruction)
        elif self._manifest.prompt_via == "file" and not (has_instruction or has_prompt_file):
            argv.append(rel_prompt)

        handle_id = f"gen_{uuid.uuid4().hex[:12]}"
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
        """Poll child process, classifying success, errors, or quota/auth failures."""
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
            return WorkerPoll(
                state=WorkerState.RUNNING,
                failure_class=None,
                detail="process running",
                exit_code=None,
                output_tail=out,
            )

        exit_code = proc.poll()
        out_tail = proc.stdout_tail()
        err_tail = proc.stderr_tail()
        combined = f"{out_tail}\n{err_tail}"

        fc = classify_text(
            combined,
            quota_patterns=self._manifest.quota_patterns,
            auth_patterns=self._manifest.auth_patterns,
        )

        if (exit_code is not None and exit_code != 0) or fc is not None:
            failure_class = fc if fc is not None else FailureClass.INFRA
            tail_text = (out_tail or err_tail)[-8000:]
            return WorkerPoll(
                state=WorkerState.FAILED,
                failure_class=failure_class,
                detail=f"Process failed (exit {exit_code})",
                exit_code=exit_code,
                output_tail=tail_text,
            )

        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="process finished successfully",
            exit_code=0,
            output_tail=out_tail[-8000:],
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        """Cancel and terminate running worker child process."""
        with self._lock:
            proc = self._handles.pop(handle.handle_id, None)
        if proc is not None:
            proc.close()
