"""Managed process lifecycle: Windows Job Object containment, streaming drainage, and tail redaction."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess  # nosec B404
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import IO

from app.core.errors import ExecError, ValidationFailure
from app.core.redactor import get_redactor
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, build_env
from app.core.winapi import JobObject


class BoundedTail:
    """Thread-safe buffer retaining the trailing max_bytes of byte stream and redacting output."""

    def __init__(self, max_bytes: int = 64_000) -> None:
        if max_bytes <= 0:
            raise ValidationFailure(f"max_bytes must be > 0, got {max_bytes}")
        self._max_bytes: int = max_bytes
        self._buffer: bytearray = bytearray()
        self._lock: threading.Lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        """Feed bytes into buffer, retaining only the trailing max_bytes."""
        if not chunk:
            return
        with self._lock:
            self._buffer.extend(chunk)
            if len(self._buffer) > self._max_bytes:
                del self._buffer[: len(self._buffer) - self._max_bytes]

    def text(self) -> str:
        """Decode buffer as UTF-8 with errors='replace' and redact registered secrets."""
        with self._lock:
            raw_text = self._buffer.decode("utf-8", errors="replace")
        return get_redactor().redact(raw_text)


class ManagedProcess:
    """Manages an external process lifecycle wrapped in a Windows Job Object with output capture."""

    def __init__(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        env_allowlist: Iterable[str] = DEFAULT_ENV_ALLOWLIST,
        extra_env: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
        max_output_bytes: int = 64_000,
    ) -> None:
        if not args:
            raise ValidationFailure("args must be non-empty")
        for i, arg in enumerate(args):
            if not isinstance(arg, str):
                raise ValidationFailure(f"args[{i}] must be str, got {type(arg).__name__}")
            if "\x00" in arg:
                raise ValidationFailure(f"args[{i}] contains null byte")
        if not cwd.is_dir():
            raise ValidationFailure(f"cwd is not a directory: {cwd}")

        self._args: tuple[str, ...] = tuple(args)
        self._cwd: Path = cwd
        self._stdin_text: str | None = stdin_text
        self._env: dict[str, str] = build_env(env_allowlist, extra_env)

        exe = shutil.which(self._args[0], path=self._env.get("PATH")) or self._args[0]
        self._cmd: list[str] = [exe, *self._args[1:]]

        self._stdout_tail: BoundedTail = BoundedTail(max_bytes=max_output_bytes)
        self._stderr_tail: BoundedTail = BoundedTail(max_bytes=max_output_bytes)

        self._proc: subprocess.Popen[bytes] | None = None
        self._job: JobObject | None = None
        self._thread_out: threading.Thread | None = None
        self._thread_err: threading.Thread | None = None
        self._terminated: bool = False
        self._closed: bool = False
        self._lock: threading.Lock = threading.Lock()

    @property
    def pid(self) -> int | None:
        """Return operating system process ID, or None if not started."""
        return self._proc.pid if self._proc is not None else None

    @property
    def is_running(self) -> bool:
        """Return True if process has been started and has not yet exited."""
        return self._proc is not None and self._proc.poll() is None

    def stdout_tail(self) -> str:
        """Return redacted captured stdout tail."""
        return self._stdout_tail.text()

    def stderr_tail(self) -> str:
        """Return redacted captured stderr tail."""
        return self._stderr_tail.text()

    def start(self) -> int:
        """Start subprocess, assign to JobObject, and begin stream drainage."""
        with self._lock:
            if self._proc is not None:
                raise ExecError("Process already started")

            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0x08000000
            )

            try:
                self._proc = subprocess.Popen(  # nosec B404,B603
                    self._cmd,
                    cwd=self._cwd,
                    env=self._env,
                    stdin=subprocess.PIPE if self._stdin_text is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    shell=False,
                    creationflags=creationflags,
                )
            except (FileNotFoundError, OSError) as err:
                raise ExecError(
                    f"Failed to start process: {err}",
                    details={"args0": self._args[0]},
                ) from err

            proc_id = self._proc.pid
            self._job = JobObject(kill_on_close=True)
            try:
                self._job.assign_pid(proc_id)
            except ExecError:
                # Short-lived child may have already exited on Windows
                if self._proc.poll() is None:
                    raise

            def _drain(stream: IO[bytes] | None, tail: BoundedTail) -> None:
                if stream is None:
                    return
                read_fn = getattr(stream, "read1", stream.read)
                try:
                    while True:
                        chunk = read_fn(4096)
                        if not chunk:
                            break
                        tail.feed(chunk)
                finally:
                    with contextlib.suppress(OSError):
                        stream.close()
                    if self._proc is not None:
                        with contextlib.suppress(Exception):
                            self._proc.wait(timeout=0.2)

            th_name_out = f"managed-process-stdout-{proc_id}"
            th_name_err = f"managed-process-stderr-{proc_id}"
            self._thread_out = threading.Thread(
                target=_drain,
                args=(self._proc.stdout, self._stdout_tail),
                name=th_name_out,
                daemon=True,
            )
            self._thread_err = threading.Thread(
                target=_drain,
                args=(self._proc.stderr, self._stderr_tail),
                name=th_name_err,
                daemon=True,
            )
            self._thread_out.start()
            self._thread_err.start()

            if self._stdin_text is not None and self._proc.stdin is not None:
                try:
                    with contextlib.suppress(BrokenPipeError, OSError):
                        self._proc.stdin.write(self._stdin_text.encode("utf-8"))
                        self._proc.stdin.flush()
                finally:
                    with contextlib.suppress(OSError):
                        self._proc.stdin.close()

            return proc_id

    def poll(self) -> int | None:
        """Return exit code if terminated, None if still running or not started."""
        if self._proc is None:
            return None
        return self._proc.poll()

    async def wait(self, timeout_s: float) -> int | None:
        """Poll every 50 ms without blocking the event loop; return None on timeout."""
        if self._proc is None:
            return None
        if timeout_s <= 0:
            return self.poll()

        deadline = time.monotonic() + timeout_s
        while True:
            code = self.poll()
            if code is not None:
                return code
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sleep_duration = min(0.05, remaining)
            await asyncio.sleep(sleep_duration)

    def terminate(self) -> None:
        """Terminate the entire process tree via JobObject and wait up to 5s; idempotent."""
        with self._lock:
            if self._terminated:
                return
            self._terminated = True

            if self._job is not None:
                with contextlib.suppress(ExecError, OSError):
                    self._job.terminate()

            if self._proc is not None:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    self._proc.wait(timeout=5.0)

    def close(self) -> None:
        """Terminate process, close JobObject, and join drainage threads; idempotent."""
        with self._lock:
            if self._closed:
                return
            self._closed = True

        self.terminate()

        with self._lock:
            if self._job is not None:
                with contextlib.suppress(ExecError, OSError):
                    self._job.close()
                self._job = None

            t_out = self._thread_out
            t_err = self._thread_err

        if t_out is not None and t_out.is_alive():
            t_out.join(timeout=2.0)
        if t_err is not None and t_err.is_alive():
            t_err.join(timeout=2.0)

    def __enter__(self) -> ManagedProcess:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> ManagedProcess:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()
