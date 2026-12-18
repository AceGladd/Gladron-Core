"""Exhaustive 5-Tier Unlimited-Time Asynchronous Full-System Deep Scan Engine (V8-P7)."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.metadata
import json
import os
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import ConfigDict, Field

from app.core.ids import to_iso_z
from app.core.orchestrator import keep_system_awake
from app.core.types import FrozenModel
from app.doctor.checks_wiring import (
    run_stubcheck_probe,
    scan_backend_wiring,
    scan_frontend_backend_routes,
)

__all__ = [
    "DEEP_SCAN_LATEST_FILE",
    "DeepScanItemResult",
    "DeepScanManager",
    "DeepScanRunView",
    "DeepScanStatus",
    "DeepScanTier",
    "generate_fix_prompt_markdown",
    "run_cli_deep_scan",
]

DEEP_SCAN_LATEST_FILE: Final[str] = "deep_scan_latest.json"
_NO_WINDOW_FLAGS: Final[int] = (
    int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if sys.platform == "win32" else 0
)

DeepScanTier = Literal[
    "T1_WIRING",
    "T2_SUBSYSTEMS",
    "T3_LIBRARIES_TOOLS",
    "T4_CLI_HOOKS",
    "T5_LIVE_MODELS",
]
DeepScanStatus = Literal["PASS", "WARN", "FAIL", "SKIPPED"]

_PKG_IMPORT_MAP: Final[dict[str, str]] = {
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "websockets": "websockets",
    "pydantic": "pydantic",
    "sqlalchemy": "sqlalchemy",
    "alembic": "alembic",
    "httpx": "httpx",
    "watchdog": "watchdog",
    "keyring": "keyring",
    "windows-toasts": "windows_toasts",
    "pystray": "pystray",
    "pillow": "PIL",
    "mcp": "mcp",
    "tree-sitter": "tree_sitter",
    "tree-sitter-python": "tree_sitter_python",
    "tree-sitter-typescript": "tree_sitter_typescript",
    "playwright": "playwright",
    "psutil": "psutil",
    "packaging": "packaging",
    "jsonschema": "jsonschema",
}

_REQUIRED_BINARIES: Final[tuple[str, ...]] = ("git", "node", "npm", "ruff", "mypy", "pytest")
_OPTIONAL_BINARIES: Final[tuple[str, ...]] = (
    "bandit",
    "pip-audit",
    "graphify",
    "rtk",
    "pyright-langserver",
    "typescript-language-server",
)


class DeepScanItemResult(FrozenModel):
    """Single real input->output verification result inside a 5-Tier Deep Scan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    tier: DeepScanTier
    category: str
    title: str
    status: DeepScanStatus
    duration_ms: int = Field(default=0, ge=0)
    input_summary: str = ""
    output_summary: str = ""
    error_detail: str | None = None
    source_file: str | None = None
    fix_hint: str | None = None
    safe_auto_fixable: bool = False


class DeepScanRunView(FrozenModel):
    """Live or persisted snapshot of an asynchronous 5-Tier Deep Scan run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_id: str
    status: Literal["running", "completed", "cancelled", "failed"] = "running"
    started_at: str = Field(default_factory=lambda: to_iso_z(datetime.now(UTC)))
    finished_at: str | None = None
    elapsed_ms: int = Field(default=0, ge=0)
    completed_count: int = Field(default=0, ge=0)
    total_count: int = Field(default=0, ge=0)
    current_item: str = ""
    counts: dict[str, int] = Field(default_factory=lambda: {"pass": 0, "warn": 0, "fail": 0, "skipped": 0})
    results: list[DeepScanItemResult] = Field(default_factory=list)
    fix_prompt_markdown: str = ""


def _compute_counts(results: Sequence[DeepScanItemResult]) -> dict[str, int]:
    c = {"pass": 0, "warn": 0, "fail": 0, "skipped": 0}
    for r in results:
        key = r.status.lower()
        if key in c:
            c[key] += 1
    return c


def generate_fix_prompt_markdown(results: Sequence[DeepScanItemResult]) -> str:
    """Generate a crisp structured English repair prompt listing ONLY FAIL and WARN items."""
    broken = [r for r in results if r.status in ("FAIL", "WARN")]
    if not broken:
        return "All Deep Scan checks passed with 0 failures and 0 warnings."

    lines = [
        "# Gladron Core V8 Deep Scan — Broken & Warned Items Repair Prompt",
        "",
        "Fix ONLY the verified FAIL/WARN items listed below. Preserve all passing checks.",
        "",
    ]
    by_tier: dict[str, list[DeepScanItemResult]] = {}
    for item in broken:
        by_tier.setdefault(item.tier, []).append(item)

    for tier, items in by_tier.items():
        lines.append(f"## {tier} ({len(items)} item(s))")
        for it in items:
            lines.append(f"- **[{it.status}] `{it.id}` — {it.title}**")
            if it.source_file:
                lines.append(f"  - Source: `{it.source_file}`")
            if it.input_summary:
                lines.append(f"  - Input: {it.input_summary}")
            if it.output_summary:
                lines.append(f"  - Output: {it.output_summary}")
            if it.error_detail:
                lines.append(f"  - Error: `{it.error_detail[:400]}`")
            if it.fix_hint:
                lines.append(f"  - Fix Hint: {it.fix_hint}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _timed_probe(
    *,
    item_id: str,
    tier: DeepScanTier,
    category: str,
    title: str,
    source_file: str,
    input_summary: str,
    fix_hint: str,
    fn: Callable[[], tuple[DeepScanStatus, str, str | None]],
    safe_auto_fixable: bool = False,
) -> DeepScanItemResult:
    t0 = time.monotonic()
    try:
        st, out_sum, err = fn()
    except Exception as exc:
        st = "FAIL"
        out_sum = f"Raised {type(exc).__name__}"
        err = f"{type(exc).__name__}: {exc}"
    dur = int((time.monotonic() - t0) * 1000)
    return DeepScanItemResult(
        id=item_id,
        tier=tier,
        category=category,
        title=title,
        status=st,
        duration_ms=dur,
        input_summary=input_summary,
        output_summary=out_sum,
        error_detail=err,
        source_file=source_file,
        fix_hint=fix_hint if st != "PASS" else None,
        safe_auto_fixable=safe_auto_fixable,
    )


def _run_t2_subsystems(repo_root: Path) -> list[DeepScanItemResult]:
    """Execute all 16 isolated live input->output functional sandbox probes."""
    results: list[DeepScanItemResult] = []

    # 1. t2.brain.passage_retrieval
    def _p1() -> tuple[DeepScanStatus, str, str | None]:
        from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever

        with tempfile.TemporaryDirectory(prefix="gs_p1_") as td:
            root = Path(td)
            note = root / "DECISIONS.md"
            note.write_text("\ufeff# Decisions\n## ADR-0042\nSistem ADR-0042 aktif.\n", encoding="utf-8")
            priv = root / "SECRET_NOTE.md"
            priv.write_text("---\ngizli: evet\n---\n# Secret\nADR-0042 gizli.\n", encoding="utf-8")
            pr = PassageRetriever(root / PASSAGE_INDEX_DB, [root])
            pr.ensure_fresh_index()
            h1 = pr.retrieve("ADR-0042")
            h_ack = pr.retrieve("tamam")
            note.write_text("# Decisions\n## ADR-0042\nMutated on disk.\n", encoding="utf-8")
            h_stale = pr.retrieve("ADR-0042")
            no_priv = all("SECRET_NOTE" not in p.source_path for p in h1.passages)
            if (
                len(h1.passages) >= 1
                and no_priv
                and len(h_ack.passages) == 0
                and h_stale.stale_excluded_count >= 1
            ):
                return "PASS", "v3.22 hit=1, priv_blocked=True, ack=0, stale_excluded>=1", None
            return "FAIL", f"hit={len(h1.passages)}, ack={len(h_ack.passages)}", "Passage invariants failed"

    results.append(
        _timed_probe(
            item_id="t2.brain.passage_retrieval",
            tier="T2_SUBSYSTEMS",
            category="brain",
            title="Brain Passage Retrieval (TR/EN, ACK Gate, SHA-256 Freshness)",
            source_file="backend/app/memory/passage_retriever.py",
            input_summary="Index ADR-0042 note -> query 'ADR-0042', 'tamam', then mutate disk file",
            fix_hint="Check PassageRetriever tokenization, ACK gate, and SHA-256 freshness check.",
            fn=_p1,
        )
    )

    # 2. t2.brain.lesson_store_deadweight
    def _p2() -> tuple[DeepScanStatus, str, str | None]:
        from app.memory.lesson_store import LessonStore, SecretInLessonError

        with tempfile.TemporaryDirectory(prefix="gs_p2_") as td:
            root = Path(td)
            store = LessonStore(root / "brain", root / "repo")
            secret_blocked = False
            try:
                store.stage_candidate(slug="sec", text="key sk-1234567890abcdefghijklmnop", session_id="s1")
            except SecretInLessonError:
                secret_blocked = True
            for s in ("s1", "s2", "s3"):
                rec = store.stage_candidate(slug="l1", text="Always use pathlib", session_id=s)
            for _ in range(10):
                store.record_usage(rec.id, "injected")
            demoted = store.demote_dead_weight(window_days=30, min_injections=10)
            if secret_blocked and rec.status == "confirmed" and rec.id in demoted:
                return "PASS", "secret_blocked=True, 3-sess=confirmed, dead_weight=dormant", None
            return (
                "FAIL",
                f"secret={secret_blocked}, status={rec.status}, demoted={demoted}",
                "LessonStore check failed",
            )

    results.append(
        _timed_probe(
            item_id="t2.brain.lesson_store_deadweight",
            tier="T2_SUBSYSTEMS",
            category="brain",
            title="Brain LessonStore (Secret Gate, 3-Session Confirm, Dead-Weight)",
            source_file="backend/app/memory/lesson_store.py",
            input_summary="Stage secret + 3-session lesson + 10 zero-citation injections",
            fix_hint="Inspect LessonStore secret redaction, promotion gate, and demote_dead_weight.",
            fn=_p2,
        )
    )

    # 3. t2.brain.memory_audit
    def _p3() -> tuple[DeepScanStatus, str, str | None]:
        from app.memory.brain_store import BrainStore
        from app.memory.memory_audit import audit_brain_memory

        with tempfile.TemporaryDirectory(prefix="gs_p3_") as td:
            root = Path(td)
            brain = BrainStore(root / "brain")
            brain.scaffold()
            (brain.root / "Rules.md").write_text(
                "# Rules\n- Auth \u00e7al\u0131\u015f\u0131yor.\n- Auth bozuk.\n- See [[MissingLink]].\n",
                encoding="utf-8",
            )
            rep = audit_brain_memory(root, brain, strict=True)
            kinds = {f.kind for f in rep.findings}
            if "status_contradiction" in kinds and "broken_reference" in kinds:
                return "PASS", f"detected={sorted(kinds)}", None
            return "FAIL", f"detected={sorted(kinds)}", "Expected status_contradiction and broken_reference"

    results.append(
        _timed_probe(
            item_id="t2.brain.memory_audit",
            tier="T2_SUBSYSTEMS",
            category="brain",
            title="Deterministic TR/EN Memory Contradiction & Link Auditor",
            source_file="backend/app/memory/memory_audit.py",
            input_summary="Contradictory TR rules + [[MissingLink]]",
            fix_hint="Check audit_brain_memory polarity tokens and wikilink checks.",
            fn=_p3,
        )
    )

    # 4. t2.brain.checkpoint_selftest
    def _p4() -> tuple[DeepScanStatus, str, str | None]:
        from app.memory.brain_selftest import run_brain_selftest
        from app.memory.brain_store import BrainStore
        from app.memory.checkpoint import run_session_checkpoint

        with tempfile.TemporaryDirectory(prefix="gs_p4_") as td:
            root = Path(td)
            brain = BrainStore(root / "brain")
            brain.scaffold()
            c1 = run_session_checkpoint(brain=brain, session_id="s1", summary="Done", open_threads=["T1"])
            c2 = run_session_checkpoint(brain=brain, session_id="s1", summary="Done", open_threads=["T1"])
            st = run_brain_selftest(brain=brain, repo_root=root, persist_baseline=False)
            if not c1.idempotent_noop and c2.idempotent_noop and st.controls_missed == 0:
                return "PASS", f"idempotent=True, controls_missed={st.controls_missed}", None
            return (
                "FAIL",
                f"c2_noop={c2.idempotent_noop}, missed={st.controls_missed}",
                "Checkpoint/SelfTest failed",
            )

    results.append(
        _timed_probe(
            item_id="t2.brain.checkpoint_selftest",
            tier="T2_SUBSYSTEMS",
            category="brain",
            title="Idempotent Session Checkpoint & Brain Retrieval Self-Test",
            source_file="backend/app/memory/checkpoint.py",
            input_summary="Double checkpoint + negative-control self-test",
            fix_hint="Inspect run_session_checkpoint digest dedup and run_brain_selftest.",
            fn=_p4,
        )
    )

    # 5. t2.context.refold_cachelint
    def _p5() -> tuple[DeepScanStatus, str, str | None]:
        from app.llm.types import LLMMessage
        from app.memory.context_builder import (
            BatchCompactionPolicy,
            HistoryTurn,
            compile_cache_stable_prompt,
            lint_zone_a_prefix,
        )

        pol = BatchCompactionPolicy(
            trigger_tokens=50_000, target_tokens=1_000, keep_recent_turns=2, fold_cadence_k=8
        )
        hist = [HistoryTurn(role="user", content=f"Turn {i}", message_id=f"m{i}") for i in range(1, 9)]
        p7, _ = compile_cache_stable_prompt(
            zone_a_system="## Active rules\n- Pure.\n",
            history=hist[:7],
            current_tail=LLMMessage(role="user", content="go"),
            policy=pol,
        )
        p8, _ = compile_cache_stable_prompt(
            zone_a_system="## Active rules\n- Pure.\n",
            history=hist,
            current_tail=LLMMessage(role="user", content="go"),
            policy=pol,
        )
        lint = lint_zone_a_prefix("## Active rules\n- ts 2026-11-24T00:00:00Z\n")
        if p7.prefix_stable and p8.compaction_performed and not lint.ok:
            return "PASS", "turns_1_7_stable=True, turn_8_folded=True, cachelint_caught_ts=True", None
        return (
            "FAIL",
            f"p7={p7.prefix_stable}, p8={p8.compaction_performed}, lint={lint.ok}",
            "ReFold/CacheLint failed",
        )

    results.append(
        _timed_probe(
            item_id="t2.context.refold_cachelint",
            tier="T2_SUBSYSTEMS",
            category="brain",
            title="ReFold K=8 Prefix-Cache Stability & CacheLint",
            source_file="backend/app/memory/context_builder.py",
            input_summary="Turns 1..8 through compile_cache_stable_prompt + ISO timestamp lint",
            fix_hint="Verify ReFold cadence K=8 and lint_zone_a_prefix patterns.",
            fn=_p5,
        )
    )

    # 6. t2.retrieval.hybrid_eval
    def _p6() -> tuple[DeepScanStatus, str, str | None]:
        import gc

        from app.benchmark.retrieval_eval import evaluate_git_retrieval
        from app.codemap.hybrid_retriever import HybridRetriever

        with tempfile.TemporaryDirectory(prefix="gs_p6_", ignore_cleanup_errors=True) as td:
            root = Path(td)
            (root / "auth_service.py").write_text(
                "def verify_jwt_token(tok: str) -> bool:\n    return bool(tok)\n",
                encoding="utf-8",
            )
            hr = HybridRetriever(root / "idx.sqlite3", root)
            hr.sync_delta()
            hits = hr.retrieve("verify_jwt_token", top_k=5)
            found = any("auth_service.py" in h.path for h in hits)
            ev = evaluate_git_retrieval(root, hr, limit=5, k=5)
            del hr
            gc.collect()
            if found and ev.indexed_files >= 1:
                return "PASS", f"hits={len(hits)}, indexed={ev.indexed_files}", None
            return "FAIL", f"found={found}, indexed={ev.indexed_files}", "HybridRetriever miss"

    results.append(
        _timed_probe(
            item_id="t2.retrieval.hybrid_eval",
            tier="T2_SUBSYSTEMS",
            category="brain",
            title="HybridRetriever + Retrieval Benchmark Eval",
            source_file="backend/app/benchmark/retrieval_eval.py",
            input_summary="Synthetic Python repo -> HybridRetriever + evaluate_retrieval",
            fix_hint="Inspect HybridRetriever FTS5 indexing and evaluate_retrieval.",
            fn=_p6,
        )
    )

    # 7. t2.codemap.treesitter
    def _p7() -> tuple[DeepScanStatus, str, str | None]:
        import tree_sitter
        import tree_sitter_python
        import tree_sitter_typescript

        py_parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_python.language()))
        ts_parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_typescript.language_typescript()))
        py_tree = py_parser.parse(b"def greet(name: str) -> str:\n    return name\n")
        ts_tree = ts_parser.parse(b"export function greet(name: string): string { return name; }\n")
        if not py_tree.root_node.has_error and not ts_tree.root_node.has_error:
            return (
                "PASS",
                f"py_nodes={py_tree.root_node.child_count}, ts_nodes={ts_tree.root_node.child_count}",
                None,
            )
        return "FAIL", "tree-sitter reported parse error", "Tree-sitter grammar failed on valid snippet"

    results.append(
        _timed_probe(
            item_id="t2.codemap.treesitter",
            tier="T2_SUBSYSTEMS",
            category="codemap",
            title="Tree-Sitter Multi-Language AST Parsing (Python + TypeScript)",
            source_file="backend/app/codemap/builtin_python.py",
            input_summary="Parse valid Python and TypeScript functions via tree-sitter",
            fix_hint="Verify tree-sitter, tree-sitter-python, and tree-sitter-typescript wheels.",
            fn=_p7,
        )
    )

    # 8. t2.mcp.server_and_edit
    def _p8() -> tuple[DeepScanStatus, str, str | None]:
        from app.core.edit_engine import apply_edit, line_tag
        from app.mcp_server.server import build_v8_core_server
        from app.memory.context_builder import estimate_tokens

        with tempfile.TemporaryDirectory(prefix="gs_p8_") as td:
            root = Path(td)
            f = root / "sample.py"
            f.write_text("x = 1\ny = 2\n", encoding="utf-8")
            srv, _bridge = build_v8_core_server(repo_root=root, brain_root=root / "brain")
            tools = asyncio.run(srv.list_tools())
            schema_tok = estimate_tokens(
                json.dumps(
                    [{"n": t.name, "d": t.description, "s": getattr(t, "input_schema", {})} for t in tools]
                )
            )
            tag1 = line_tag("x = 1")
            ok_ed = apply_edit(
                root, "sample.py", "hashline", {"edits": [{"anchor": f"1#{tag1}", "replacement": "x = 42"}]}
            )
            bad_ed = apply_edit(
                root, "sample.py", "str_replace", {"target": "x = 42", "replacement": "x = ("}
            )
            if len(tools) == 5 and schema_tok <= 2200 and ok_ed.ok and bad_ed.syntax_reverted:
                return "PASS", f"eager_tools=5, schema_tok={schema_tok}, syntax_revert=True", None
            return (
                "FAIL",
                f"tools={len(tools)}, tok={schema_tok}, ok={ok_ed.ok}",
                "MCP/edit_engine invariant failed",
            )

    results.append(
        _timed_probe(
            item_id="t2.mcp.server_and_edit",
            tier="T2_SUBSYSTEMS",
            category="mcp",
            title="5-Tool Eager MCP Server + gladron_edit + LspBridge",
            source_file="backend/app/mcp_server/server.py",
            input_summary="Build V8 MCP server + Hashline edit + broken-syntax auto-revert",
            fix_hint="Verify build_v8_core_server tool count <=5 and schema <=2200 tokens.",
            fn=_p8,
        )
    )

    # 9. t2.externalizer.fts5
    def _p9() -> tuple[DeepScanStatus, str, str | None]:
        from app.core.output_externalizer import OutputExternalizer

        with tempfile.TemporaryDirectory(prefix="gs_p9_", ignore_cleanup_errors=True) as td:
            ext = OutputExternalizer(Path(td) / "out.sqlite3")
            lines = [f"line {i:04d} status=ok payload_padding=abcdefghij" for i in range(250)]
            lines[140] = "NEEDLE_TOKEN_9981 failed in worker"
            res = ext.maybe_externalize("\n".join(lines), label="probe")
            q = ext.query(res.output_id or "", "NEEDLE_TOKEN_9981")
            if res.externalized and len(q.hits) >= 1 and "NEEDLE_TOKEN_9981" in q.hits[0].content:
                return "PASS", f"stub_len={len(res.text)}, hits={len(q.hits)}", None
            return "FAIL", f"ext={res.externalized}, hits={len(q.hits)}", "FTS5 externalizer failed"

    results.append(
        _timed_probe(
            item_id="t2.externalizer.fts5",
            tier="T2_SUBSYSTEMS",
            category="mcp",
            title="SQLite FTS5 Large-Output Externalizer (>4 KB)",
            source_file="backend/app/core/output_externalizer.py",
            input_summary="Spill 8 KB log -> query NEEDLE_TOKEN_9981 via FTS5",
            fix_hint="Check OutputExternalizer FTS5 indexing and query sanitization.",
            fn=_p9,
        )
    )

    # 10. t2.hooks.firewall_subprocess
    def _p10() -> tuple[DeepScanStatus, str, str | None]:
        from scripts.hooks.cmd_filter import compress_command_output

        hook_script = repo_root / "backend" / "scripts" / "hooks" / "agy_pre_tool_guard.py"
        with tempfile.TemporaryDirectory(prefix="gs_p10_") as td:
            env = {
                **dict(os.environ),
                "GLADRON_HOOK_STATE_DIR": td,
                "GLADRON_PROJECT_ROOT": td,
                "GLADRON_DISALLOW_SUBAGENTS": "1",
            }
            payload = ("\ufeff" + json.dumps({"tool_name": "invoke_subagent", "tool_input": {}})).encode(
                "utf-8"
            )
            proc = subprocess.run(  # noqa: S603  # nosec B603
                [sys.executable, str(hook_script)],
                input=payload,
                capture_output=True,
                env=env,
                timeout=15,
                check=False,
                creationflags=_NO_WINDOW_FLAGS,
            )
            parsed = json.loads(proc.stdout.decode("utf-8")) if proc.stdout else {}
            comp = compress_command_output("pytest", ("." * 40 + "\n") * 25 + "FAILED t.py::x\n", "", 1)
            if proc.returncode == 0 and parsed.get("decision") == "deny" and comp.savings_pct >= 50.0:
                return "PASS", f"bom_hook_deny=True, pytest_savings={comp.savings_pct}%", None
            return "FAIL", f"rc={proc.returncode}, out={parsed}", "Hook firewall subprocess failed"

    results.append(
        _timed_probe(
            item_id="t2.hooks.firewall_subprocess",
            tier="T2_SUBSYSTEMS",
            category="hooks",
            title="Windows-Hardened Antigravity Hook Firewall & Shell Compressor",
            source_file="backend/scripts/hooks/agy_pre_tool_guard.py",
            input_summary="Pipe UTF-8 BOM JSON to agy_pre_tool_guard.py + compress pytest output",
            fix_hint="Check hook script BOM handling and cmd_filter compression.",
            fn=_p10,
        )
    )

    # 11. t2.watchdog.ndjson_abort
    def _p11() -> tuple[DeepScanStatus, str, str | None]:
        from app.workers.stream_watchdog import StreamJsonWatchdog, WatchdogAbortedError

        wd = StreamJsonWatchdog()
        ev = json.dumps({"type": "tool_call", "tool": "grep_search", "args": {"q": "loop"}})
        wd.feed_line(ev)
        wd.feed_line(ev)
        try:
            wd.feed_line(ev)
        except WatchdogAbortedError as exc:
            if exc.event.reason_code == "LOOP_DETECTED":
                return "PASS", "reason_code=LOOP_DETECTED", None
        return "FAIL", "Did not abort on 3x identical loop", "StreamJsonWatchdog failed to trip"

    results.append(
        _timed_probe(
            item_id="t2.watchdog.ndjson_abort",
            tier="T2_SUBSYSTEMS",
            category="watchdog",
            title="Out-of-Band StreamJsonWatchdog Loop Abort",
            source_file="backend/app/workers/stream_watchdog.py",
            input_summary="Feed 3 identical tool_call NDJSON events",
            fix_hint="Verify StreamJsonWatchdog LOOP_DETECTED threshold.",
            fn=_p11,
        )
    )

    # 12. t2.verify.hardening_secrets
    def _p12() -> tuple[DeepScanStatus, str, str | None]:
        from app.core.verify_hardening import detect_reward_hacking, scan_diff_secrets

        diff = (
            "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -1,1 +1,3 @@\n"
            "+assert True\n"
            "+AWS='AKIA1234567890ABCDEF'\n"
            '+api_key = "test-dummy-val"\n'
        )
        tamper = detect_reward_hacking(diff, ["tests/test_x.py"])
        sec = scan_diff_secrets(diff, changed_files=["tests/test_x.py"])
        if tamper and sec.blocked and len(sec.soft_warnings) == 1:
            return (
                "PASS",
                f"tamper={len(tamper)}, hard={len(sec.hard_findings)}, soft={len(sec.soft_warnings)}",
                None,
            )
        return "FAIL", f"tamper={len(tamper)}, blocked={sec.blocked}", "Verify hardening check failed"

    results.append(
        _timed_probe(
            item_id="t2.verify.hardening_secrets",
            tier="T2_SUBSYSTEMS",
            category="verify",
            title="Anti-Reward-Hacking & Two-Tier Secret Scanner (HARD/SOFT)",
            source_file="backend/app/core/verify_hardening.py",
            input_summary="Synthetic diff with assert True, HARD AWS key, and SOFT test fixture",
            fix_hint="Check detect_reward_hacking and scan_diff_secrets patterns.",
            fn=_p12,
        )
    )

    # 13. t2.preflight.fail_closed
    def _p13() -> tuple[DeepScanStatus, str, str | None]:
        from app.core.preflight import PreflightBlockedError, run_preflight_check

        with tempfile.TemporaryDirectory(prefix="gs_p13_") as td:
            missing = Path(td) / "does_not_exist"
            pf = run_preflight_check(repo_root=missing)
            err = PreflightBlockedError(pf)
            if not pf.ok and err.to_payload()["tokens_spent"] == 0:
                return "PASS", f"blocked=True, tokens_spent=0, failed={len(pf.failed_critical)}", None
            return "FAIL", f"ok={pf.ok}", "Preflight did not fail closed on missing repo"

    results.append(
        _timed_probe(
            item_id="t2.preflight.fail_closed",
            tier="T2_SUBSYSTEMS",
            category="verify",
            title="Fail-Closed Zero-Token Pre-Flight Circuit Breaker",
            source_file="backend/app/core/preflight.py",
            input_summary="Run run_preflight_check against nonexistent repo path",
            fix_hint="Verify run_preflight_check blocks with tokens_spent=0.",
            fn=_p13,
        )
    )

    # 14. t2.orchestrator.batcher_hydrator
    def _p14() -> tuple[DeepScanStatus, str, str | None]:
        from app.core.module_dossier import build_module_dossier
        from app.core.task_batcher import BatchableModule, CacheTTLScheduler, TaskBatcher
        from app.git.worktree_hydrator import WorktreeHydrator

        with tempfile.TemporaryDirectory(prefix="gs_p14_") as td:
            root = Path(td)
            (root / "a.py").write_text("def fn() -> int:\n    return 1\n", encoding="utf-8")
            batches = TaskBatcher().build_batches(
                [
                    BatchableModule(id="m1", allowed_paths=["a.py"]),
                    BatchableModule(id="m2", allowed_paths=["b.py"]),
                ]
            )
            sched = CacheTTLScheduler()
            picked = sched.pick_next_batch("p1", batches)
            dos = build_module_dossier(root, "Mod", 1, ["a.py"])
            env = WorktreeHydrator(root).hydrate(root / "wt0", slot_index=0)
            if picked is not None and "def fn" in dos and env.port_base >= 18000:
                return "PASS", f"batches={len(batches)}, port_base={env.port_base}", None
            return "FAIL", "Batcher/hydrator/dossier check failed", "Orchestrator scale probe failed"

    results.append(
        _timed_probe(
            item_id="t2.orchestrator.batcher_hydrator",
            tier="T2_SUBSYSTEMS",
            category="orchestrator",
            title="DAG TaskBatcher, CacheTTLScheduler, ModuleDossier & WorktreeHydrator",
            source_file="backend/app/core/task_batcher.py",
            input_summary="2 sibling modules + dossier + worktree hydration dry-run",
            fix_hint="Check TaskBatcher, CacheTTLScheduler, and WorktreeHydrator.",
            fn=_p14,
        )
    )

    # 15. t2.storage.sqlite_alembic_eventlog
    def _p15() -> tuple[DeepScanStatus, str, str | None]:
        import sqlite3

        from app.core.event_log import EventLog
        from app.core.redactor import Redactor
        from app.core.security import SecretVault
        from app.db.base import Base
        from app.db.session import make_engine, make_session_factory, session_scope

        class _ProbeKeyring:
            def __init__(self) -> None:
                self._store: dict[tuple[str, str], str] = {}

            def get_password(self, service: str, username: str) -> str | None:
                return self._store.get((service, username))

            def set_password(self, service: str, username: str, password: str) -> None:
                self._store[(service, username)] = password

            def delete_password(self, service: str, username: str) -> None:
                self._store.pop((service, username), None)

        with tempfile.TemporaryDirectory(prefix="gs_p15_") as td:
            root = Path(td)
            db_path = root / "probe.db"
            engine = make_engine(db_path)
            Base.metadata.create_all(engine)
            sf = make_session_factory(engine)
            redactor = Redactor()
            el = EventLog(root / "events", redactor)
            with session_scope(sf) as db:
                el.append(db, project_id="p1", type="probe", payload={"ok": True})
            engine.dispose()
            conn = sqlite3.connect(str(db_path))
            try:
                chk = conn.execute("PRAGMA integrity_check").fetchone()
            finally:
                conn.close()
            probe_kr: Any = _ProbeKeyring()
            vault = SecretVault(
                index_path=root / "vault_index.json",
                backend=probe_kr,
                trusted_backend_names=frozenset({"_ProbeKeyring"}),
                redactor=redactor,
            )
            vault.set("probe_key", "probe_val_123")
            val_ok = vault.get("probe_key") == "probe_val_123"
            if chk and str(chk[0]).lower() == "ok" and val_ok:
                return "PASS", "sqlite_integrity=ok, event_log=ok, vault_roundtrip=ok", None
            return "FAIL", f"chk={chk}, vault={val_ok}", "Storage/Vault probe failed"

    results.append(
        _timed_probe(
            item_id="t2.storage.sqlite_alembic_eventlog",
            tier="T2_SUBSYSTEMS",
            category="storage",
            title="SQLite Integrity, Hash-Chained EventLog & SecretVault Round-Trip",
            source_file="backend/app/db/session.py",
            input_summary="Create DB, append EventLog, PRAGMA integrity_check, SecretVault set/get",
            fix_hint="Check SQLite schema, EventLog, and SecretVault DPAPI/fallback.",
            fn=_p15,
        )
    )

    # 16. t2.winapi.job_sleep
    def _p16() -> tuple[DeepScanStatus, str, str | None]:
        from app.core.winapi import JobObject, is_windows, prevent_system_sleep

        with prevent_system_sleep():
            if is_windows():
                job = JobObject(kill_on_close=True)
                job.close()
        return "PASS", f"is_windows={is_windows()}, job_and_sleep_lock=ok", None

    results.append(
        _timed_probe(
            item_id="t2.winapi.job_sleep",
            tier="T2_SUBSYSTEMS",
            category="winapi",
            title="Windows JobObject & prevent_system_sleep Lifecycle",
            source_file="backend/app/core/winapi.py",
            input_summary="Create/close JobObject + acquire/release prevent_system_sleep",
            fix_hint="Inspect ctypes kernel32 bindings in backend/app/core/winapi.py.",
            fn=_p16,
        )
    )

    return results


_OPTIONAL_BINARY_FALLBACKS: Final[dict[str, str]] = {
    "graphify": "built-in AST codemap provider active",
    "rtk": "built-in output_proxy stdout filter active",
    "pyright-langserver": "built-in CodeGraph/tree-sitter LSP fallback active",
    "typescript-language-server": "built-in CodeGraph/tree-sitter LSP fallback active",
}


def _resolve_binary_version_cmd(bin_name: str, repo_root: Path) -> list[str] | None:
    """Resolve an executable command prefix for a T3 binary check across PATH and Gladron managed dirs."""
    if bin_name == "graphify":
        from app.codemap.graphify_provider import (
            _is_graphify_candidate_runnable,
            resolve_graphify_command_prefix,
        )

        tools_dir = repo_root / ".gladron" / "tools"
        prefix = resolve_graphify_command_prefix(
            tools_dir=tools_dir if tools_dir.is_dir() else None,
            repo_root=repo_root,
            verify=True,
        )
        if _is_graphify_candidate_runnable(prefix, cwd=repo_root):
            return [*prefix, "--version"]
        return None

    if bin_name == "rtk":
        from app.workers.output_proxy import detect_rtk_binary

        tools_dir = repo_root / ".gladron" / "tools"
        rtk_path = detect_rtk_binary(tools_dir if tools_dir.is_dir() else None)
        if rtk_path is not None:
            return [str(rtk_path), "--version"]

    if bin_name == "pyright-langserver":
        from app.codemap.lsp_bridge import discover_language_server

        lsp_cmd = discover_language_server("python")
        if lsp_cmd is not None:
            return [lsp_cmd[0], "--version"]
        for cand_name in ("basedpyright-langserver.exe", "pyright-langserver.exe"):
            venv_cand = repo_root / "backend" / ".venv" / "Scripts" / cand_name
            if venv_cand.is_file():
                return [str(venv_cand), "--version"]
        return None

    if bin_name == "typescript-language-server":
        from app.codemap.lsp_bridge import discover_language_server

        lsp_cmd = discover_language_server("typescript")
        if lsp_cmd is not None:
            return [lsp_cmd[0], "--version"]

    found = shutil.which(bin_name)
    if not found:
        venv_cand = repo_root / "backend" / ".venv" / "Scripts" / f"{bin_name}.exe"
        if venv_cand.is_file():
            found = str(venv_cand)
    if found:
        return [found, "--version"]
    return None


def _build_t3_probes(
    repo_root: Path,
) -> list[tuple[str, Callable[[], DeepScanItemResult]]]:
    """Build per-item probes for every locked Python library and external CLI binary."""
    probes: list[tuple[str, Callable[[], DeepScanItemResult]]] = []
    lock_path = repo_root / "tech-lock.json"
    locked_pkgs: dict[str, str] = {}
    if lock_path.is_file():
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
            for comp in data.get("components", []):
                if isinstance(comp, dict) and comp.get("kind") == "python-package":
                    cid = str(comp.get("id") or "").strip().lower()
                    pinned = str(comp.get("pinned") or "").strip()
                    if cid:
                        locked_pkgs[cid] = pinned
        except (OSError, json.JSONDecodeError):
            locked_pkgs = {}

    for pkg_name, import_name in sorted(_PKG_IMPORT_MAP.items()):
        pinned = locked_pkgs.get(pkg_name, "")
        title = f"Python Library: {pkg_name}"

        def _make_lib_runner(
            p: str = pkg_name,
            mod: str = import_name,
            pin: str = pinned,
            t: str = title,
        ) -> DeepScanItemResult:
            def _lib_probe() -> tuple[DeepScanStatus, str, str | None]:
                importlib.import_module(mod)
                try:
                    ver = importlib.metadata.version(p)
                except importlib.metadata.PackageNotFoundError:
                    ver = "installed"
                ver_note = f"version={ver}" + (f" (locked={pin})" if pin else "")
                return "PASS", ver_note, None

            return _timed_probe(
                item_id=f"t3.lib.{p.replace('-', '_')}",
                tier="T3_LIBRARIES_TOOLS",
                category="library",
                title=t,
                source_file="tech-lock.json",
                input_summary=f"import {mod} + version check",
                fix_hint=f"Install or repair {p} inside backend/.venv.",
                fn=_lib_probe,
            )

        probes.append((title, _make_lib_runner))

    for bin_name, required in [
        *[(b, True) for b in _REQUIRED_BINARIES],
        *[(b, False) for b in _OPTIONAL_BINARIES],
    ]:
        title = f"Binary Tool: {bin_name}" + (" (optional)" if not required else "")

        def _make_bin_runner(
            b: str = bin_name,
            req: bool = required,
            t: str = title,
        ) -> DeepScanItemResult:
            def _bin_probe() -> tuple[DeepScanStatus, str, str | None]:
                cmd = _resolve_binary_version_cmd(b, repo_root)
                if cmd is None:
                    if req:
                        return "FAIL", "not found on PATH", f"Required binary {b!r} not found"
                    fallback = _OPTIONAL_BINARY_FALLBACKS.get(b)
                    note = (
                        f"not installed (optional; {fallback})"
                        if fallback
                        else "not installed (optional)"
                    )
                    return "SKIPPED", note, None
                proc = subprocess.run(  # noqa: S603  # nosec B603
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                    creationflags=_NO_WINDOW_FLAGS,
                )
                first_line = (
                    (proc.stdout or proc.stderr or "").splitlines()[0].strip()
                    if (proc.stdout or proc.stderr)
                    else ""
                )
                if proc.returncode == 0:
                    return "PASS", first_line[:120] or f"resolved: {cmd[0]}", None
                return (
                    ("FAIL" if req else "WARN"),
                    first_line[:120],
                    f"{b} --version exited {proc.returncode}",
                )

            return _timed_probe(
                item_id=f"t3.bin.{b.replace('-', '_')}",
                tier="T3_LIBRARIES_TOOLS",
                category="binary",
                title=t,
                source_file="backend/app/doctor/deep_scan.py",
                input_summary=f"{b} --version",
                fix_hint=f"Install {b} and ensure it is on PATH.",
                fn=_bin_probe,
            )

        probes.append((title, _make_bin_runner))
    return probes


def _build_t4_probes(
    repo_root: Path,
) -> list[tuple[str, Callable[[], DeepScanItemResult]]]:
    """Tier 4: Antigravity CLI (agy.EXE) binary, flags, quota semantics, and hooks/MCP JSON."""
    from app.llm.providers.antigravity_cli import probe_agy_quota, resolve_agy_binary

    def _run_agy() -> DeepScanItemResult:
        def _agy_probe() -> tuple[DeepScanStatus, str, str | None]:
            binary = resolve_agy_binary()
            if binary is None:
                return "WARN", "agy.EXE not found on host", "Antigravity CLI not installed on PATH"
            help_proc = subprocess.run(  # noqa: S603  # nosec B603
                [binary, "--help"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
                creationflags=_NO_WINDOW_FLAGS,
            )
            help_text = f"{help_proc.stdout}\n{help_proc.stderr}"
            needed = ("--add-dir", "--output-format", "--input-format", "--effort", "--mode", "--settings")
            missing = [flag for flag in needed if flag not in help_text]
            if missing:
                return "FAIL", f"binary={binary}", f"Missing verified agy flags: {', '.join(missing)}"
            return "PASS", f"binary={binary}; all 6 V8 flags verified", None

        return _timed_probe(
            item_id="t4.cli.agy_protocol",
            tier="T4_CLI_HOOKS",
            category="cli",
            title="Antigravity CLI (agy.EXE) Binary & Native V8 Flags",
            source_file="backend/app/llm/providers/antigravity_cli.py",
            input_summary="resolve_agy_binary() + agy --help flag verification",
            fix_hint="Install or update Antigravity CLI >= 1.5.14.",
            fn=_agy_probe,
        )

    def _run_quota() -> DeepScanItemResult:
        def _quota_probe() -> tuple[DeepScanStatus, str, str | None]:
            q = probe_agy_quota(None)
            if q.status == "unknown" and q.stale:
                return "PASS", f"status={q.status} (Unknown-Not-Empty verified)", None
            return "FAIL", f"status={q.status}", "Quota probe violated Unknown-Not-Empty contract"

        return _timed_probe(
            item_id="t4.cli.quota_semantics",
            tier="T4_CLI_HOOKS",
            category="cli",
            title="Zero-Quota Pre-Flight (limit Unknown-Not-Empty Semantics)",
            source_file="backend/app/llm/providers/antigravity_cli.py",
            input_summary="probe_agy_quota(None)",
            fix_hint="Ensure probe_agy_quota reports unknown rather than 0% on missing data.",
            fn=_quota_probe,
        )

    def _run_hooks_cfg() -> DeepScanItemResult:
        def _hooks_cfg_probe() -> tuple[DeepScanStatus, str, str | None]:
            from app.core.preflight import _check_hooks_and_mcp_integrity

            chk = _check_hooks_and_mcp_integrity(repo_root)
            if chk.ok:
                return "PASS", chk.detail, None
            return "FAIL", chk.detail, chk.fix_action

        return _timed_probe(
            item_id="t4.hooks.config_integrity",
            tier="T4_CLI_HOOKS",
            category="hooks",
            title="Workspace .agents/hooks.json & mcp_config.json Integrity",
            source_file="backend/app/workers/hook_policies.py",
            input_summary="Parse .agents/hooks.json & mcp_config.json and verify local scripts",
            fix_hint="Regenerate .agents/hooks.json and mcp_config.json via Apply Safe Auto-Fixes.",
            fn=_hooks_cfg_probe,
            safe_auto_fixable=True,
        )

    return [
        ("Antigravity CLI (agy.EXE) Binary & Native V8 Flags", _run_agy),
        ("Zero-Quota Pre-Flight (limit Unknown-Not-Empty Semantics)", _run_quota),
        ("Workspace .agents/hooks.json & mcp_config.json Integrity", _run_hooks_cfg),
    ]


def _classify_model_error(text: str) -> str:
    low = text.lower()
    if "quota" in low or "429" in low or "exhausted" in low:
        return "QUOTA_EXHAUSTED"
    if "not found" in low or "unavailable" in low or "unknown model" in low:
        return "MODEL_UNAVAILABLE"
    if "auth" in low or "unauthorized" in low or "login" in low:
        return "AUTH_ERROR"
    if "timeout" in low or "timed out" in low:
        return "TIMEOUT"
    return "BAD_RESPONSE"


class DeepScanManager:
    """Unlimited-time asynchronous, cancellable 5-Tier Full-System Deep Scan runner."""

    def __init__(
        self,
        *,
        repo_root: Path,
        data_dir: Path,
        fastapi_app: Any | None = None,
        on_progress: Callable[[DeepScanRunView], Awaitable[None] | None] | None = None,
        live_model_prober: Callable[[str], tuple[int, str, list[dict[str, object]]]] | None = None,
        model_catalog_fn: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        self._repo_root = repo_root.resolve()
        self._data_dir = data_dir.resolve()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._fastapi_app = fastapi_app
        self._on_progress = on_progress
        self._live_model_prober = live_model_prober
        self._model_catalog_fn = model_catalog_fn
        self._lock = threading.Lock()
        self._persist_lock = threading.Lock()
        self._runs: dict[str, DeepScanRunView] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def bind_fastapi_app(self, fastapi_app: Any) -> None:
        """Bind the live FastAPI app instance for Tier-1 route contract auditing."""
        self._fastapi_app = fastapi_app

    def _latest_path(self) -> Path:
        return self._data_dir / DEEP_SCAN_LATEST_FILE

    def _format_issues_log(self, view: DeepScanRunView) -> str:
        """Render a compact, issues-only diagnostic log (FAIL/WARN only, zero passing noise)."""
        issues = [r for r in view.results if r.status in ("FAIL", "WARN")]
        lines: list[str] = [
            (
                f"[DEEP_SCAN] id={view.scan_id} status={view.status} "
                f"finished={view.finished_at or '-'} fail={view.counts.get('fail', 0)} "
                f"warn={view.counts.get('warn', 0)} elapsed_ms={view.elapsed_ms}"
            )
        ]
        if not issues:
            lines.append("OK: No issues detected.")
            return "\n".join(lines) + "\n"
        for item in issues:
            src = f" ({item.source_file})" if item.source_file else ""
            lines.append(f"[{item.status}] {item.id} | {item.title}{src}")
            if item.error_detail:
                lines.append(f"  error: {item.error_detail}")
            if item.output_summary:
                lines.append(f"  output: {item.output_summary}")
            if item.fix_hint:
                lines.append(f"  hint: {item.fix_hint}")
        return "\n".join(lines) + "\n"

    def _write_issues_log(self, view: DeepScanRunView) -> None:
        """Persist issues-only log to both data_dir/logs and repo_root/logs."""
        content = self._format_issues_log(view)
        targets = [
            self._data_dir / "logs" / "deep_scan_issues.log",
            self._repo_root / "logs" / "deep_scan_issues.log",
        ]
        for target in targets:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
            except OSError:
                continue

    def _persist_snapshot(self, view: DeepScanRunView) -> None:
        path = self._latest_path()
        payload = json.dumps(view.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
        with self._persist_lock:
            tmp = path.parent / f".{path.name}.tmp.{uuid.uuid4().hex}"
            try:
                tmp.write_text(payload, encoding="utf-8", newline="\n")
                for attempt in range(5):
                    try:
                        tmp.replace(path)
                        break
                    except PermissionError:
                        if attempt == 4:
                            break
                        time.sleep(0.02 * (attempt + 1))
            except OSError as exc:
                import logging

                logging.getLogger(__name__).debug("Failed to persist deep scan snapshot: %s", exc)
            finally:
                if tmp.exists():
                    with contextlib.suppress(OSError):
                        tmp.unlink()
            if view.status != "running":
                self._write_issues_log(view)

    def get_scan(self, scan_id: str) -> DeepScanRunView | None:
        with self._lock:
            return self._runs.get(scan_id)

    def get_latest(self) -> DeepScanRunView | None:
        path = self._latest_path()
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            view = DeepScanRunView.model_validate(raw)
        except Exception:
            return None
        if view.status == "running":
            with self._lock:
                is_live = view.scan_id in self._runs and self._runs[view.scan_id].status == "running"
            if not is_live:
                recovered = view.model_copy(
                    update={
                        "status": "cancelled",
                        "current_item": "Previous scan interrupted by app restart",
                        "finished_at": to_iso_z(datetime.now(UTC)),
                    }
                )
                self._persist_snapshot(recovered)
                return recovered
        return view

    def cancel_scan(self, scan_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(scan_id)
            if ev is None:
                return False
            ev.set()
            return True

    def start_scan(
        self,
        *,
        include_live_models: bool = False,
        tiers: Sequence[str] | None = None,
    ) -> DeepScanRunView:
        """Spawn an unlimited-time background Deep Scan and return HTTP 202 view immediately."""
        scan_id = f"ds_{uuid.uuid4().hex[:12]}"
        cancel_ev = asyncio.Event()
        initial = DeepScanRunView(
            scan_id=scan_id,
            status="running",
            current_item="Initializing 5-Tier Deep Scan...",
            total_count=22,
        )
        with self._lock:
            self._runs[scan_id] = initial
            self._cancel_events[scan_id] = cancel_ev

        task = asyncio.create_task(
            self._execute_scan(
                scan_id=scan_id,
                include_live_models=include_live_models,
                tiers=set(tiers) if tiers else None,
                cancel_ev=cancel_ev,
            )
        )
        with self._lock:
            self._tasks[scan_id] = task
        return initial

    async def _publish(self, view: DeepScanRunView) -> None:
        with self._lock:
            self._runs[view.scan_id] = view
        await asyncio.to_thread(self._persist_snapshot, view)
        if self._on_progress is not None:
            res = self._on_progress(view)
            if asyncio.iscoroutine(res):
                await res

    def _build_t1_probes(self) -> list[tuple[str, Callable[[], DeepScanItemResult]]]:
        return [
            (
                "Backend AST Dead-Module & Production Wiring Audit",
                lambda: _timed_probe(
                    item_id="t1.wiring.backend_ast",
                    tier="T1_WIRING",
                    category="wiring",
                    title="Backend AST Dead-Module & Production Wiring Audit",
                    source_file="backend/app/doctor/checks_wiring.py",
                    input_summary="AST import graph from production entry points",
                    fix_hint="Wire unreachable modules into runtime routers/services.",
                    fn=lambda: self._probe_backend_ast(),
                ),
            ),
            (
                "Frontend endpoints.ts <-> FastAPI Route Contract Audit",
                lambda: _timed_probe(
                    item_id="t1.wiring.frontend_routes",
                    tier="T1_WIRING",
                    category="wiring",
                    title="Frontend endpoints.ts <-> FastAPI Route Contract Audit",
                    source_file="frontend/src/api/endpoints.ts",
                    input_summary="Compare endpoints.ts paths against registered FastAPI routes",
                    fix_hint="Align frontend API path templates with backend router paths.",
                    fn=lambda: self._probe_routes(),
                ),
            ),
            (
                "Zero-Stub Policy Enforcement (scripts/check_stubs.py)",
                lambda: _timed_probe(
                    item_id="t1.wiring.stubcheck",
                    tier="T1_WIRING",
                    category="wiring",
                    title="Zero-Stub Policy Enforcement (scripts/check_stubs.py)",
                    source_file="scripts/check_stubs.py",
                    input_summary="python scripts/check_stubs.py",
                    fix_hint="Remove any TODO/FIXME/pass/NotImplementedError stubs.",
                    fn=lambda: self._probe_stubs(),
                ),
            ),
        ]

    def _probe_backend_ast(self) -> tuple[DeepScanStatus, str, str | None]:
        res = scan_backend_wiring(self._repo_root)
        if res.ok:
            return "PASS", f"scanned={res.modules_scanned} modules, 0 dead modules", None
        names = ", ".join(i.symbol_name for i in res.issues[:6])
        return "FAIL", f"scanned={res.modules_scanned}, dead={len(res.issues)}", f"Unwired: {names}"

    def _probe_routes(self) -> tuple[DeepScanStatus, str, str | None]:
        res = scan_frontend_backend_routes(self._repo_root, self._fastapi_app)
        if res.ok:
            return "PASS", f"verified={res.modules_scanned} frontend API paths", None
        names = ", ".join(i.symbol_name for i in res.issues[:6])
        return "FAIL", f"dead_routes={len(res.issues)}", f"Unmatched frontend routes: {names}"

    def _probe_stubs(self) -> tuple[DeepScanStatus, str, str | None]:
        ok, out = run_stubcheck_probe(self._repo_root)
        if ok:
            return "PASS", "STUBCHECK OK", None
        return "FAIL", out[:200], out[:400]

    def _probe_single_live_model(self, model_id: str) -> DeepScanItemResult:
        def _run() -> tuple[DeepScanStatus, str, str | None]:
            if self._live_model_prober is not None:
                rc, text, denied = self._live_model_prober(model_id)
            else:
                from app.llm.providers.antigravity_cli import build_agy_command, resolve_agy_binary

                binary = resolve_agy_binary()
                if binary is None:
                    return "FAIL", "agy.EXE missing", "MODEL_UNAVAILABLE: agy.EXE not found"
                with tempfile.TemporaryDirectory(
                    prefix="gladron_probe_",
                    ignore_cleanup_errors=True,
                ) as probe_tmp:
                    cmd = build_agy_command(
                        binary=binary,
                        model=model_id,
                        mode="plan",
                        repo_root=None,
                        output_format="json",
                        timeout_s=45.0,
                        disable_slash_commands=True,
                        prompt_arg="Reply with exactly: GLADRON_OK",
                    )
                    proc = subprocess.run(  # noqa: S603  # nosec B603
                        cmd,
                        cwd=probe_tmp,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=60,
                        check=False,
                        creationflags=_NO_WINDOW_FLAGS,
                    )
                rc = proc.returncode
                text = f"{proc.stdout}\n{proc.stderr}".strip()
                denied = []
                try:
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict):
                        text = str(parsed.get("response") or parsed.get("error") or text)
                        raw_d = parsed.get("denied_actions")
                        if isinstance(raw_d, list):
                            denied = [d for d in raw_d if isinstance(d, dict)]
                except json.JSONDecodeError:
                    text = f"{proc.stdout}\n{proc.stderr}".strip()

            if rc == 0 and not denied and "GLADRON_OK" in text:
                return "PASS", "GLADRON_OK verified (denied_actions=[])", None
            code = _classify_model_error(text)
            return "FAIL", f"rc={rc}, denied={len(denied)}", f"{code}: {text[:300]}"

        return _timed_probe(
            item_id=f"t5.model.{model_id}",
            tier="T5_LIVE_MODELS",
            category="model",
            title=f"Live Model Canary: {model_id}",
            source_file="backend/app/llm/providers/antigravity_cli.py",
            input_summary="Canary prompt: 'Reply with exactly: GLADRON_OK'",
            fix_hint=f"Check quota/availability for model {model_id}.",
            fn=_run,
        )

    async def _execute_scan(
        self,
        *,
        scan_id: str,
        include_live_models: bool,
        tiers: set[str] | None,
        cancel_ev: asyncio.Event,
    ) -> None:
        t0 = time.monotonic()
        started_at = to_iso_z(datetime.now(UTC))
        collected: list[DeepScanItemResult] = []
        active_tiers = tiers or {
            "T1_WIRING",
            "T2_SUBSYSTEMS",
            "T3_LIBRARIES_TOOLS",
            "T4_CLI_HOOKS",
            "T5_LIVE_MODELS",
        }

        def _make_view(
            status: Literal["running", "completed", "cancelled", "failed"],
            current: str,
            total: int,
            finished: str | None = None,
        ) -> DeepScanRunView:
            return DeepScanRunView(
                scan_id=scan_id,
                status=status,
                started_at=started_at,
                finished_at=finished,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                completed_count=len(collected),
                total_count=max(total, len(collected)),
                current_item=current,
                counts=_compute_counts(collected),
                results=list(collected),
                fix_prompt_markdown=generate_fix_prompt_markdown(collected),
            )

        with keep_system_awake():
            try:
                est_total = (
                    3 + 16 + len(_PKG_IMPORT_MAP) + len(_REQUIRED_BINARIES) + len(_OPTIONAL_BINARIES) + 3 + 1
                )

                async def _run_probe_list(
                    probes: Sequence[tuple[str, Callable[[], DeepScanItemResult]]],
                ) -> bool:
                    for probe_title, probe_fn in probes:
                        if cancel_ev.is_set():
                            await self._publish(
                                _make_view(
                                    "cancelled",
                                    "Cancelled by user",
                                    est_total,
                                    to_iso_z(datetime.now(UTC)),
                                )
                            )
                            return False
                        await self._publish(_make_view("running", f"Probing: {probe_title}", est_total))
                        item = await asyncio.to_thread(probe_fn)
                        collected.append(item)
                        await self._publish(_make_view("running", item.title, est_total))
                    return True

                if "T1_WIRING" in active_tiers and not await _run_probe_list(self._build_t1_probes()):
                    return

                if "T2_SUBSYSTEMS" in active_tiers:
                    if cancel_ev.is_set():
                        await self._publish(
                            _make_view(
                                "cancelled", "Cancelled by user", est_total, to_iso_z(datetime.now(UTC))
                            )
                        )
                        return
                    await self._publish(
                        _make_view("running", "Tier 2: 16 Functional Sandbox Probes", est_total)
                    )
                    batch = await asyncio.to_thread(_run_t2_subsystems, self._repo_root)
                    for item in batch:
                        if cancel_ev.is_set():
                            await self._publish(
                                _make_view(
                                    "cancelled",
                                    "Cancelled by user",
                                    est_total,
                                    to_iso_z(datetime.now(UTC)),
                                )
                            )
                            return
                        collected.append(item)
                        await self._publish(_make_view("running", item.title, est_total))

                if "T3_LIBRARIES_TOOLS" in active_tiers and not await _run_probe_list(
                    _build_t3_probes(self._repo_root)
                ):
                    return

                if "T4_CLI_HOOKS" in active_tiers and not await _run_probe_list(
                    _build_t4_probes(self._repo_root)
                ):
                    return

                if "T5_LIVE_MODELS" in active_tiers:
                    if not include_live_models:
                        collected.append(
                            DeepScanItemResult(
                                id="t5.models.skipped",
                                tier="T5_LIVE_MODELS",
                                category="model",
                                title="Live Model Canaries (Opt-in)",
                                status="SKIPPED",
                                duration_ms=0,
                                input_summary="include_live_models=False (0 tokens mode)",
                                output_summary=(
                                    "Live model canaries skipped (0 tokens mode). "
                                    "Enable toggle to probe every model live."
                                ),
                            )
                        )
                    else:
                        models = list(self._model_catalog_fn()) if self._model_catalog_fn else []
                        for mid in models:
                            if cancel_ev.is_set():
                                await self._publish(
                                    _make_view(
                                        "cancelled",
                                        "Cancelled by user",
                                        est_total + len(models),
                                        to_iso_z(datetime.now(UTC)),
                                    )
                                )
                                return
                            res_m = await asyncio.to_thread(self._probe_single_live_model, mid)
                            collected.append(res_m)
                            await self._publish(_make_view("running", res_m.title, est_total + len(models)))

                await self._publish(
                    _make_view("completed", "Deep Scan complete", len(collected), to_iso_z(datetime.now(UTC)))
                )
            except Exception as exc:
                collected.append(
                    DeepScanItemResult(
                        id="deep_scan.internal_error",
                        tier="T1_WIRING",
                        category="wiring",
                        title="Deep Scan Engine Error",
                        status="FAIL",
                        error_detail=f"{type(exc).__name__}: {exc}",
                    )
                )
                await self._publish(
                    _make_view("failed", f"Failed: {exc}", len(collected), to_iso_z(datetime.now(UTC)))
                )

    def apply_safe_fixes(self, scan_id: str) -> list[str]:
        """Apply ONLY zero-token safe reversible fixes (ignore files, hooks, MCP config)."""
        _ = scan_id
        from app.mcp_server.config_writer import write_workspace_mcp_config
        from app.workers.hook_policies import sync_ignore_files

        applied: list[str] = []
        sync_ignore_files(self._repo_root)
        applied.append(
            "Synced managed AI ignore files (.geminiignore/.aiexclude/.clineignore/.graphifyignore)"
        )
        brain_root = self._repo_root / ".gladron_brain"
        if brain_root.is_dir():
            write_workspace_mcp_config(self._repo_root, brain_root=brain_root)
            applied.append("Regenerated shared .agents/mcp_config.json")
        return applied


def run_cli_deep_scan(
    repo_root: Path,
    *,
    include_live_models: bool = False,
    data_dir: Path | None = None,
    fastapi_app: Any | None = None,
) -> DeepScanRunView:
    """Synchronous CLI entrypoint running the full 5-Tier Deep Scan and returning the final view."""
    resolved_root = repo_root.resolve()
    target_data = data_dir if data_dir is not None else (resolved_root / ".gladron_brain" / "telemetry")

    async def _go() -> DeepScanRunView:
        mgr = DeepScanManager(
            repo_root=resolved_root,
            data_dir=target_data,
            fastapi_app=fastapi_app,
        )
        started = mgr.start_scan(include_live_models=include_live_models)
        task = mgr._tasks[started.scan_id]
        await task
        final = mgr.get_scan(started.scan_id)
        return final if final is not None else started

    return asyncio.run(_go())
