"""V8.1 tests: AvenoxBeyin v3.28.2 upgrades, Brain MCP tools, Rust/C# indexing, cmd_filter & hooks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
from app.codemap.lsp_bridge import LspBridge, LspDiagnostic
from app.mcp_server.config_writer import write_workspace_mcp_config
from app.mcp_server.server import build_v8_core_server
from app.memory.brain_store import BrainStore
from app.memory.checkpoint import list_session_writes, run_session_checkpoint
from app.memory.lesson_store import LessonStore
from app.memory.passage_retriever import (
    PASSAGE_INDEX_DB,
    PassageRetriever,
    expand_terms_with_glossary,
    load_glossary,
    normalize_bilingual_text,
)
from scripts.hooks import cmd_filter, devbrain_hook


def test_avenox_v328_ascii_fastpath_glossary_bom_and_single_id_fallback(tmp_path: Path) -> None:
    assert normalize_bilingual_text("WFP_SubLayer-01") == "wfp_sublayer-01"
    assert normalize_bilingual_text("İstanbul Güncelleme Şifresi") == "istanbul guncelleme sifresi"

    brain_dir = tmp_path / ".devbrain"
    (brain_dir / "knowledge").mkdir(parents=True)
    # UTF-8 BOM glossary file (AvenoxBeyin v3.25 + v3.28.2)
    glossary_path = brain_dir / "knowledge" / "Glossary.md"
    glossary_path.write_bytes(
        b"\xef\xbb\xbf# Glossary\n\n"
        b"- wfp = appfirewall = firewall = guvenlik duvari\n"
        b"- nativeaot = avalonia = publishaot\n"
    )
    # Private note must not leak into glossary
    (brain_dir / "knowledge" / "Sozluk.md").write_text(
        "---\nvisibility: private\n---\n- secret = leak\n",
        encoding="utf-8",
    )

    groups = load_glossary([brain_dir])
    assert len(groups) == 2
    expanded = expand_terms_with_glossary(["firewall"], groups)
    assert "wfp" in expanded
    assert "appfirewall" in expanded
    assert "leak" not in expanded

    # Seed notes (one matching glossary target, one matching direct term)
    (brain_dir / "knowledge" / "wfp_notes.md").write_text(
        "# WFP Architecture\n\nUse FWPM_SESSION_FLAG_DYNAMIC for fail-open sublayers.\n",
        encoding="utf-8",
    )
    (brain_dir / "knowledge" / "etw_notes.md").write_text(
        "# ETW\n\nSingle kernel session with EVENT_TRACE_SYSTEM_LOGGER_MODE.\n",
        encoding="utf-8",
    )

    runtime_dir = brain_dir / ".runtime"
    retriever = PassageRetriever(runtime_dir / PASSAGE_INDEX_DB, [brain_dir])
    retriever.index_all()

    # Synonym query ("guvenlik duvari") finds WFP note via Glossary!
    syn_res = retriever.retrieve("guvenlik duvari", max_passages=4)
    assert any("wfp_notes.md" in hit.source_path for hit in syn_res.passages)

    # Single short identifier query ("ETW") finds ETW note reliably
    id_res = retriever.retrieve("ETW", max_passages=4)
    assert any("etw_notes.md" in hit.source_path for hit in id_res.passages)


def test_lesson_store_separated_runtime_dir_and_checkpoint_journal(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    brain_dir = repo / ".devbrain"
    runtime_dir = brain_dir / ".runtime"
    brain_dir.mkdir(parents=True)

    store = LessonStore(brain_dir, repo, db_dir=runtime_dir)
    assert store.db_path.parent == runtime_dir.resolve()
    assert not (brain_dir / "brain_v8.sqlite3").exists()

    rec = store.stage_candidate(
        slug="avalonia-aot-compiled-bindings",
        text="Always declare x:DataType on Avalonia DataTemplates when PublishAot=true.",
        session_id="sess-1",
        scope_globs=["apps/ui-avalonia/**"],
    )
    approved = store.approve_lesson(rec.slug)
    assert approved is not None and approved.status == "confirmed"

    mirror = store.sync_lessons_markdown()
    assert mirror == (brain_dir / "knowledge" / "Lessons.md").resolve()
    mirror_text = mirror.read_text(encoding="utf-8")
    assert "avalonia-aot-compiled-bindings" in mirror_text
    assert "PublishAot=true" in mirror_text

    # Checkpoint writes portable Markdown in .devbrain and JSONL write log in .runtime
    (brain_dir / "Threads.md").write_text(
        "# Threads\n\n## Active threads\n\n## Closed threads\n\n- Old closed item\n",
        encoding="utf-8",
    )
    brain = BrainStore(brain_dir)
    cp = run_session_checkpoint(
        brain=brain,
        session_id="sess-1",
        summary="Completed M0.1 capability probe cleanly.",
        milestone="M0.1",
        next_step="Run M0.2 WFP spike",
        open_threads=["Install protoc before M0.11"],
        owner="antigravity",
        runtime_dir=runtime_dir,
    )
    assert cp.revision == 1
    assert not cp.idempotent_noop
    assert (runtime_dir / "session_writes.jsonl").is_file()
    assert not (brain_dir / "session_writes.jsonl").exists()
    writes = list_session_writes(brain, session_id="sess-1", runtime_dir=runtime_dir)
    assert {w.rel_path for w in writes} >= {"Last-Session.md", "Threads.md", "Journal.md"}

    journal_text = (brain_dir / "Journal.md").read_text(encoding="utf-8")
    assert "`M0.1`: Completed M0.1 capability probe cleanly." in journal_text
    threads_text = (brain_dir / "Threads.md").read_text(encoding="utf-8")
    assert threads_text.index("Install protoc before M0.11") < threads_text.index("## Closed threads")


def test_v8_1_brain_mcp_tools_rust_cs_outlines_lsp_and_config_writer(tmp_path: Path) -> None:
    repo = tmp_path / "wardshell_mock"
    (repo / "crates" / "core" / "src").mkdir(parents=True)
    (repo / "apps" / "ui").mkdir(parents=True)
    (repo / "archive_refs").mkdir(parents=True)
    brain_dir = repo / ".devbrain"
    runtime_dir = brain_dir / ".runtime"

    rs_file = repo / "crates" / "core" / "src" / "lib.rs"
    rs_file.write_text(
        "use std::path::PathBuf;\n\n"
        "pub struct PolicyEngine;\n\n"
        "pub fn evaluate_grant(id: u64) -> bool {\n"
        "    id > 0\n"
        "}\n",
        encoding="utf-8",
    )
    cs_file = repo / "apps" / "ui" / "MainViewModel.cs"
    cs_file.write_text(
        "using System;\nnamespace Wardshell.Ui;\npublic sealed class MainViewModel {\n}\n",
        encoding="utf-8",
    )
    (repo / "archive_refs" / "legacy.rs").write_text("pub fn NtSuspendProcess() {}\n", encoding="utf-8")

    # HybridRetriever indexes .rs and .cs while skipping archive_refs/
    hr = HybridRetriever(runtime_dir / RETRIEVAL_INDEX_DB, repo)
    report = hr.sync_delta()
    assert report.total_indexed_files == 2
    hits = hr.retrieve("evaluate_grant PolicyEngine", top_k=5)
    assert any(h.path.endswith("lib.rs") for h in hits)
    assert not any("archive_refs" in h.path for h in hits)

    class _FakeBridge(LspBridge):
        async def file_diagnostics(self, rel_path: str) -> list[LspDiagnostic]:
            return [
                LspDiagnostic(
                    file=rel_path,
                    line=4,
                    col=1,
                    severity="warning",
                    code="unused",
                    message="unused variable",
                )
            ]

    fake_bridge = _FakeBridge(repo_root=repo)
    srv, _ = build_v8_core_server(
        repo_root=repo,
        brain_root=brain_dir,
        runtime_root=runtime_dir,
        lsp_bridge=fake_bridge,
        enable_brain_tools=True,
    )
    tools = asyncio.run(srv.list_tools())
    tool_names = {t.name for t in tools}
    assert {
        "gladron_search_code",
        "gladron_read_outline",
        "gladron_edit",
        "gladron_diagnostics",
        "gladron_query_output",
        "gladron_brain_recall",
        "gladron_brain_learn",
        "gladron_brain_checkpoint",
        "gladron_brain_status",
    } <= tool_names

    # Verify Rust & C# outline extraction + real LSP diagnostics + Brain MCP round-trip
    async def _exercise() -> None:
        rs_out = await srv.call_tool("gladron_read_outline", {"path": "crates/core/src/lib.rs"})
        assert "evaluate_grant" in str(rs_out)

        cs_out = await srv.call_tool("gladron_read_outline", {"path": "apps/ui/MainViewModel.cs"})
        assert "MainViewModel" in str(cs_out)

        diag_out = await srv.call_tool(
            "gladron_diagnostics",
            {"path": "crates/core/src/lib.rs", "severity": "warning"},
        )
        assert "unused variable" in str(diag_out)

        # PII / local user path is rejected fail-closed
        bad_learn = await srv.call_tool(
            "gladron_brain_learn",
            {"slug": "bad-path", "text": "Stored under C:\\Users\\alice\\secret.txt"},
        )
        assert "Rejected" in str(bad_learn)

        good_learn = await srv.call_tool(
            "gladron_brain_learn",
            {
                "slug": "sqlite-mc-dqs",
                "text": "Pin SQLITE_DQS=0 and PRAGMA trusted_schema=OFF for SQLite3MultipleCiphers.",
                "scope_globs": ["crates/core/storage/**"],
                "session_id": "s1",
                "promote": True,
            },
        )
        assert '"confirmed"' in str(good_learn)

        cp_out = await srv.call_tool(
            "gladron_brain_checkpoint",
            {
                "milestone": "M0.7",
                "summary": "Verified SQLite3MultipleCiphers encryption floor.",
                "next_step": "Start M0.8 workspace bootstrap",
                "open_threads": ["Verify protoc version"],
                "session_id": "s1",
            },
        )
        assert '"ok":true' in str(cp_out)

        recall_out = await srv.call_tool(
            "gladron_brain_recall",
            {"query": "SQLite3MultipleCiphers trusted_schema", "files": ["crates/core/storage/src/lib.rs"]},
        )
        assert "sqlite-mc-dqs" in str(recall_out)
        assert "M0.7" in str(recall_out)

        status_out = await srv.call_tool("gladron_brain_status", {})
        assert '"confirmed_lessons":1' in str(status_out)

    asyncio.run(_exercise())

    cfg_path = write_workspace_mcp_config(
        repo,
        brain_root=brain_dir,
        runtime_root=runtime_dir,
        pythonpath=Path(__file__).resolve().parents[1],
        project_id="wardshell",
        enable_brain_tools=True,
    )
    parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    entry = parsed["mcpServers"]["gladron"]
    assert "--enable-brain-tools" in entry["args"]
    assert "--runtime-root" in entry["args"]
    assert "PYTHONPATH" in entry["env"]


def test_cmd_filter_cargo_dotnet_and_devbrain_hooks(tmp_path: Path) -> None:
    cargo_raw = (
        "   Compiling serde v1.0.210\n"
        "   Compiling tokio v1.41.0\n"
        "   Finished `test` profile\n"
        "running 3 tests\n"
        "test foo::ok_one ... ok\n"
        "test foo::ok_two ... ok\n"
        "test foo::bad_case ... FAILED\n"
        "failures:\n"
        "---- foo::bad_case stdout ----\n"
        "thread 'foo::bad_case' panicked at src/lib.rs:42: assertion failed\n"
        "test result: FAILED. 2 passed; 1 failed; 0 ignored\n"
    )
    res_cargo = cmd_filter.compress_command_output("cargo test", cargo_raw, "", exit_code=101)
    assert "Compiling serde" not in res_cargo.text
    assert "ok_one ... ok" not in res_cargo.text
    assert "bad_case ... FAILED" in res_cargo.text
    assert "panicked at src/lib.rs:42" in res_cargo.text

    dotnet_raw = (
        "  Determining projects to restore...\n"
        "  All projects are up-to-date for restore.\n"
        "MSBuild version 17.12.0\n"
        "  Passed SomeTest [1 ms]\n"
        "MainViewModel.cs(14,9): error CS0103: The name 'Foo' does not exist\n"
        "Build FAILED.\n"
    )
    res_dotnet = cmd_filter.compress_command_output("dotnet build", dotnet_raw, "", exit_code=1)
    assert "Determining projects" not in res_dotnet.text
    assert "error CS0103" in res_dotnet.text
    assert "Build FAILED." in res_dotnet.text

    # DevBrain hooks: startup context once-per-conversation + archive_refs/git-push block
    brain_dir = tmp_path / ".devbrain"
    runtime_dir = brain_dir / ".runtime"
    brain_dir.mkdir(parents=True)
    (brain_dir / "Last-Session.md").write_text("# Last Session\nCompleted M0.1.\n", encoding="utf-8")
    (brain_dir / "policy.json").write_text(
        json.dumps({"forbidden_paths": ["archive_refs", "Wardshell Technical Architecture Study.md"]}),
        encoding="utf-8",
    )

    first = devbrain_hook.handle_pre_invocation(
        {"conversationId": "conv-1", "invocationNum": 0},
        brain_root=brain_dir,
        runtime_root=runtime_dir,
        client="antigravity",
    )
    assert "injectSteps" in first
    second = devbrain_hook.handle_pre_invocation(
        {"conversationId": "conv-1", "invocationNum": 0},
        brain_root=brain_dir,
        runtime_root=runtime_dir,
        client="antigravity",
    )
    assert second == {}

    blocked_legacy = devbrain_hook.handle_pre_tool_use(
        {"tool_name": "read_file", "tool_input": {"Path": "archive_refs/old_spec.md"}},
        brain_root=brain_dir,
    )
    assert blocked_legacy["decision"] == "deny"

    blocked_push = devbrain_hook.handle_pre_tool_use(
        {"tool_name": "run_command", "tool_input": {"CommandLine": "git push origin main"}},
        brain_root=brain_dir,
    )
    assert blocked_push["decision"] == "deny"

    allowed_spec = devbrain_hook.handle_pre_tool_use(
        {"tool_name": "read_file", "tool_input": {"Path": "docs/blueprint/INTERFACES.md"}},
        brain_root=brain_dir,
    )
    assert allowed_spec["decision"] == "allow"

    # Codex client schema emits hookSpecificOutput with hookEventName
    codex_start = devbrain_hook.handle_pre_invocation(
        {"session_id": "codex-1"},
        brain_root=brain_dir,
        runtime_root=runtime_dir,
        client="codex",
    )
    hso = codex_start.get("hookSpecificOutput")
    assert isinstance(hso, dict)
    assert hso.get("hookEventName") == "SessionStart"

    codex_deny = devbrain_hook.handle_pre_tool_use(
        {"tool_name": "bash", "tool_input": {"command": "git push origin main"}},
        brain_root=brain_dir,
        client="codex",
    )
    deny_hso = codex_deny.get("hookSpecificOutput")
    assert isinstance(deny_hso, dict)
    assert deny_hso.get("permissionDecision") == "deny"


def test_ts_sql_outlines_hybrid_retriever_and_playwright_pgtap_filters(tmp_path: Path) -> None:
    repo = tmp_path / "aiblockout_mock"
    (repo / "apps" / "extension" / "src").mkdir(parents=True)
    (repo / "supabase" / "migrations").mkdir(parents=True)
    (repo / ".output").mkdir(parents=True)
    (repo / ".wxt").mkdir(parents=True)
    (repo / "playwright-report").mkdir(parents=True)
    (repo / "test-results").mkdir(parents=True)
    (repo / "coverage").mkdir(parents=True)
    brain_dir = repo / ".devbrain"
    runtime_dir = brain_dir / ".runtime"

    ts_file = repo / "apps" / "extension" / "src" / "config.ts"
    ts_file.write_text(
        "export interface FilterConfig { enabled: boolean }\n"
        "export function loadFilterConfig(): FilterConfig {\n"
        "  return { enabled: true };\n"
        "}\n",
        encoding="utf-8",
    )
    sql_file = repo / "supabase" / "migrations" / "001_blocks.sql"
    sql_file.write_text(
        "create table public.user_personal_blocks (id uuid primary key);\n"
        "create or replace function public.enforce_personal_block_entitlement() returns trigger\n"
        "language plpgsql as $$ begin return new; end; $$;\n",
        encoding="utf-8",
    )
    # Build artifact directories must be ignored by HybridRetriever
    for skip_dir in (".output", ".wxt", "playwright-report", "test-results", "coverage"):
        (repo / skip_dir / "noise.ts").write_text("export function loadFilterConfig() {}\n", encoding="utf-8")

    hr = HybridRetriever(runtime_dir / RETRIEVAL_INDEX_DB, repo)
    report = hr.sync_delta()
    assert report.total_indexed_files == 2
    hits = hr.retrieve("enforce_personal_block_entitlement", top_k=5)
    assert any(h.path.endswith("001_blocks.sql") for h in hits)
    assert not any(".output" in h.path or ".wxt" in h.path for h in hits)

    srv, _ = build_v8_core_server(
        repo_root=repo,
        brain_root=brain_dir,
        runtime_root=runtime_dir,
        enable_brain_tools=True,
    )

    async def _check_outlines() -> None:
        ts_out = await srv.call_tool("gladron_read_outline", {"path": "apps/extension/src/config.ts"})
        assert "loadFilterConfig" in str(ts_out)
        sql_out = await srv.call_tool("gladron_read_outline", {"path": "supabase/migrations/001_blocks.sql"})
        assert "user_personal_blocks" in str(sql_out)
        assert "enforce_personal_block_entitlement" in str(sql_out)

    asyncio.run(_check_outlines())

    pgtap_raw = (
        "Applying migration 001_blocks.sql...\n"
        "ok 1 - user_personal_blocks exists\n"
        "ok 2 - RLS enabled\n"
        "not ok 3 - update policy allows owner\n"
        "ERROR: permission denied for table user_personal_blocks\n"
        "Files=1, Tests=3\n"
        "Result: FAIL\n"
    )
    res_pgtap = cmd_filter.compress_command_output("supabase test db", pgtap_raw, "", exit_code=1)
    assert "ok 1 - user_personal_blocks" not in res_pgtap.text
    assert "Applying migration" not in res_pgtap.text
    assert "not ok 3" in res_pgtap.text
    assert "permission denied" in res_pgtap.text

    pw_raw = (
        "Running 4 tests using 2 workers\n"
        "  ok 1 [chromium] > youtube.spec.ts:5:1 > blocks card (210ms)\n"
        "  1) [chromium] > shadow.spec.ts:12:1 > zero rem units\n"
        "    Error: expect(received).toBe(expected)\n"
        "  1 failed\n"
        "  3 passed (4.2s)\n"
    )
    res_pw = cmd_filter.compress_command_output("pnpm playwright test", pw_raw, "", exit_code=1)
    assert "ok 1 [chromium]" not in res_pw.text
    assert "Error: expect" in res_pw.text
    assert "1 failed" in res_pw.text
    assert "3 passed" in res_pw.text

    pnpm_raw = (
        "✓ config.test.ts (2 tests) 4ms\n"
        "PASS src/foo.test.ts\n"
        "FAIL src/bar.test.ts\n"
        "AssertionError: expected 1 to be 2\n"
    )
    res_pnpm = cmd_filter.compress_command_output("pnpm test", pnpm_raw, "", exit_code=1)
    assert "PASS src/foo" not in res_pnpm.text
    assert "AssertionError" in res_pnpm.text


def test_devbrain_hook_codex_hardening_git_c_push_patch_powershell_and_audit_bypass(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    brain_dir = tmp_path / ".devbrain"
    runtime_dir = brain_dir / ".runtime"
    brain_dir.mkdir(parents=True)
    (brain_dir / "Last-Session.md").write_text("# Last Session\nReady for M0.1.\n", encoding="utf-8")
    (brain_dir / "policy.json").write_text(
        json.dumps({"forbidden_paths": ["AI Content Filter Extension Architecture.md"]}),
        encoding="utf-8",
    )

    for cmd in (
        "git -C . push origin main",
        "git --work-tree=. push",
        "git --git-dir=.git push --tags",
    ):
        res = devbrain_hook.handle_pre_tool_use(
            {"tool_name": "bash", "tool_input": {"command": cmd}},
            brain_root=brain_dir,
            client="codex",
        )
        hso = res.get("hookSpecificOutput")
        assert isinstance(hso, dict) and hso.get("permissionDecision") == "deny", cmd

    ps_deny = devbrain_hook.handle_pre_tool_use(
        {
            "tool_name": "powershell",
            "tool_input": {"command": "Get-Content 'AI Content Filter Extension Architecture.md'"},
        },
        brain_root=brain_dir,
        client="codex",
    )
    ps_hso = ps_deny.get("hookSpecificOutput")
    assert isinstance(ps_hso, dict) and ps_hso.get("permissionDecision") == "deny"

    patch_deny = devbrain_hook.handle_pre_tool_use(
        {
            "tool_name": "apply_patch",
            "tool_input": {
                "patch": "*** Update File: AI Content Filter Extension Architecture.md\n@@\n-a\n+b\n"
            },
        },
        brain_root=brain_dir,
        client="codex",
    )
    patch_hso = patch_deny.get("hookSpecificOutput")
    assert isinstance(patch_hso, dict) and patch_hso.get("permissionDecision") == "deny"

    monkeypatch.setenv("GLADRON_INTERNAL_AUDIT", "1")
    bypass_start = devbrain_hook.handle_pre_invocation(
        {"session_id": "audit-1"},
        brain_root=brain_dir,
        runtime_root=runtime_dir,
        client="codex",
    )
    assert bypass_start == {}
    bypass_tool = devbrain_hook.handle_pre_tool_use(
        {"tool_name": "bash", "tool_input": {"command": "git -C . push origin main"}},
        brain_root=brain_dir,
        client="codex",
    )
    assert bypass_tool == {}
