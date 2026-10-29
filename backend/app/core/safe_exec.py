"""Safe process execution with bounded output, timeouts, and JobObject management."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess  # nosec B404
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Final

from app.core.errors import ExecError, ValidationFailure
from app.core.winapi import JobObject

DEFAULT_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
)


@dataclass(frozen=True, slots=True)
class ExecResult:
    args: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    truncated: bool
    duration_s: float


def truncate_head_tail(text: str, max_bytes: int) -> tuple[str, bool]:
    if max_bytes < 64:
        raise ValidationFailure(f"max_bytes must be >= 64, got {max_bytes}")

    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return (text, False)

    half = max_bytes // 2
    head_bytes = encoded[:half]
    tail_bytes = encoded[-half:]
    dropped_bytes = len(encoded) - (len(head_bytes) + len(tail_bytes))

    head_str = head_bytes.decode("utf-8", errors="ignore")
    tail_str = tail_bytes.decode("utf-8", errors="ignore")
    marker = f"\n...[truncated {dropped_bytes} bytes]...\n"
    return (f"{head_str}{marker}{tail_str}", True)


def build_env(allowlist: Iterable[str], extra: Mapping[str, str] | None = None) -> dict[str, str]:
    allow_set = {name.upper() for name in allowlist}
    env = {k: v for k, v in os.environ.items() if k.upper() in allow_set}

    if extra:
        for k, v in extra.items():
            if not k or "=" in k or "\x00" in k:
                raise ValidationFailure(f"Invalid environment variable key: {k!r}")
            if "\x00" in v:
                raise ValidationFailure(f"Invalid environment variable value for {k!r}")
            env[k] = v

    return env


class _BoundedCapture:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(max_bytes, 64)
        self.half = self.max_bytes // 2
        self.total_bytes = 0
        self.buffer = bytearray()
        self.tail = bytearray()
        self.truncated = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_bytes += len(chunk)
        if not self.truncated:
            self.buffer.extend(chunk)
            if len(self.buffer) > self.max_bytes:
                self.truncated = True
                self.tail = bytearray(self.buffer[-self.half:])
                del self.buffer[self.half:]
        else:
            self.tail.extend(chunk)
            if len(self.tail) > self.half:
                del self.tail[: len(self.tail) - self.half]

    def result(self) -> tuple[str, bool]:
        if not self.truncated:
            return (self.buffer.decode("utf-8", errors="replace"), False)
        dropped = self.total_bytes - (len(self.buffer) + len(self.tail))
        marker = f"\n...[truncated {dropped} bytes]...\n"
        head_str = self.buffer.decode("utf-8", errors="replace")
        tail_str = self.tail.decode("utf-8", errors="replace")
        return (f"{head_str}{marker}{tail_str}", True)


def safe_run(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    env_allowlist: Iterable[str] = DEFAULT_ENV_ALLOWLIST,
    extra_env: Mapping[str, str] | None = None,
    max_output_bytes: int = 1_000_000,
    stdin_text: str | None = None,
) -> ExecResult:
    if not args:
        raise ValidationFailure("args must be non-empty")
    for i, arg in enumerate(args):
        if not isinstance(arg, str):
            raise ValidationFailure(f"args[{i}] must be str, got {type(arg).__name__}")
        if "\x00" in arg:
            raise ValidationFailure(f"args[{i}] contains null byte")
    if timeout_s <= 0:
        raise ValidationFailure(f"timeout_s must be > 0, got {timeout_s}")
    if not cwd.is_dir():
        raise ValidationFailure(f"cwd is not a directory: {cwd}")

    env = build_env(env_allowlist, extra_env)
    exe = shutil.which(args[0], path=env.get("PATH")) or args[0]

    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | getattr(
        subprocess, "CREATE_NO_WINDOW", 0x08000000
    )

    try:
        proc = subprocess.Popen(  # nosec B603
            [exe, *args[1:]],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
    except (FileNotFoundError, OSError) as e:
        raise ExecError(f"Failed to start process: {e}", details={"args0": args[0]}) from e

    job = JobObject(kill_on_close=True)
    try:
        job.assign_pid(proc.pid)
    except ExecError:
        # Short-lived child processes may terminate before assignment, resulting in access denied.
        # Documented risk: a grandchild spawned before assignment can
        # escape within this microsecond window.
        if proc.poll() is None:
            raise

    stdout_capture = _BoundedCapture(max_output_bytes)
    stderr_capture = _BoundedCapture(max_output_bytes)

    def _drain_stream(stream: IO[bytes] | None, capture: _BoundedCapture) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                capture.feed(chunk)
        finally:
            with contextlib.suppress(OSError):
                stream.close()

    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, stdout_capture))
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, stderr_capture))
    t_out.start()
    t_err.start()

    if stdin_text is not None and proc.stdin is not None:
        try:
            with contextlib.suppress(BrokenPipeError, OSError):
                proc.stdin.write(stdin_text.encode("utf-8"))
                proc.stdin.flush()
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()

    timed_out = False
    returncode: int | None = None
    t0 = time.monotonic()
    try:
        returncode = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(ExecError):
            job.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)
        returncode = None
    finally:
        with contextlib.suppress(ExecError):
            job.close()

    t_out.join()
    t_err.join()
    duration_s = time.monotonic() - t0

    stdout_text, stdout_truncated = stdout_capture.result()
    stderr_text, stderr_truncated = stderr_capture.result()
    truncated = stdout_truncated or stderr_truncated

    return ExecResult(
        args=tuple(args),
        returncode=returncode,
        stdout=stdout_text,
        stderr=stderr_text,
        timed_out=timed_out,
        truncated=truncated,
        duration_s=duration_s,
    )


async def safe_run_async(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    env_allowlist: Iterable[str] = DEFAULT_ENV_ALLOWLIST,
    extra_env: Mapping[str, str] | None = None,
    max_output_bytes: int = 1_000_000,
    stdin_text: str | None = None,
) -> ExecResult:
    return await asyncio.to_thread(
        safe_run,
        args,
        cwd=cwd,
        timeout_s=timeout_s,
        env_allowlist=env_allowlist,
        extra_env=extra_env,
        max_output_bytes=max_output_bytes,
        stdin_text=stdin_text,
    )
