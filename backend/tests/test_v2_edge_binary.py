"""Integration tests for the compiled Rust `gladron-edge.exe` binary and Python wrapper."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from app.core.edge_binary import (
    resolve_edge_binary,
    run_edge_doctor,
    run_edge_exclude,
    run_edge_filter,
    run_edge_hook,
    run_edge_junction,
)


def _edge_exe() -> Path:
    exe = resolve_edge_binary()
    assert exe is not None and exe.is_file(), "gladron-edge binary must be compiled before running tests"
    return exe


def test_edge_doctor_fast(tmp_path: Path) -> None:
    report = run_edge_doctor(tmp_path)
    assert "ok" in report
    assert "sqlite_wal_status" in report
    assert "symlink_safety" in report
    assert "duration_ms" in report


def test_edge_hook_clients_and_audit_short_circuit(tmp_path: Path) -> None:
    # GLADRON_INTERNAL_AUDIT=1 short-circuits immediately with allow JSON
    res_audit = run_edge_hook(
        client="claude",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "Bash", "tool_input": {"command": "git push origin main"}},
        extra_env={"GLADRON_INTERNAL_AUDIT": "1"},
    )
    assert res_audit.returncode == 0
    parsed = json.loads(res_audit.stdout)
    assert parsed["hookSpecificOutput"]["permissionDecision"] == "allow"

    # Claude blocks obfuscated git push with exit code 2
    res_claude = run_edge_hook(
        client="claude",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "Bash", "tool_input": {"command": "git -C repo push"}},
    )
    assert res_claude.returncode == 2
    assert json.loads(res_claude.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Antigravity blocks git push with exit 0 + decision=deny
    res_ag = run_edge_hook(
        client="antigravity",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "run_command", "tool_input": {"command": "git push"}},
    )
    assert res_ag.returncode == 0
    assert json.loads(res_ag.stdout)["decision"] == "deny"

    # Gemini returns pure single-line JSON allow on safe command
    res_gem = run_edge_hook(
        client="gemini",
        event="BeforeTool",
        repo_root=tmp_path,
        payload={"tool_name": "shell", "tool_input": {"command": "git status"}},
    )
    assert res_gem.returncode == 0
    assert len(res_gem.stdout.strip().splitlines()) == 1
    assert json.loads(res_gem.stdout)["decision"] == "allow"


def test_edge_filter_passthrough_and_externalize(tmp_path: Path) -> None:
    small = "ok\n"
    assert run_edge_filter(cmd_label="pytest", raw_output=small, repo_root=tmp_path) == small

    big = "\n".join(f"line {i}: verbose output ERROR failure_{i}" for i in range(250))
    filtered = run_edge_filter(cmd_label="pytest", raw_output=big, repo_root=tmp_path)
    assert "output_id=out_" in filtered
    assert "gladron_query_output" in filtered


def test_edge_exclude_and_junction(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    exc = run_edge_exclude(repo, [".agents/", ".claude/settings.local.json"])
    assert exc["ok"] is True
    verified = exc["verified"]
    assert isinstance(verified, dict)
    assert verified[".agents/"] is True

    skills_target = repo / ".agents" / "skills"
    skills_target.mkdir(parents=True)
    (skills_target / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    link = repo / ".claude" / "skills"
    junc = run_edge_junction(link=link, target=skills_target, repo_root=repo)
    assert junc["ok"] is True
    assert (link / "SKILL.md").is_file()


def test_edge_mcp_stdio_dual_era_and_sep2640(tmp_path: Path) -> None:
    exe = _edge_exe()
    skill_dir = tmp_path / ".agents" / "skills" / "verify-green"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: verify-green\ndescription: Run full verification until green\n---\n\n# Verify\n",
        encoding="utf-8",
    )

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2026-07-28"}},
        {"jsonrpc": "2.0", "id": 2, "method": "server/discover", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 4, "method": "skills/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "skills/get",
            "params": {"uri": "skill://gladron/verify-green"},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "gladron_brain_status", "arguments": {}},
        },
    ]
    proc = subprocess.run(
        [str(exe), "mcp", "--repo-root", str(tmp_path)],
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 6
    by_id = {json.loads(ln)["id"]: json.loads(ln)["result"] for ln in lines}

    assert by_id[1]["protocolVersion"] == "2026-07-28"
    assert by_id[2]["resultType"] == "complete"
    assert "2026-07-28" in by_id[2]["supportedVersions"]
    assert "2025-11-25" in by_id[2]["supportedVersions"]
    assert isinstance(by_id[2]["capabilities"], dict)
    assert by_id[2]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "gladron-edge"
    assert by_id[2]["ttlMs"] == 0
    assert by_id[2]["cacheScope"] == "private"

    tools = by_id[3]["tools"]
    assert by_id[3]["resultType"] == "complete"
    assert len(tools) == 7
    assert len(json.dumps(tools)) < 4800
    for tool in tools:
        assert "readOnlyHint" in tool["annotations"]
        assert "destructiveHint" in tool["annotations"]

    skills = by_id[4]["skills"]
    assert len(skills) == 1
    assert skills[0]["uri"] == "skill://gladron/verify-green"
    assert skills[0]["validFrontmatter"] is True
    assert len(skills[0]["sha256"]) == 64

    assert by_id[5]["sha256"] == skills[0]["sha256"]
    assert by_id[6]["resultType"] == "complete"
    assert json.loads(by_id[6]["content"][0]["text"])["ok"] is True

    # --disable-code-search removes gladron_search_code and gladron_read_outline
    proc_lean = subprocess.run(
        [str(exe), "mcp", "--repo-root", str(tmp_path), "--disable-code-search"],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    lean_tools = json.loads(proc_lean.stdout)["result"]["tools"]
    assert len(lean_tools) == 5


def test_edge_codex_exec_command_and_apply_patch_live(tmp_path: Path) -> None:
    # Codex exec_command MUST be subject to strict shell firewall
    res_push = run_edge_hook(
        client="codex",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "exec_command", "tool_input": {"cmd": "git push origin main"}},
    )
    assert res_push.returncode == 0
    assert json.loads(res_push.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Codex apply_patch editing Markdown docs MUST return bare {} (no permissionDecision:allow)
    marker = "TO" + "DO"
    doc_patch = (
        "*** Begin Patch\n*** Update File: AGENTS.md\n@@\n"
        f"+- Never leave {marker} markers.\n*** End Patch"
    )
    res_doc = run_edge_hook(
        client="codex",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "apply_patch", "tool_input": doc_patch},
    )
    assert res_doc.returncode == 0
    assert json.loads(res_doc.stdout) == {}

    # Safe Codex exec_command MUST return bare {} without permissionDecision
    res_safe = run_edge_hook(
        client="codex",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "exec_command", "tool_input": {"cmd": "git status"}},
    )
    assert res_safe.returncode == 0
    assert json.loads(res_safe.stdout) == {}

    # Codex apply_patch adding a forbidden marker to .ts MUST be denied
    code_patch = (
        "*** Begin Patch\n*** Update File: src/app.ts\n@@\n"
        f"+// {marker}: unfinished\n*** End Patch"
    )
    res_stub = run_edge_hook(
        client="codex",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "apply_patch", "tool_input": code_patch},
    )
    assert res_stub.returncode == 0
    assert json.loads(res_stub.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_edge_codex_checkpoint_write_and_verify_reset_stop_reminder(tmp_path: Path) -> None:
    # Start fresh session
    run_edge_hook(client="codex", event="session-start", repo_root=tmp_path, payload={})

    # Code edit marks session unverified
    code_patch = "*** Begin Patch\n*** Update File: src/app.ts\n@@\n+export const x = 1;\n*** End Patch"
    run_edge_hook(
        client="codex",
        event="post-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "apply_patch", "tool_input": code_patch},
    )

    # Verification command resets edits_count and marks verified
    run_edge_hook(
        client="codex",
        event="post-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "bash", "tool_input": {"command": "pnpm -r test"}},
    )

    # Non-code checkpoint edit inside .devbrain/ MUST NOT trigger unverified Stop reminder
    cp_patch = (
        "*** Begin Patch\n*** Update File: .devbrain/.runtime/checkpoints/task.md\n@@\n"
        "+# checkpoint\n*** End Patch"
    )
    run_edge_hook(
        client="codex",
        event="post-tool-use",
        repo_root=tmp_path,
        payload={"tool_name": "apply_patch", "tool_input": cp_patch},
    )

    res_stop = run_edge_hook(client="codex", event="stop", repo_root=tmp_path, payload={})
    assert res_stop.returncode == 0
    assert json.loads(res_stop.stdout) == {}


def test_edge_v23_sqlite_wal_safe_and_zero_false_positive_hooks(tmp_path: Path) -> None:
    brain = tmp_path / ".devbrain"
    brain.mkdir()
    (brain / "Lessons.md").write_text(
        "# Lessons\n\n"
        "- **[confirmed] `rule-one`** (2026-12-22T01:00:00Z): Feature enabled and working cleanly.\n"
        "- **[confirmed] `rule-two`** (2026-12-23T01:00:00Z): Legacy flow failed and stays disabled.\n",
        encoding="utf-8",
    )
    doc = run_edge_doctor(tmp_path)
    assert doc["ok"] is True
    sq = doc["sqlite_engine"]
    assert isinstance(sq, dict)
    assert sq["fts5_enabled"] is True
    assert sq["wal_reset_safe"] is True
    hygiene = doc["brain_hygiene"]
    assert isinstance(hygiene, dict)
    assert hygiene["contradictions"] == []

    # Benign import.meta.env inspection and .env.example MUST be allowed (bare {} for codex)
    r_meta = run_edge_hook(
        client="codex",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={
            "tool_name": "bash",
            "tool_input": {"command": "Get-Content apps/ext/config.ts | Select-String 'import.meta.env'"},
        },
    )
    assert r_meta.returncode == 0
    assert json.loads(r_meta.stdout) == {}

    # Targeted .devbrain/.runtime cleanup MUST be allowed while whole .devbrain delete stays blocked
    r_rt = run_edge_hook(
        client="codex",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={
            "tool_name": "bash",
            "tool_input": {
                "command": "Remove-Item -Recurse -Force C:\\work\\sample-repo\\.devbrain\\.runtime\\tmp-run"
            },
        },
    )
    assert r_rt.returncode == 0
    assert json.loads(r_rt.stdout) == {}

    r_root = run_edge_hook(
        client="codex",
        event="pre-tool-use",
        repo_root=tmp_path,
        payload={
            "tool_name": "bash",
            "tool_input": {"command": "Remove-Item -Recurse -Force .devbrain"},
        },
    )
    assert json.loads(r_root.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
