"""V8-P4 deterministic offline tests: Antigravity hook firewall, CORVUS dedup, cmd_filter & ignore sync."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from app.workers.acp_adapter import AcpPermissionPolicy
from app.workers.hook_policies import (
    HOOK_SUPPORTED_TOOLS,
    IGNORE_TARGET_FILES,
    cleanup_transient_hook_policy,
    sync_ignore_files,
    write_transient_hook_policy,
)
from scripts.hooks.cmd_filter import compress_command_output

_HOOKS_DIR = Path(__file__).resolve().parents[1] / "scripts" / "hooks"
_PRE_TOOL_SCRIPT = _HOOKS_DIR / "agy_pre_tool_guard.py"
_LIFECYCLE_SCRIPT = _HOOKS_DIR / "agy_invocation_breaker.py"


def _run_hook(
    script: Path,
    payload: dict[str, object],
    *,
    env_extra: dict[str, str],
    with_bom: bool = True,
) -> dict[str, object]:
    raw = json.dumps(payload, ensure_ascii=False)
    stdin_bytes = (("\ufeff" + raw) if with_bom else raw).encode("utf-8")
    env = dict(os.environ)
    env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(script)],
        input=stdin_bytes,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Hook failed rc={proc.returncode} stderr={proc.stderr!r}"
    out = proc.stdout.decode("utf-8").strip()
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    return parsed


def test_pre_tool_guard_bom_subagent_view_clamp_corvus_cap_and_grep_redirect(tmp_path: Path) -> None:
    state_dir = tmp_path / "hook_state"
    env_extra = {
        "GLADRON_HOOK_STATE_DIR": str(state_dir),
        "GLADRON_PROJECT_ROOT": str(tmp_path),
        "GLADRON_DISALLOW_SUBAGENTS": "1",
    }

    # 1. Subagent kill-switch with UTF-8 BOM stdin
    sub_res = _run_hook(
        _PRE_TOOL_SCRIPT,
        {"tool_name": "invoke_subagent", "tool_input": {"Prompt": "do work"}, "session_id": "s1"},
        env_extra=env_extra,
        with_bom=True,
    )
    assert sub_res["decision"] == "deny"
    assert "NEED_CONTEXT" in str(sub_res["reason"])

    # 2. Unbounded view_file (> 120 lines) clamped
    big_file = tmp_path / "big.py"
    big_file.write_text("\n".join(f"line_{i} = {i}" for i in range(180)) + "\n", encoding="utf-8")
    clamp_res = _run_hook(
        _PRE_TOOL_SCRIPT,
        {"tool_name": "view_file", "tool_input": {"AbsolutePath": str(big_file)}, "session_id": "s1"},
        env_extra=env_extra,
    )
    assert clamp_res["decision"] == "deny"
    assert "gladron_read_outline" in str(clamp_res["reason"])

    # 3. CORVUS read-once dedup: allow 1st, deny tries 2/3/4 (3 denials), ALLOW on try 5!
    small_file = tmp_path / "small.py"
    small_file.write_text("x = 1\ny = 2\n", encoding="utf-8")
    req: dict[str, object] = {
        "tool_name": "view_file",
        "tool_input": {"AbsolutePath": str(small_file), "StartLine": 1, "EndLine": 2},
        "session_id": "s_corvus",
    }
    first = _run_hook(_PRE_TOOL_SCRIPT, req, env_extra=env_extra)
    assert first["decision"] == "allow"
    for _ in range(3):
        denied = _run_hook(_PRE_TOOL_SCRIPT, req, env_extra=env_extra)
        assert denied["decision"] == "deny"
        assert "Already read unchanged" in str(denied["reason"])
    # 4th duplicate (after 3 denials) MUST be allowed (3-denial hard cap!)
    cap_allow = _run_hook(_PRE_TOOL_SCRIPT, req, env_extra=env_extra)
    assert cap_allow["decision"] == "allow"

    # 4. Modifying file resets CORVUS dedup and allows immediately
    small_file.write_text("x = 1\ny = 999\n", encoding="utf-8")
    mod_allow = _run_hook(_PRE_TOOL_SCRIPT, req, env_extra=env_extra)
    assert mod_allow["decision"] == "allow"

    # 5. Repo-root grep over node_modules / .venv blocked with redirect
    grep_res = _run_hook(
        _PRE_TOOL_SCRIPT,
        {"tool_name": "grep_search", "tool_input": {"SearchPath": "node_modules/pkg"}, "session_id": "s1"},
        env_extra=env_extra,
    )
    assert grep_res["decision"] == "deny"
    assert "gladron_search_code" in str(grep_res["reason"])


def test_invocation_breaker_pre_invocation_once_and_stop_dedup(tmp_path: Path) -> None:
    env_extra = {
        "GLADRON_HOOK_STATE_DIR": str(tmp_path / "state"),
        "GLADRON_PROJECT_ROOT": str(tmp_path),
    }

    # invocationNum == 0 injects ephemeralMessage
    inv0 = _run_hook(
        _LIFECYCLE_SCRIPT,
        {"hook": "PreInvocation", "invocationNum": 0, "session_id": "s1"},
        env_extra=env_extra,
    )
    assert "injectSteps" in inv0

    # invocationNum == 1 returns {}
    inv1 = _run_hook(
        _LIFECYCLE_SCRIPT,
        {"hook": "PreInvocation", "invocationNum": 1, "session_id": "s1"},
        env_extra=env_extra,
    )
    assert inv1 == {}

    # Stop deduplicates identical digest and returns {"decision": "stop"}
    stop1 = _run_hook(
        _LIFECYCLE_SCRIPT,
        {"hook": "Stop", "fullyIdle": True, "session_id": "s1", "stop_reason": "done", "turn_count": 3},
        env_extra=env_extra,
    )
    assert stop1["decision"] == "stop"
    assert not stop1.get("deduplicated")

    stop2 = _run_hook(
        _LIFECYCLE_SCRIPT,
        {"hook": "Stop", "fullyIdle": True, "session_id": "s1", "stop_reason": "done", "turn_count": 3},
        env_extra=env_extra,
    )
    assert stop2["decision"] == "stop"
    assert stop2.get("deduplicated") is True


def test_cmd_filter_compresses_pytest_git_diff_mypy_and_vitest() -> None:
    # 1. pytest verbose output
    pytest_out = (
        "platform win32 -- Python 3.11\n"
        "cachedir: .pytest_cache\n"
        "rootdir: C:/repo\n"
        + ("........................................ [ 50%]\n" * 40)
        + "=== FAILURES ===\n"
        "backend/tests/test_calc.py:42: AssertionError: expected 4 got 5\n"
        "FAILED backend/tests/test_calc.py::test_add\n"
        "1 failed, 200 passed in 4.2s\n"
    )
    p_res = compress_command_output("pytest", pytest_out, "", exit_code=1)
    assert p_res.savings_pct >= 60.0
    assert "backend/tests/test_calc.py:42" in p_res.text
    assert "FAILED backend/tests/test_calc.py::test_add" in p_res.text

    # 2. git diff with package-lock.json
    diff_out = (
        "diff --git a/package-lock.json b/package-lock.json\n"
        + ('+  "integrity": "sha512-abc123def456"\n' * 120)
        + "diff --git a/src/app.py b/src/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-x = 1\n"
        "+x = 2\n"
    )
    d_res = compress_command_output("git diff", diff_out, "", exit_code=0)
    assert d_res.savings_pct >= 60.0
    assert "+x = 2" in d_res.text

    # 3. mypy repeated diagnostics
    mypy_out = "\n".join(["backend/app/foo.py:12: error: Incompatible return value type [return-value]"] * 15)
    m_res = compress_command_output("mypy", mypy_out, "", exit_code=1)
    assert m_res.savings_pct >= 60.0
    assert "backend/app/foo.py:12" in m_res.text
    assert "(x15)" in m_res.text

    # 4. vitest with ANSI & passing suites
    vitest_out = (
        "\x1b[32m✓ src/a.test.tsx (12 tests) 45ms\x1b[0m\n" * 30
        + "\x1b[31mFAIL src/b.test.tsx:18 AssertionError: expected true\x1b[0m\n"
    )
    v_res = compress_command_output("vitest", vitest_out, "", exit_code=1)
    assert v_res.savings_pct >= 60.0
    assert "src/b.test.tsx:18" in v_res.text


def test_hook_policies_antigravity_preserves_user_hooks_and_sync_ignore_files(tmp_path: Path) -> None:
    assert "antigravity" in HOOK_SUPPORTED_TOOLS
    assert "agy_headless" in HOOK_SUPPORTED_TOOLS

    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir()
    hooks_json = agents_dir / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "custom", "hooks": [{"type": "command", "command": "echo hi"}]}
                    ]
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )

    written = write_transient_hook_policy(tmp_path, tool_id="antigravity", policy=AcpPermissionPolicy())
    assert written == hooks_json
    merged = json.loads(hooks_json.read_text(encoding="utf-8"))
    assert len(merged["hooks"]["PreToolUse"]) == 2
    assert "PreInvocation" in merged["hooks"]
    assert "Stop" in merged["hooks"]

    # Cleanup removes ONLY Gladron-managed entries, preserving user hook!
    cleanup_transient_hook_policy(tmp_path)
    after = json.loads(hooks_json.read_text(encoding="utf-8"))
    assert len(after["hooks"]["PreToolUse"]) == 1
    assert after["hooks"]["PreToolUse"][0]["matcher"] == "custom"
    assert "PreInvocation" not in after["hooks"]

    # sync_ignore_files idempotency across all 4 ignore files
    files1 = sync_ignore_files(tmp_path)
    assert len(files1) == len(IGNORE_TARGET_FILES)
    contents1 = {p.name: p.read_text(encoding="utf-8") for p in files1}
    files2 = sync_ignore_files(tmp_path)
    contents2 = {p.name: p.read_text(encoding="utf-8") for p in files2}
    assert contents1 == contents2
    assert all("node_modules/" in text and ".venv/" in text for text in contents2.values())
