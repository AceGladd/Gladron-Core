"""Unit tests for safe process execution."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.config import (
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.errors import ExecError, PathEscapeError, ValidationFailure
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import (
    DEFAULT_ENV_ALLOWLIST,
    build_env,
    safe_run,
    safe_run_async,
    truncate_head_tail,
)
from app.core.winapi import JobObject, get_idle_seconds


def test_safe_run_captures_stdout_and_stderr_separately(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "sys.stdout.write('standard output message')\n"
        "sys.stderr.write('standard error message')\n"
    )
    res = safe_run([sys.executable, "-c", code], cwd=tmp_path, timeout_s=10.0)
    assert res.stdout == "standard output message"
    assert res.stderr == "standard error message"
    assert res.returncode == 0
    assert not res.timed_out
    assert not res.truncated
    assert res.duration_s > 0.0


def test_safe_run_non_zero_exit_returns_normally_with_code(tmp_path: Path) -> None:
    code = "import sys; sys.exit(42)"
    res = safe_run([sys.executable, "-c", code], cwd=tmp_path, timeout_s=10.0)
    assert res.returncode == 42
    assert not res.timed_out


def test_safe_run_stdin_delivered(tmp_path: Path) -> None:
    code = "import sys; sys.stdout.write('echo:' + sys.stdin.read())"
    res = safe_run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        timeout_s=10.0,
        stdin_text="hello stdin",
    )
    assert res.stdout == "echo:hello stdin"
    assert res.returncode == 0


def test_safe_run_env_allowlist_hides_secrets_and_extra_env_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLADRON_TEST_SECRET", "super_confidential_secret")
    code = (
        "import os\n"
        "print(os.environ.get('GLADRON_TEST_SECRET'), os.environ.get('MY_CUSTOM_VAR'))\n"
    )
    res = safe_run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        timeout_s=10.0,
        extra_env={"MY_CUSTOM_VAR": "custom_visible_value"},
    )
    assert "None custom_visible_value" in res.stdout
    assert "super_confidential_secret" not in res.stdout


def test_safe_run_path_is_passed(tmp_path: Path) -> None:
    code = "import os; print('PATH_PRESENT' if 'PATH' in os.environ else 'NO_PATH')"
    res = safe_run([sys.executable, "-c", code], cwd=tmp_path, timeout_s=10.0)
    assert "PATH_PRESENT" in res.stdout


def test_safe_run_invalid_arguments_raise_validation_failure(tmp_path: Path) -> None:
    with pytest.raises(ValidationFailure, match="non-empty"):
        safe_run([], cwd=tmp_path, timeout_s=10.0)

    bad_args: list[Any] = [123]
    with pytest.raises(ValidationFailure, match="must be str"):
        safe_run(bad_args, cwd=tmp_path, timeout_s=10.0)

    with pytest.raises(ValidationFailure, match="null byte"):
        safe_run(["python", "arg\x00bad"], cwd=tmp_path, timeout_s=10.0)

    with pytest.raises(ValidationFailure, match="not a directory"):
        safe_run(["python"], cwd=tmp_path / "nonexistent_dir_123", timeout_s=10.0)

    with pytest.raises(ValidationFailure, match="timeout_s must be > 0"):
        safe_run(["python"], cwd=tmp_path, timeout_s=0.0)

    with pytest.raises(ValidationFailure, match="timeout_s must be > 0"):
        safe_run(["python"], cwd=tmp_path, timeout_s=-1.0)


def test_safe_run_missing_executable_raises_exec_error(tmp_path: Path) -> None:
    missing_cmd = "nonexistent_executable_binary_99999"
    with pytest.raises(ExecError) as exc_info:
        safe_run([missing_cmd], cwd=tmp_path, timeout_s=10.0)
    assert exc_info.value.details["args0"] == missing_cmd


def test_build_env_key_and_value_rejections() -> None:
    with pytest.raises(ValidationFailure, match="Invalid environment variable key"):
        build_env(DEFAULT_ENV_ALLOWLIST, {"": "val"})

    with pytest.raises(ValidationFailure, match="Invalid environment variable key"):
        build_env(DEFAULT_ENV_ALLOWLIST, {"KEY=EQUALS": "val"})

    with pytest.raises(ValidationFailure, match="Invalid environment variable key"):
        build_env(DEFAULT_ENV_ALLOWLIST, {"KEY\x00NULL": "val"})

    with pytest.raises(ValidationFailure, match="Invalid environment variable value"):
        build_env(DEFAULT_ENV_ALLOWLIST, {"KEY": "val\x00null"})


def test_truncate_head_tail_boundary_and_marker() -> None:
    with pytest.raises(ValidationFailure, match="max_bytes must be >= 64"):
        truncate_head_tail("abc", 63)

    exact_fit = "a" * 64
    out, trunc = truncate_head_tail(exact_fit, 64)
    assert not trunc
    assert out == exact_fit

    one_over = "a" * 65
    out2, trunc2 = truncate_head_tail(one_over, 64)
    assert trunc2
    assert "\n...[truncated 1 bytes]...\n" in out2
    assert out2.startswith("a" * 32)
    assert out2.endswith("a" * 32)


def test_safe_run_large_output_truncated_no_deadlock(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "chunk = 'x' * 65536\n"
        "for _ in range(48):\n"
        "    sys.stdout.write(chunk)\n"
        "sys.stdout.flush()\n"
    )
    res = safe_run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        timeout_s=30.0,
        max_output_bytes=1000,
    )
    assert res.returncode == 0
    assert res.truncated is True
    assert len(res.stdout) <= 1000 + 100
    assert not res.timed_out
    assert "[truncated" in res.stdout


@pytest.mark.windows_only
def test_safe_run_timeout_kills_process(tmp_path: Path) -> None:
    code = "import time; time.sleep(60)"
    t0 = time.monotonic()
    res = safe_run([sys.executable, "-c", code], cwd=tmp_path, timeout_s=1.0)
    elapsed = time.monotonic() - t0
    assert res.timed_out is True
    assert res.returncode is None
    assert elapsed < 10.0


@pytest.mark.windows_only
def test_safe_run_tree_kill_on_timeout(tmp_path: Path) -> None:
    child_script = (
        "import subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(gc.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    res = safe_run(
        [sys.executable, "-c", child_script],
        cwd=tmp_path,
        timeout_s=1.5,
    )
    assert res.timed_out is True
    assert res.returncode is None

    lines = res.stdout.strip().splitlines()
    grandchild_pid: int | None = None
    if lines and lines[0].isdigit():
        grandchild_pid = int(lines[0])

    time.sleep(0.5)
    if grandchild_pid is not None:
        chk = subprocess.run(
            ["tasklist", "/FI", f"PID eq {grandchild_pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert f'"{grandchild_pid}"' not in chk.stdout

        with subprocess.Popen(
            ["taskkill", "/F", "/PID", str(grandchild_pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as tk:
            tk.wait()


async def test_safe_run_async(tmp_path: Path) -> None:
    code = "print('hello from async safe run')"
    res = await safe_run_async(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        timeout_s=10.0,
    )
    assert res.returncode == 0
    assert "hello from async safe run" in res.stdout


def test_safe_exec_integration_with_paths_and_config(tmp_path: Path) -> None:
    dirs = ensure_data_dirs(tmp_path / "data_dirs")
    assert write_default_settings(dirs.settings_path) is True
    assert default_data_dir() is not None
    settings = load_settings(tmp_path / "data_dirs")
    rendered = render_settings_toml(settings)
    assert "api_port" in rendered

    repo_policy = Path(__file__).resolve().parents[2] / "policy.toml"
    policy = load_policy(repo_policy)
    assert policy.research.allowlist

    # Exercise path validation
    resolved = resolve_within("gladron.db", [dirs.root])
    assert resolved == dirs.db_path.resolve()
    assert is_reserved_windows_name("NUL")
    assert not is_reserved_windows_name("ok.txt")
    with pytest.raises(PathEscapeError):
        resolve_within(r"\\server\share\x", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("bad:stream", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("sub/file. ", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("../outside", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("x", [])

    # Exercise redactor
    redactor = Redactor()
    secret = "secret_integration_phrase_99"
    redactor.register(secret)
    assert "[REDACTED]" in redactor.redact(f"payload {secret}")
    assert redactor.redact_obj({"a": secret, "list": [secret], "tup": (secret, 1)}) == {
        "a": "[REDACTED]",
        "list": ["[REDACTED]"],
        "tup": ("[REDACTED]", 1),
    }
    redactor.unregister(secret)
    assert redactor.find_patterns("AWS AKIA1234567890ABCDEF")
    assert shannon_entropy("random_token_123") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")

    # Exercise winapi
    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    idle = get_idle_seconds()
    assert idle >= 0.0
