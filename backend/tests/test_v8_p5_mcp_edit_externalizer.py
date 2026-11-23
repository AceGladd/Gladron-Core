"""V8-P5 tests: 5-tool eager MCP split, gladron_edit, LspBridge, FTS5 externalizer & 2-tier secrets."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.codemap.lsp_bridge import LspBridge
from app.core.edit_engine import apply_edit, line_tag, render_hashlines, select_edit_strategy
from app.core.output_externalizer import OutputExternalizer
from app.core.verify_hardening import scan_diff_secrets
from app.mcp_server.config_writer import write_workspace_mcp_config
from app.mcp_server.server import build_v8_core_server
from app.memory.context_builder import estimate_tokens


def test_edit_engine_hashline_symbol_str_replace_crlf_bom_and_syntax_revert(tmp_path: Path) -> None:
    assert select_edit_strategy("gemini-4-argon", 200) == "hashline"
    assert select_edit_strategy("claude-sonnet-5-5", 200) == "str_replace"
    assert select_edit_strategy("gemini-4-argon", 40) == "whole_file"

    # Seed file with UTF-8 BOM + CRLF
    py_file = tmp_path / "calc.py"
    orig_body = "def add(a: int, b: int) -> int:\r\n    return a + b\r\n"
    py_file.write_bytes(b"\xef\xbb\xbf" + orig_body.encode("utf-8"))

    # 1. Hashline mismatch rejects cleanly without touching disk
    bad_hash = apply_edit(
        tmp_path,
        "calc.py",
        "hashline",
        {"edits": [{"anchor": "2#ZZ", "replacement": "    return a + b + 1"}]},
    )
    assert not bad_hash.ok
    assert "Hashline mismatch" in (bad_hash.error or "")

    # 2. Hashline match succeeds and preserves UTF-8 BOM + CRLF!
    tag2 = line_tag("    return a + b")
    ok_hash = apply_edit(
        tmp_path,
        "calc.py",
        "hashline",
        {"edits": [{"anchor": f"2#{tag2}", "replacement": "    return a + b + 1"}]},
    )
    assert ok_hash.ok
    raw_after = py_file.read_bytes()
    assert raw_after.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw_after
    assert b"return a + b + 1" in raw_after

    # 3. symbol_replace replaces Python function via AST
    sym_res = apply_edit(
        tmp_path,
        "calc.py",
        "symbol_replace",
        {"symbol": "add", "replacement": "def add(a: int, b: int) -> int:\n    return a * b"},
    )
    assert sym_res.ok
    assert "return a * b" in py_file.read_text(encoding="utf-8-sig")

    # 4. str_replace rejects ambiguous matches with line numbers
    dup_file = tmp_path / "dup.py"
    dup_file.write_text("x = 1\nx = 1\n", encoding="utf-8")
    amb = apply_edit(tmp_path, "dup.py", "str_replace", {"target": "x = 1", "replacement": "x = 2"})
    assert not amb.ok
    assert "Ambiguous" in (amb.error or "")

    # 5. Broken Python syntax triggers automatic atomic revert leaving original file untouched!
    before_bytes = py_file.read_bytes()
    broken = apply_edit(
        tmp_path,
        "calc.py",
        "str_replace",
        {"target": "return a * b", "replacement": "return a * ("},
    )
    assert not broken.ok
    assert broken.syntax_reverted is True
    assert py_file.read_bytes() == before_bytes
    assert "#" in render_hashlines("a\nb")


def test_output_externalizer_inline_vs_fts5_spill_and_punctuation_query(tmp_path: Path) -> None:
    ext = OutputExternalizer(tmp_path / "tool_outputs.sqlite3")

    # < 4 KB returned inline
    small = ext.maybe_externalize("short log output\n", label="small")
    assert not small.externalized
    assert small.output_id is None
    assert small.text == "short log output\n"

    # > 4 KB spilled to SQLite FTS5
    lines = [f"log line {i}: ok" for i in range(250)]
    lines[120] = "ERROR foo:bar/baz failed at module_alpha line 121"
    big_text = "\n".join(lines)
    assert len(big_text.encode("utf-8")) > 4096

    spilled = ext.maybe_externalize(big_text, label="pytest")
    assert spilled.externalized
    assert spilled.output_id is not None
    assert len(spilled.text) <= 600
    assert "gladron_query_output" in spilled.text

    # Safe FTS5 query with punctuation (foo:bar/baz) returns exact matching chunk
    q_res = ext.query(spilled.output_id, "foo:bar/baz")
    assert len(q_res.hits) >= 1
    assert any("module_alpha" in h.content for h in q_res.hits)


def test_mcp_5_tool_eager_budget_wired_lsp_bridge_and_config_writer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brain = tmp_path / "brain"

    srv, bridge = build_v8_core_server(repo_root=repo, brain_root=brain)
    assert isinstance(bridge, LspBridge)

    tools = asyncio.run(srv.list_tools())
    assert len(tools) == 5
    names = {t.name for t in tools}
    assert names == {
        "gladron_search_code",
        "gladron_read_outline",
        "gladron_edit",
        "gladron_diagnostics",
        "gladron_query_output",
    }

    schemas_dump = [
        {
            "name": t.name,
            "description": t.description,
            "inputSchema": getattr(t, "input_schema", getattr(t, "inputSchema", {})),
        }
        for t in tools
    ]
    schema_tokens = estimate_tokens(json.dumps(schemas_dump))
    assert schema_tokens <= 2200, f"Schema token budget exceeded: {schema_tokens} > 2200"

    # Extended tools opt-in adds extra tool
    srv_ext, _ = build_v8_core_server(repo_root=repo, brain_root=brain, enable_extended_tools=True)
    ext_tools = asyncio.run(srv_ext.list_tools())
    assert len(ext_tools) == 6

    # config_writer writes valid .agents/mcp_config.json
    cfg_path = write_workspace_mcp_config(repo, brain_root=brain, project_id="p1")
    assert cfg_path == (repo / ".agents" / "mcp_config.json").resolve()
    parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "gladron" in parsed["mcpServers"]
    assert "--repo-root" in parsed["mcpServers"]["gladron"]["args"]


def test_two_tier_secret_scanner_hard_vs_soft() -> None:
    # HARD tier: fake AWS key & private key block -> blocked=True
    hard_diff = (
        "--- a/backend/app/config.py\n"
        "+++ b/backend/app/config.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+AWS_KEY = 'AKIA1234567890ABCDEF'\n"
        "+PRIV = '-----BEGIN PRIVATE KEY-----'\n"
    )
    hard_res = scan_diff_secrets(hard_diff, changed_files=["backend/app/config.py"])
    assert hard_res.blocked is True
    assert len(hard_res.hard_findings) == 2

    # SOFT tier: generic dummy key in tests/test_auth.py -> blocked=False with soft_warnings
    soft_diff = (
        "--- a/tests/test_auth.py\n"
        "+++ b/tests/test_auth.py\n"
        "@@ -1,1 +1,2 @@\n"
        '+api_key = "test-dummy-key-123"\n'
    )
    soft_res = scan_diff_secrets(soft_diff, changed_files=["tests/test_auth.py"])
    assert soft_res.blocked is False
    assert len(soft_res.soft_warnings) == 1
