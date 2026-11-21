"""Tests for V7 Prompt 04A: Gladron Local MCP Surgical Tools (find, slice, callers, verify)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.core.auth import RateLimiter
from app.mcp_server.server import build_server
from app.mcp_server.state import McpState


async def _call_tool(server: Any, name: str, args: dict[str, Any]) -> str:
    result = await server.call_tool(name, args)
    unwrapped = getattr(result, "content", result)
    content = unwrapped[0] if isinstance(unwrapped, tuple) else unwrapped
    if isinstance(content, list) and content:
        first = content[0]
        text = getattr(first, "text", None)
        if isinstance(text, str):
            return text
    return str(content)


@pytest.mark.asyncio
async def test_v7_mcp_surgical_tools_end_to_end(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pricing.py").write_text(
        "def compute_total(cents: int) -> int:\n"
        "    return cents + 100\n",
        encoding="utf-8",
    )
    (repo / "checkout.py").write_text(
        "from pricing import compute_total\n\n"
        "def run_checkout(amount: int) -> int:\n"
        "    return compute_total(amount)\n",
        encoding="utf-8",
    )

    token = "test-secret-token-v7"
    srv = build_server(
        state=McpState(),
        project_id="proj-v7",
        token=token,
        rate=RateLimiter(rate_per_s=100.0, burst=100),
        token_supplier=lambda: token,
        repo_root=repo,
        enable_harness_tools=True,
    )

    # 1. gladron_find
    find_raw = await _call_tool(srv, "gladron_find", {"query": "compute_total", "top_k": 5})
    find_data = json.loads(find_raw)
    assert find_data["indexed_files"] >= 2
    assert any(r["path"] == "pricing.py" for r in find_data["results"])

    # 2. gladron_slice
    slice_raw = await _call_tool(
        srv, "gladron_slice", {"target": "pricing.py:compute_total", "max_tokens": 400}
    )
    assert "compute_total" in slice_raw
    assert "return cents + 100" in slice_raw

    # 3. gladron_callers
    callers_raw = await _call_tool(srv, "gladron_callers", {"symbol": "compute_total", "depth": 1})
    callers_data = json.loads(callers_raw)
    assert any(c["file"] == "checkout.py" for c in callers_data["call_sites"])

    # 4. gladron_verify (clean file -> passed=True)
    verify_ok_raw = await _call_tool(srv, "gladron_verify", {"files": ["pricing.py"]})
    verify_ok = json.loads(verify_ok_raw)
    assert verify_ok["passed"] is True

    # 5. gladron_verify on syntax error -> passed=False with sliced diagnostics
    (repo / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    verify_fail_raw = await _call_tool(srv, "gladron_verify", {"files": ["broken.py"]})
    verify_fail = json.loads(verify_fail_raw)
    assert verify_fail["passed"] is False
    assert verify_fail["stages"][0]["diagnostics"]

    # 6. Path traversal rejected
    esc_raw = await _call_tool(srv, "gladron_verify", {"files": ["../outside.py"]})
    assert "path escape rejected" in esc_raw.lower()
