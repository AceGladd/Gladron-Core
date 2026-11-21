"""Tests for V7 Prompt 04B: ACP JSON-RPC 2.0 Adapter, PreToolUse Hooks & Warm Session Pool."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.workers.acp_adapter import (
    AcpPermissionPolicy,
    AcpWorkerAdapter,
    evaluate_acp_permission,
)
from app.workers.base import TaskPackage, WorkerState
from app.workers.hook_policies import (
    cleanup_transient_hook_policy,
    write_transient_hook_policy,
)
from app.workers.session_pool import WarmSessionPool

_MOCK_ACP_SERVER = """
import json, sys

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True}}), flush=True)
    elif method == "session/new":
        payload = {"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "acp-sess-42"}}
        print(json.dumps(payload), flush=True)
    elif method == "session/prompt":
        # Ask permission for an out-of-scope write (should be denied)
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 901,
            "method": "session/request_permission",
            "params": {"tool": "fs/write_text_file", "arguments": {"path": "other/secret.py"}},
        }), flush=True)
        resp1 = json.loads(sys.stdin.readline())
        assert resp1["result"]["allowed"] is False

        # Ask permission for an in-scope write (should be approved)
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 902,
            "method": "session/request_permission",
            "params": {"tool": "fs/write_text_file", "arguments": {"path": "src/app.py"}},
        }), flush=True)
        resp2 = json.loads(sys.stdin.readline())
        assert resp2["result"]["allowed"] is True

        # Emit structured token usage notification and complete
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "turn/complete",
            "params": {
                "text": "updated src/app.py",
                "usage": {
                    "tokens_in": 1200,
                    "tokens_out": 350,
                    "tokens_cache_read": 900,
                    "tokens_cache_write": 100,
                },
            },
        }), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": "done"}}), flush=True)
        break
"""


def test_evaluate_acp_permission_rules() -> None:
    policy = AcpPermissionPolicy(
        writable_paths=("src/app.py", "tests/"),
        already_injected_files=("src/app.py",),
    )

    ok_in, _ = evaluate_acp_permission("fs/write_text_file", {"path": "src/app.py"}, policy)
    assert ok_in is True

    ok_out, reason_out = evaluate_acp_permission(
        "fs/write_text_file", {"path": "infra/deploy.py"}, policy
    )
    assert ok_out is False
    assert "out-of-scope" in reason_out

    ok_prot, _ = evaluate_acp_permission(
        "fs/write_text_file", {"path": "tech-lock.json"}, policy
    )
    assert ok_prot is False

    ok_dup_read, reason_read = evaluate_acp_permission(
        "fs/read_text_file", {"path": "src/app.py"}, policy
    )
    assert ok_dup_read is False
    assert "Zone C" in reason_read

    ok_push, _ = evaluate_acp_permission(
        "terminal/create", {"command": "git push origin main"}, policy
    )
    assert ok_push is False

    ok_grep, reason_grep = evaluate_acp_permission(
        "terminal/create", {"command": "grep -rn foo ."}, policy
    )
    assert ok_grep is False
    assert "gladron_find" in reason_grep


@pytest.mark.asyncio
async def test_acp_worker_adapter_live_stdio_permissions_and_usage(tmp_path: Path) -> None:
    server_script = tmp_path / "mock_acp.py"
    server_script.write_text(_MOCK_ACP_SERVER, encoding="utf-8")

    policy = AcpPermissionPolicy(writable_paths=("src/app.py",))
    adapter = AcpWorkerAdapter([sys.executable, str(server_script)], policy=policy)
    assert adapter.probe().ok is True

    pkg = TaskPackage(
        task_id="t-acp-1",
        project_id="proj-1",
        module_id="mod-1",
        module_order=1,
        attempt=1,
        prompt_text="Update src/app.py",
        prompt_path=tmp_path / ".gladron" / "prompt.md",
        cwd=tmp_path,
        timeout_s=15.0,
        handoff_path=tmp_path / ".gladron" / "handoff.json",
        context_sha256="abc",
        branch="main",
    )
    handle = await adapter.dispatch(pkg)
    for _ in range(100):
        poll = await adapter.poll(handle)
        if poll.state in (WorkerState.FINISHED, WorkerState.FAILED):
            break
        await asyncio.sleep(0.05)

    final = await adapter.poll(handle)
    assert final.state == WorkerState.FINISHED
    assert adapter.get_session_id(handle.handle_id) == "acp-sess-42"

    usage = adapter.get_usage(handle.handle_id)
    assert usage.tokens_in == 1200
    assert usage.tokens_out == 350
    assert usage.tokens_cache_read == 900
    assert usage.tool_calls == 2
    assert usage.denied_tool_calls == 1

    log = adapter.get_permission_log(handle.handle_id)
    assert log[0]["allowed"] is False
    assert log[1]["allowed"] is True


def test_transient_hook_policy_guard_and_cleanup(tmp_path: Path) -> None:
    policy = AcpPermissionPolicy(
        writable_paths=("src/app.py",),
        already_injected_files=("src/app.py",),
    )
    manifest = write_transient_hook_policy(tmp_path, tool_id="claude_code", policy=policy)
    assert manifest is not None and manifest.is_file()
    guard_py = manifest.with_name("guard.py")
    assert guard_py.is_file()

    # Unauthorized write -> exit 2
    r_bad = subprocess.run(
        [sys.executable, str(guard_py)],
        input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": "evil.py"}}),
        text=True,
        capture_output=True,
        check=False,
    )
    assert r_bad.returncode == 2

    # In-scope write -> exit 0
    r_ok = subprocess.run(
        [sys.executable, str(guard_py)],
        input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": "src/app.py"}}),
        text=True,
        capture_output=True,
        check=False,
    )
    assert r_ok.returncode == 0

    # Unsupported tool -> None
    assert write_transient_hook_policy(tmp_path, tool_id="generic", policy=policy) is None

    # Cleanup removes .gladron/hooks
    cleanup_transient_hook_policy(tmp_path)
    assert not manifest.parent.exists()


def test_warm_session_pool_reuse_and_hard_resets() -> None:
    pool = WarmSessionPool(context_reset_threshold=10_000, max_session_turns=3)

    rec1, reused1 = pool.get_or_start("p1", "mod-A", tool_id="claude_code", session_id="s-1")
    assert reused1 is False
    assert rec1.session_id == "s-1"

    pool.record_turn("p1", "mod-A", tokens_added=4_000)
    rec2, reused2 = pool.get_or_start("p1", "mod-A", tool_id="claude_code")
    assert reused2 is True
    assert rec2.session_id == "s-1"

    # Token threshold breach triggers reset
    pool.record_turn("p1", "mod-A", tokens_added=8_000)
    should, reason = pool.should_reset("p1", "mod-A")
    assert should is True
    assert "token_threshold_exceeded" in reason

    rec3, reused3 = pool.get_or_start("p1", "mod-A", tool_id="claude_code")
    assert reused3 is False
    assert rec3.session_id != "s-1"

    # Switching module hard-resets previous module
    rec4, reused4 = pool.get_or_start("p1", "mod-B", tool_id="claude_code")
    assert reused4 is False
    assert pool.get("p1", "mod-A") is None
    packet = pool.hard_reset("p1", "mod-B", reason="manual", failing_check="pytest")
    assert packet is not None and packet.previous_session_id == rec4.session_id
