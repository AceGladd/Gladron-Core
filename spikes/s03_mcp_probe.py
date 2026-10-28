"""Spike s03: MCP server and client integration probe.

Verifies:
a. SDK self-test via stdio transport and tool call to s03_mcp_ping_server.
b. Antigravity MCP config discovery in standard user/app paths and docs.
c. Registration and end-to-end tool call execution under Antigravity (if available).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import (
    SpikeResult,
    mask_secrets,
    out_dir,
    run_cmd,
    spikes_dir,
    utc_iso,
    which,
    write_result,
)


async def _run_sdk_selftest() -> tuple[str, list[str]]:
    server_path = str((spikes_dir() / "s03_mcp_ping_server.py").resolve())
    params = StdioServerParameters(command=sys.executable, args=[server_path])
    evidence: list[str] = []

    try:
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools_response = await session.list_tools()
            tool_names = [t.name for t in tools_response.tools]
            evidence.append(f"Server tools found: {tool_names}")

            if "ping" not in tool_names:
                evidence.append("Error: 'ping' tool not listed")
                return "FAIL", evidence

            call_res = await session.call_tool("ping", {"message": "hi"})
            content_texts = [
                c.text for c in call_res.content if hasattr(c, "text") and isinstance(c.text, str)
            ]
            evidence.append(f"Tool response texts: {content_texts}")

            if any("pong:hi" in t for t in content_texts):
                return "PASS", evidence

            evidence.append("Error: 'pong:hi' not found in tool call response")
            return "FAIL", evidence
    except (OSError, RuntimeError, TimeoutError) as exc:
        evidence.append(f"SDK self-test failed with error: {exc}")
        return "FAIL", evidence


def _fetch_doc_paths() -> object:
    try:
        resp = httpx.get("https://antigravity.google/docs", timeout=10.0, follow_redirects=True)
        if resp.status_code == 200 and "mcp_config" in resp.text:
            matches = re.findall(r"[^\s\"'<>]+\bmcp_config\.json\b", resp.text)
            return matches if matches else "UNVERIFIED"
        return "UNVERIFIED"
    except httpx.HTTPError:
        return "UNVERIFIED"


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    notes: list[str] = [
        "mcp 2.3.0 installed; FastMCP renamed to MCPServer in mcp.server.mcpserver",
    ]
    evidence: list[str] = []

    # a. SDK self-test
    sdk_status, sdk_evidence = asyncio.run(_run_sdk_selftest())
    evidence.extend(sdk_evidence)

    # b. Antigravity config discovery
    doc_paths = _fetch_doc_paths()
    agy_path = which("agy")
    config_path: str | None = None
    candidate_paths_found: list[str] = []
    antigravity_info: object = "UNVERIFIED"

    if agy_path:
        userprofile = os.environ.get("USERPROFILE", "")
        appdata = os.environ.get("APPDATA", "")
        candidates = [
            Path(userprofile) / ".gemini" / "antigravity" / "mcp_config.json",
            Path(userprofile) / ".antigravity" / "mcp_config.json",
            Path(appdata) / "Antigravity" / "User" / "mcp_config.json",
        ]
        for candidate in candidates:
            if candidate.is_file():
                candidate_paths_found.append(str(candidate))
                if not config_path:
                    config_path = str(candidate)

        tmp_repo = Path(tempfile.mkdtemp(prefix="gladron_mcp_cfg_"))
        try:
            p1 = tmp_repo / ".agents" / "mcp_config.json"
            p2 = tmp_repo / ".agent" / "mcp_config.json"
            if p1.is_file():
                candidate_paths_found.append(str(p1))
            if p2.is_file():
                candidate_paths_found.append(str(p2))
        finally:
            shutil.rmtree(tmp_repo, ignore_errors=True)

        r_help = run_cmd([agy_path, "mcp", "--help"], timeout_s=15.0)
        mcp_help_out = (
            mask_secrets((r_help.stdout or r_help.stderr)[:500])
            if r_help.returncode == 0
            else None
        )

        antigravity_info = {
            "candidate_paths_found": candidate_paths_found,
            "mcp_help_supported": r_help.returncode == 0,
            "mcp_help_snippet": mcp_help_out,
        }
    else:
        notes.append("agy not on PATH; Antigravity config discovery UNVERIFIED")

    # c. Registration test
    s01_status: str | None = None
    s01_file = out_dir() / "s01_agy_headless.json"
    if s01_file.is_file():
        try:
            s01_status = json.loads(s01_file.read_text(encoding="utf-8")).get("status")
        except (json.JSONDecodeError, OSError):
            s01_status = None

    can_run_reg = bool(config_path and agy_path and s01_status == "PASS")
    reg_success = False

    if can_run_reg and config_path and agy_path:
        cfg_file = Path(config_path)
        backup_file = Path(f"{config_path}.gladron-backup")
        shutil.copy2(cfg_file, backup_file)
        try:
            orig_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            server_script = str((spikes_dir() / "s03_mcp_ping_server.py").resolve())
            servers = orig_data.setdefault("mcpServers", {})
            servers["gladron-ping"] = {
                "command": sys.executable,
                "args": [server_script],
            }
            cfg_file.write_text(json.dumps(orig_data, indent=2), encoding="utf-8")

            reg_cmd = [
                agy_path,
                "-p",
                "Call the MCP tool ping from gladron-ping with message hi and print exactly what it returned.",
                "--output-format",
                "json",
            ]
            res_reg = run_cmd(reg_cmd, timeout_s=120.0)
            if "pong:hi" in res_reg.stdout:
                reg_success = True
                evidence.append("Registration test succeeded: pong:hi received from agy")
            else:
                evidence.append("Registration test failed: pong:hi not returned")
        finally:
            try:
                shutil.copy2(backup_file, cfg_file)
                backup_file.unlink(missing_ok=True)
            except OSError as exc:
                print(
                    f"CRITICAL ERROR: Failed to restore MCP config from {backup_file}: {exc}",
                    file=sys.stderr,
                )
                reg_success = False
    else:
        notes.append("registration test skipped (no config found or agy unavailable)")

    # d. Status determination
    if sdk_status == "FAIL":
        status = "FAIL"
    elif sdk_status == "PASS" and reg_success:
        status = "PASS"
    else:
        status = "UNVERIFIED"

    data: dict[str, object] = {
        "sdk_selftest": sdk_status,
        "config_path": config_path,
        "antigravity": antigravity_info,
        "doc_paths": doc_paths,
        "registration_tested": can_run_reg,
        "registration_success": reg_success,
    }

    result = SpikeResult(
        id="s03_mcp_probe",
        title="MCP stdio transport and Antigravity registration probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s03_mcp_probe: {status} -> {out_file.as_posix()}")

    return 0 if status in {"PASS", "UNVERIFIED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
