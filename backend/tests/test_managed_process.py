"""Tests for ManagedProcess, Windows Job Object containment, streaming drainage, and tail redaction."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app.core.errors import ExecError, ValidationFailure
from app.core.redactor import get_redactor
from app.workers.process import BoundedTail, ManagedProcess


@pytest.mark.asyncio
async def test_stdout_and_stderr_tails_captured(tmp_path: Path) -> None:
    script = "import sys; sys.stdout.write('hello stdout\\n'); sys.stderr.write('hello stderr\\n')"
    mp = ManagedProcess([sys.executable, "-c", script], cwd=tmp_path)
    try:
        pid = mp.start()
        assert pid is not None
        assert mp.is_running or mp.poll() is not None

        code = await mp.wait(timeout_s=5.0)
        assert code == 0
        assert "hello stdout" in mp.stdout_tail()
        assert "hello stderr" in mp.stderr_tail()
    finally:
        mp.close()


def test_bounded_tail_unit() -> None:
    tail = BoundedTail(max_bytes=100)
    tail.feed(b"A" * 500 + b"TAIL_MARKER")
    result = tail.text()
    assert len(result.encode("utf-8")) <= 100
    assert result.endswith("TAIL_MARKER")

    with pytest.raises(ValidationFailure, match="max_bytes must be > 0"):
        BoundedTail(max_bytes=0)


@pytest.mark.asyncio
async def test_tail_keeps_only_last_bytes_large_output(tmp_path: Path) -> None:
    # Child writes 200 KB followed by a specific tail marker
    script = "import sys; sys.stdout.write('X' * 200_000 + 'END_OF_OUTPUT_MARKER')"
    mp = ManagedProcess(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        max_output_bytes=1000,
    )
    try:
        mp.start()
        code = await mp.wait(timeout_s=10.0)
        assert code == 0

        out = mp.stdout_tail()
        assert len(out.encode("utf-8")) <= 1000
        assert "END_OF_OUTPUT_MARKER" in out
    finally:
        mp.close()


@pytest.mark.asyncio
async def test_wait_exit_code_and_timeout_without_blocking_loop(tmp_path: Path) -> None:
    # Child sleeps 2.0 seconds
    script = "import time; time.sleep(2.0)"
    mp = ManagedProcess([sys.executable, "-c", script], cwd=tmp_path)
    try:
        mp.start()

        # Concurrent coroutine incrementing counter every 20ms
        counter = 0

        async def tick() -> None:
            nonlocal counter
            for _ in range(5):
                await asyncio.sleep(0.02)
                counter += 1

        wait_task = asyncio.create_task(mp.wait(0.05))
        tick_task = asyncio.create_task(tick())

        res_code, _ = await asyncio.gather(wait_task, tick_task)

        # wait timed out and returned None
        assert res_code is None
        # concurrent coroutine was not blocked by wait
        assert counter >= 2
    finally:
        mp.close()


@pytest.mark.asyncio
async def test_terminate_kills_hanging_child_and_grandchild(tmp_path: Path) -> None:
    # Child script launches a long-lived grandchild, prints its PID, then hangs
    child_py = tmp_path / "child_runner.py"
    child_py.write_text(
        "import sys, subprocess, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(100)'])\n"
        "sys.stdout.write(f'GRANDCHILD_PID={gc.pid}\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(100)\n",
        encoding="utf-8",
    )

    def is_pid_alive(p: int) -> bool:
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {p}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return f"{p}" in res.stdout

    mp = ManagedProcess([sys.executable, str(child_py)], cwd=tmp_path)
    try:
        child_pid = mp.start()
        assert child_pid is not None

        # Poll stdout until grandchild PID is detected
        grandchild_pid: int | None = None
        for _ in range(50):
            out = mp.stdout_tail()
            if "GRANDCHILD_PID=" in out:
                part = out.split("GRANDCHILD_PID=")[1].split()[0].strip()
                grandchild_pid = int(part)
                break
            await asyncio.sleep(0.05)

        assert grandchild_pid is not None
        assert is_pid_alive(child_pid)
        assert is_pid_alive(grandchild_pid)

        # Terminate should terminate the entire JobObject
        mp.terminate()

        # Verify both child and grandchild process are terminated
        for _ in range(30):
            if not is_pid_alive(child_pid) and not is_pid_alive(grandchild_pid):
                break
            await asyncio.sleep(0.1)

        assert not is_pid_alive(child_pid)
        assert not is_pid_alive(grandchild_pid)
    finally:
        mp.close()


def test_close_is_idempotent(tmp_path: Path) -> None:
    mp = ManagedProcess([sys.executable, "-c", "import sys; sys.exit(0)"], cwd=tmp_path)
    mp.start()
    mp.close()
    # Subsequent calls must not raise
    mp.close()
    mp.close()


def test_double_start_raises(tmp_path: Path) -> None:
    mp = ManagedProcess([sys.executable, "-c", "print('running')"], cwd=tmp_path)
    try:
        mp.start()
        with pytest.raises(ExecError, match="Process already started"):
            mp.start()
    finally:
        mp.close()


@pytest.mark.asyncio
async def test_secrets_in_output_are_redacted(tmp_path: Path) -> None:
    secret_token = "ghp_" + ("Z" * 36)
    get_redactor().register(secret_token)
    try:
        script = f"import sys; sys.stdout.write('Secret is {secret_token}\\n')"
        mp = ManagedProcess([sys.executable, "-c", script], cwd=tmp_path)
        try:
            mp.start()
            code = await mp.wait(timeout_s=5.0)
            assert code == 0
            out = mp.stdout_tail()
            assert secret_token not in out
            assert "[REDACTED]" in out
        finally:
            mp.close()
    finally:
        get_redactor().unregister(secret_token)


@pytest.mark.asyncio
async def test_env_allowlist_hides_secret_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_LEAK_TEST", "my_secret_env_value")

    # Default allowlist does NOT include SECRET_LEAK_TEST
    script = "import os; print('KEY=' + os.environ.get('SECRET_LEAK_TEST', 'NOT_FOUND'))"
    mp1 = ManagedProcess([sys.executable, "-c", script], cwd=tmp_path)
    try:
        mp1.start()
        await mp1.wait(timeout_s=5.0)
        assert "KEY=NOT_FOUND" in mp1.stdout_tail()
    finally:
        mp1.close()

    # Explicitly passed via extra_env is permitted
    mp2 = ManagedProcess(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        extra_env={"SECRET_LEAK_TEST": "explicit_value"},
    )
    try:
        mp2.start()
        await mp2.wait(timeout_s=5.0)
        assert "KEY=explicit_value" in mp2.stdout_tail()
    finally:
        mp2.close()


def test_invalid_args_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationFailure, match="args must be non-empty"):
        ManagedProcess([], cwd=tmp_path)

    with pytest.raises(ValidationFailure, match="must be str"):
        ManagedProcess([123], cwd=tmp_path)  # type: ignore[list-item]  # type check workaround

    with pytest.raises(ValidationFailure, match="contains null byte"):
        ManagedProcess(["echo", "null\x00byte"], cwd=tmp_path)

    with pytest.raises(ValidationFailure, match="cwd is not a directory"):
        ManagedProcess(["echo"], cwd=tmp_path / "missing_dir")


@pytest.mark.asyncio
async def test_child_exiting_with_three_reports_three(tmp_path: Path) -> None:
    mp = ManagedProcess([sys.executable, "-c", "import sys; sys.exit(3)"], cwd=tmp_path)
    try:
        mp.start()
        code = await mp.wait(timeout_s=5.0)
        assert code == 3
        assert mp.poll() == 3
    finally:
        mp.close()


@pytest.mark.asyncio
async def test_threads_are_joined_after_close(tmp_path: Path) -> None:
    mp = ManagedProcess([sys.executable, "-c", "import time; time.sleep(0.5)"], cwd=tmp_path)
    try:
        mp.start()
        active = [t.name for t in threading.enumerate() if t.name.startswith("managed-process-")]
        assert len(active) >= 2
    finally:
        mp.close()

    # After close, all managed-process-* threads must be joined
    leftover = [t.name for t in threading.enumerate() if t.name.startswith("managed-process-")]
    assert leftover == []


def test_context_manager_support(tmp_path: Path) -> None:
    with ManagedProcess([sys.executable, "-c", "print('ctx')"], cwd=tmp_path) as mp:
        mp.start()
        assert mp.is_running or mp.poll() is not None

    assert mp._closed is True
