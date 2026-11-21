"""Tests for V7 Prompt 02B: Diff Scope Allow-List, NEED_CONTEXT, Output Proxy & Windows Sleep."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from app.core.task_loop import (
    enforce_diff_scope_allowlist,
    parse_need_context_request,
    parse_scope_requests,
)
from app.core.winapi import prevent_system_sleep
from app.workers.output_proxy import build_worker_proxy_env, compress_command_output


def test_parse_need_context_and_scope_requests() -> None:
    req = parse_need_context_request("NEED_CONTEXT: app/core/auth.py:TokenAuth\n")
    assert req == "app/core/auth.py:TokenAuth"
    assert parse_need_context_request("All done.") is None
    assert parse_scope_requests("REQUEST_SCOPE: app/utils.py\nREQUEST_SCOPE: tests/test_u.py") == [
        "app/utils.py",
        "tests/test_u.py",
    ]


@pytest.mark.asyncio
async def test_enforce_diff_scope_allowlist_reverts_unauthorized_tracked_edits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def _setup() -> None:
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "t@t.local"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
        (repo / "allowed.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "untouched.py").write_text("y = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
        (repo / "allowed.py").write_text("x = 10\n", encoding="utf-8")
        (repo / "untouched.py").write_text("y = 999\n", encoding="utf-8")

    await asyncio.to_thread(_setup)
    kept, reverted = await enforce_diff_scope_allowlist(
        repo,
        ["allowed.py", "untouched.py"],
        {"allowed.py"},
    )
    assert kept == ["allowed.py"]
    assert reverted == ["untouched.py"]
    assert (repo / "allowed.py").read_text(encoding="utf-8") == "x = 10\n"
    assert (repo / "untouched.py").read_text(encoding="utf-8") == "y = 2\n"


def test_output_proxy_compresses_noisy_test_output_and_hardens_env(tmp_path: Path) -> None:
    noisy = (
        "platform win32 -- Python 3.11\n"
        "..... [100%]\n"
        + ("repeated warning line\n" * 40)
        + "FAILED tests/test_x.py::test_a - AssertionError: 1 != 2\n"
    )
    comp = compress_command_output(["pytest"], noisy, "", returncode=1, max_tokens=200)
    assert comp.returncode == 1
    assert comp.compressed_tokens < comp.raw_tokens
    assert comp.savings_pct > 30.0
    assert "FAILED tests/test_x.py::test_a" in comp.text

    env = build_worker_proxy_env(
        {"PATH": "C:\\Windows", "PYTEST_ADDOPTS": "--cov-fail-under=99"},
        shim_dir=tmp_path,
        enable_1h_cache=True,
    )
    assert env["PYTHONUTF8"] == "1"
    assert env["ENABLE_PROMPT_CACHING_1H"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "core.autocrlf"
    assert "PYTEST_ADDOPTS" not in env
    assert env["PATH"].startswith(str(tmp_path))


def test_prevent_system_sleep_context_manager_executes_cleanly() -> None:
    with prevent_system_sleep() as active:
        assert isinstance(active, bool)
