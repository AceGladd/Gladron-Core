"""Gladron MCP server implementation, tool registrations, and stdio runner."""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import sys
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from mcp.types import ToolAnnotations
from sqlalchemy.orm import Session, sessionmaker

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.fastmcp import FastMCP

from app.audit.diff_applier import (
    CrossModelDiffReviewer,
    DiffReviewPolicy,
    ReviewCandidateModel,
)
from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
from app.codemap.lsp_bridge import LspBridge
from app.codemap.provider import CodeGraph
from app.core.auth import RateLimiter
from app.core.edit_engine import EditMode, apply_edit, render_hashlines
from app.core.errors import PathEscapeError, ValidationFailure
from app.core.output_externalizer import TOOL_OUTPUTS_DB, OutputExternalizer
from app.core.paths import resolve_within
from app.core.types import Handoff
from app.mcp_server.brain_tools import register_brain_tools
from app.mcp_server.config_writer import write_workspace_mcp_config
from app.mcp_server.harness_tools import (
    StageCommand,
    StageRunnerFn,
    register_harness_tools,
    render_mcp_client_config,
)
from app.mcp_server.state import ActiveTask, McpState

_RO_ANNOT = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
_WRITE_IDEM_ANNOT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
_WRITE_NONIDEM_ANNOT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
_EDIT_ANNOT = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
)


def build_server(
    *,
    state: McpState,
    project_id: str,
    token: str,
    rate: RateLimiter,
    brain_answer: Callable[[str, str], Awaitable[str | None]] | None = None,
    token_supplier: Callable[[], str] | None = None,
    repo_root: Path | None = None,
    enable_harness_tools: bool = False,
    session_factory: sessionmaker[Session] | None = None,
    graph_provider: Callable[[], CodeGraph | None] | None = None,
    lsp_bridge: LspBridge | None = None,
    verify_commands: Sequence[StageCommand] = (),
    stage_runner: StageRunnerFn | None = None,
    diff_reviewer: CrossModelDiffReviewer | None = None,
    review_models: Sequence[ReviewCandidateModel] = (),
    review_policy: DiffReviewPolicy | None = None,
    author_provider: str = "external-ide",
    author_model: str = "external-ide",
) -> FastMCP:
    """Build and configure the Gladron MCP server (4 worker tools + optional 5 V5 harness tools)."""
    server = FastMCP(f"gladron-{project_id}")

    def _check_token_only() -> tuple[bool, ActiveTask | None]:
        # 1. Reload state file if GLADRON_STATE_FILE is specified
        state_file_env = os.environ.get("GLADRON_STATE_FILE")
        if state_file_env:
            state_file = Path(state_file_env)
            if state_file.is_file():
                with contextlib.suppress(Exception):
                    content = state_file.read_text(encoding="utf-8")
                    task = ActiveTask.from_json(content)
                    state.set_active(task)

        active = state.get(project_id)

        # 2. Check token authentication
        supplier = (
            token_supplier
            if token_supplier is not None
            else (lambda: os.environ.get("GLADRON_MCP_TOKEN", ""))
        )
        provided_token = supplier()
        if not provided_token:
            return False, None

        token_matches = hmac.compare_digest(provided_token, token)
        if active and active.token_sha256:
            provided_sha = hashlib.sha256(provided_token.encode("utf-8")).hexdigest()
            sha_matches = hmac.compare_digest(provided_sha, active.token_sha256)
            if not (token_matches and sha_matches):
                return False, None
        elif not token_matches:
            return False, None

        return True, active

    def _check() -> tuple[bool, str, ActiveTask | None]:
        authed, active = _check_token_only()
        if not authed:
            return False, "unauthorized", None

        # 3. Check rate limiting
        if not rate.allow(f"mcp:{project_id}"):
            return False, "rate limited", None

        return True, "ok", active

    def _raise_if_unauthorized() -> None:
        authed, _ = _check_token_only()
        if not authed:
            raise PermissionError("unauthorized")

    @server.tool(annotations=_RO_ANNOT)
    def gladron_get_task() -> str:
        """Return the prompt contents of the active task."""
        ok, err_msg, active = _check()
        if not ok:
            return err_msg

        if active is None:
            return "NO ACTIVE TASK"

        if active.canceled:
            return "CANCELED: stop immediately"

        cancel_file = active.worktree / ".gladron" / "CANCEL"
        if cancel_file.is_file():
            return "CANCELED: stop immediately"

        if not active.prompt_path.is_file():
            return "NO ACTIVE TASK"

        try:
            file_size = active.prompt_path.stat().st_size
            if file_size > 200 * 1024:
                return "error: prompt file exceeds 200 KB"
            return active.prompt_path.read_text(encoding="utf-8")
        except Exception as exc:
            return f"error: failed to read prompt: {exc}"

    @server.tool(annotations=_RO_ANNOT)
    def gladron_get_rules() -> str:
        """Return the rules text of the active task."""
        ok, err_msg, active = _check()
        if not ok:
            return err_msg

        if active is None:
            return "NO ACTIVE TASK"

        return active.rules_text

    @server.tool(annotations=_WRITE_IDEM_ANNOT)
    def gladron_report_done(
        summary: str,
        files_changed: list[str],
        commands_run: list[str],
        open_questions: list[str] | None = None,
        dependencies_added: list[str] | None = None,
        status: Literal["done", "blocked"] = "done",
    ) -> str:
        """Record task completion handoff in the worktree."""
        ok, err_msg, active = _check()
        if not ok:
            return err_msg

        if active is None:
            return "NO ACTIVE TASK"

        questions_list = list(open_questions) if open_questions is not None else []
        dependencies_list = list(dependencies_added) if dependencies_added is not None else []

        if len(summary) > 4000:
            return "error: summary exceeds 4000 characters"

        for list_name, lst in (
            ("files_changed", files_changed),
            ("commands_run", commands_run),
            ("open_questions", questions_list),
            ("dependencies_added", dependencies_list),
        ):
            if len(lst) > 100:
                return f"error: {list_name} exceeds 100 items"
            for item in lst:
                if len(item) > 300:
                    return f"error: item in {list_name} exceeds 300 characters"

        for p in files_changed:
            cleaned = p.replace("\\", "/")
            parts = [part for part in cleaned.split("/") if part]
            if ".." in parts or cleaned.startswith("/") or re.match(r"^[a-zA-Z]:", cleaned):
                return "error: path traversal in files_changed rejected"

        try:
            resolved_handoff = resolve_within(active.handoff_path, [active.worktree], must_exist=False)
        except PathEscapeError:
            return "error: report_done cannot write outside the worktree"

        try:
            handoff = Handoff(
                module=active.module_order,
                attempt=active.attempt,
                status=status,
                summary=summary,
                files_changed=files_changed,
                commands_run=commands_run,
                open_questions=questions_list,
                dependencies_added=dependencies_list,
            )
        except Exception as exc:
            return f"error: invalid handoff data: {exc}"

        resolved_handoff.parent.mkdir(parents=True, exist_ok=True)
        temp_file = resolved_handoff.parent / f".tmp_handoff_{uuid.uuid4().hex}"
        temp_file.write_text(handoff.model_dump_json(indent=2), encoding="utf-8")
        temp_file.replace(resolved_handoff)

        return "handoff recorded"

    @server.tool(annotations=_WRITE_NONIDEM_ANNOT)
    async def gladron_ask_brain(question: str) -> str:
        """Submit clarifying question to the Brain or queue for operator answering."""
        ok, err_msg, _ = _check()
        if not ok:
            return err_msg

        try:
            qid = state.ask(project_id, question)
        except ValidationFailure as exc:
            return f"error: {exc}"
        except Exception as exc:
            return f"error: {exc}"

        if brain_answer is not None:
            with contextlib.suppress(TimeoutError, Exception):
                ans = await asyncio.wait_for(brain_answer(project_id, question), timeout=30.0)
                if ans is not None:
                    state.answer(qid, ans, actor=None)
                    return ans

        return "QUEUED: a human will answer; continue with the safest assumption and note it in your handoff"

    if enable_harness_tools or repo_root is not None:
        effective_root = repo_root if repo_root is not None else Path.cwd()
        register_harness_tools(
            server,
            project_id=project_id,
            repo_root=effective_root,
            token_check=_raise_if_unauthorized,
            rate=rate,
            session_factory=session_factory,
            graph_provider=graph_provider,
            lsp_bridge=lsp_bridge,
            verify_commands=verify_commands,
            stage_runner=stage_runner,
            diff_reviewer=diff_reviewer,
            review_models=review_models,
            review_policy=review_policy,
            author_provider=author_provider,
            author_model=author_model,
        )

    return server


_RS_OUTLINE_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?"
    r"(?:fn|struct|enum|trait|impl(?:<[^>]*>)?|mod|type|const)\s+[A-Za-z_][A-Za-z0-9_<>:,\s]*"
)
_CS_OUTLINE_RE = re.compile(
    r"^\s*(?:public|internal|private|protected)?\s*(?:sealed|abstract|static|partial|async|override|virtual)?\s*"
    r"(?:namespace|class|struct|interface|record|enum)\s+[A-Za-z_][A-Za-z0-9_.<>]*"
)
_TS_OUTLINE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:async\s+)?"
    r"(?:function|class|interface|type|enum|const)\s+[A-Za-z_][A-Za-z0-9_]*"
)
_SQL_OUTLINE_RE = re.compile(
    r"^\s*(?:create\s+(?:or\s+replace\s+)?(?:unique\s+)?"
    r"(?:table|view|index|function|procedure|trigger|policy|type)|alter\s+table)\b",
    re.IGNORECASE,
)


def build_v8_core_server(
    *,
    repo_root: Path,
    brain_root: Path,
    runtime_root: Path | None = None,
    project_id: str = "default",
    lsp_bridge: LspBridge | None = None,
    enable_extended_tools: bool = False,
    enable_brain_tools: bool = False,
) -> tuple[FastMCP, LspBridge]:
    """Build the V8 5-tool eager MCP server (<=2,200 schema tokens) with optional Brain V3.28 tools."""
    resolved_repo = repo_root.resolve()
    resolved_brain = brain_root.resolve()
    resolved_runtime = runtime_root.resolve() if runtime_root is not None else resolved_brain
    resolved_brain.mkdir(parents=True, exist_ok=True)
    resolved_runtime.mkdir(parents=True, exist_ok=True)
    bridge = lsp_bridge if lsp_bridge is not None else LspBridge(repo_root=resolved_repo)
    externalizer = OutputExternalizer(resolved_runtime / TOOL_OUTPUTS_DB)
    server = FastMCP(f"gladron-v8-{project_id}")

    @server.tool(annotations=_RO_ANNOT)
    def gladron_search_code(query: str, path_prefix: str = "", top_k: int = 8) -> str:
        """Search repo code via HybridRetriever."""
        retriever = HybridRetriever(resolved_runtime / RETRIEVAL_INDEX_DB, resolved_repo)
        retriever.sync_delta()
        hits = retriever.retrieve(query, top_k=max(1, min(top_k, 20)))
        norm_prefix = path_prefix.strip().replace("\\", "/").lstrip("./")
        filtered = [h for h in hits if not norm_prefix or h.path.startswith(norm_prefix)]
        items = [
            {
                "path": h.path,
                "score": round(float(getattr(h, "rrf_score", 0.0)), 4),
                "symbols": list(getattr(h, "matched_symbols", ()))[:8],
            }
            for h in filtered[:top_k]
        ]
        return json.dumps(items, ensure_ascii=False, separators=(",", ":"))

    @server.tool(annotations=_RO_ANNOT)
    def gladron_read_outline(
        path: str,
        start_line: int = 0,
        end_line: int = 0,
        with_hashes: bool = False,
    ) -> str:
        """Read AST/symbol outline (Python, TS/JS, Rust, C#, SQL) or bounded slice with hashes."""
        try:
            target = resolve_within(resolved_repo / path.replace("\\", "/"), [resolved_repo], must_exist=True)
        except Exception as exc:
            return f"error: {exc}"
        text = target.read_text(encoding="utf-8-sig", errors="replace")
        lines = text.splitlines()
        if start_line > 0 and end_line >= start_line:
            s = max(1, start_line)
            e = min(len(lines), min(end_line, s + 149))
            sliced = "\n".join(lines[s - 1 : e])
            return render_hashlines(sliced, start_line=s) if with_hashes else sliced
        suffix = target.suffix.lower()
        if suffix == ".py":
            try:
                tree = ast.parse(text)
                syms = [
                    f"{type(n).__name__} {n.name} L{n.lineno}-{getattr(n, 'end_lineno', n.lineno)}"
                    for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                ]
                return "\n".join(syms[:120]) or "(no Python symbols)"
            except SyntaxError as exc:
                return f"syntax_error: {exc}"
        if suffix == ".rs":
            rs_syms = [
                f"L{idx}: {ln.strip()[:120]}"
                for idx, ln in enumerate(lines, start=1)
                if _RS_OUTLINE_RE.match(ln)
            ]
            if rs_syms:
                return "\n".join(rs_syms[:120])
        if suffix == ".cs":
            cs_syms = [
                f"L{idx}: {ln.strip()[:120]}"
                for idx, ln in enumerate(lines, start=1)
                if _CS_OUTLINE_RE.match(ln)
            ]
            if cs_syms:
                return "\n".join(cs_syms[:120])
        if suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            ts_syms = [
                f"L{idx}: {ln.strip()[:120]}"
                for idx, ln in enumerate(lines, start=1)
                if _TS_OUTLINE_RE.match(ln)
            ]
            if ts_syms:
                return "\n".join(ts_syms[:120])
        if suffix == ".sql":
            sql_syms = [
                f"L{idx}: {ln.strip()[:120]}"
                for idx, ln in enumerate(lines, start=1)
                if _SQL_OUTLINE_RE.match(ln)
            ]
            if sql_syms:
                return "\n".join(sql_syms[:120])
        preview = "\n".join(lines[:80])
        return render_hashlines(preview, start_line=1) if with_hashes else preview

    @server.tool(annotations=_EDIT_ANNOT)
    def gladron_edit(
        path: str,
        mode: EditMode,
        payload: dict[str, object],
        expected_model: str = "",
    ) -> str:
        """Apply syntax-guarded hashline, AST symbol, str_replace, or whole_file edit."""
        res = apply_edit(resolved_repo, path, mode, payload, expected_model=expected_model)
        return json.dumps(res.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))

    @server.tool(annotations=_RO_ANNOT)
    async def gladron_diagnostics(path: str = "", severity: str = "all") -> str:
        """Return workspace diagnostics via wired LspBridge (rust-analyzer, pyright, tsserver) or fallback."""
        status = getattr(bridge, "status", None)
        info = status() if callable(status) else {"repo_root": str(resolved_repo), "enabled": True}
        diags_out: list[dict[str, object]] = []
        error_note: str | None = None
        clean_path = path.strip().replace("\\", "/").lstrip("./")
        sev_filter = severity.strip().lower()
        if clean_path:
            try:
                raw_diags = await bridge.file_diagnostics(clean_path)
                for item in raw_diags:
                    if sev_filter not in ("", "all") and item.severity != sev_filter:
                        continue
                    diags_out.append(item.model_dump(mode="json"))
            except Exception as exc:
                error_note = str(exc)
        payload: dict[str, object] = {
            "path": clean_path,
            "lsp_status": info if isinstance(info, dict) else str(info),
            "diagnostics": diags_out,
        }
        if error_note:
            payload["error"] = error_note
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    @server.tool(annotations=_RO_ANNOT)
    def gladron_query_output(output_id: str, query: str, limit: int = 8) -> str:
        """Search externalized >4KB tool output chunks via SQLite FTS5."""
        res = externalizer.query(output_id, query, limit=max(1, min(limit, 20)))
        return json.dumps(res.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))

    if enable_brain_tools:
        register_brain_tools(
            server,
            repo_root=resolved_repo,
            brain_root=resolved_brain,
            runtime_root=resolved_runtime,
        )

    if enable_extended_tools:

        @server.tool(annotations=_EDIT_ANNOT)
        def gladron_rename_symbol(path: str, old_name: str, new_name: str) -> str:
            """Extended lazy tool: rename symbol in file via LspBridge/str_replace."""
            res = apply_edit(
                resolved_repo,
                path,
                "str_replace",
                {"target": old_name, "replacement": new_name},
            )
            return json.dumps(res.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))

    return server, bridge


def run_stdio(server: FastMCP) -> None:
    """Run FastMCP server using stdio transport."""
    server.run(transport="stdio")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for Gladron MCP stdio server and IDE client config snippet generator."""
    parser = argparse.ArgumentParser(description="Gladron MCP stdio server & harness tools")
    parser.add_argument(
        "--print-client-config",
        action="store_true",
        help="Print copy-paste MCP JSON config for Antigravity, Claude Code, and Cursor",
    )
    parser.add_argument(
        "--enable-harness",
        action="store_true",
        help="Register the five V5 Harness MCP tools alongside the four worker tools",
    )
    parser.add_argument(
        "--repo-root",
        default="",
        help="Target repository root for harness tools (defaults to GLADRON_REPO_ROOT or cwd)",
    )
    parser.add_argument(
        "--project-id",
        default="",
        help="Project ID (defaults to GLADRON_PROJECT_ID)",
    )
    parser.add_argument(
        "--brain-root",
        default="",
        help="Portable Markdown brain data directory for V8 MCP tools",
    )
    parser.add_argument(
        "--runtime-root",
        default="",
        help="Gitignored local SQLite/index runtime directory (defaults to --brain-root)",
    )
    parser.add_argument(
        "--enable-brain-tools",
        action="store_true",
        help="Register Brain V3.28 MCP tools (recall, learn, checkpoint, status)",
    )
    parser.add_argument(
        "--enable-extended-tools",
        action="store_true",
        help="Register lazy extended MCP tools alongside the 5 eager core tools",
    )
    parser.add_argument(
        "--write-workspace-config",
        action="store_true",
        help="Write shared .agents/mcp_config.json into --repo-root and exit",
    )
    parser.add_argument(
        "--python",
        dest="python_executable",
        default="python",
        help="Python executable path for generated client config",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    repo_root_raw = args.repo_root or os.environ.get("GLADRON_REPO_ROOT", "")
    brain_root_raw = args.brain_root or os.environ.get("GLADRON_BRAIN_ROOT", "")
    runtime_root_raw = args.runtime_root or os.environ.get("GLADRON_RUNTIME_ROOT", "")
    project_id_val = args.project_id or os.environ.get("GLADRON_PROJECT_ID", "")

    if args.write_workspace_config:
        target_root = Path(repo_root_raw) if repo_root_raw else Path.cwd()
        target_brain = Path(brain_root_raw) if brain_root_raw else (target_root / ".gladron_brain")
        target_runtime = Path(runtime_root_raw) if runtime_root_raw else None
        written = write_workspace_mcp_config(
            target_root,
            brain_root=target_brain,
            runtime_root=target_runtime,
            project_id=project_id_val,
            enable_brain_tools=bool(args.enable_brain_tools),
        )
        sys.stdout.write(str(written) + "\n")
        return 0

    if args.print_client_config:
        target_root = Path(repo_root_raw) if repo_root_raw else Path.cwd()
        snippet = render_mcp_client_config(
            target_root,
            project_id=project_id_val or "<project-id>",
            python_executable=args.python_executable,
        )
        sys.stdout.write(snippet)
        return 0

    resolved_repo_root = Path(repo_root_raw) if repo_root_raw else Path.cwd()
    resolved_brain_root = (
        Path(brain_root_raw) if brain_root_raw else (resolved_repo_root / ".gladron_brain")
    )
    resolved_runtime_root = Path(runtime_root_raw) if runtime_root_raw else resolved_brain_root
    lsp = LspBridge(repo_root=resolved_repo_root)

    if args.enable_harness:
        token_env = os.environ.get("GLADRON_MCP_TOKEN", "")
        mcp_state = McpState()
        rate_limiter = RateLimiter(rate_per_s=10.0, burst=20)
        srv = build_server(
            state=mcp_state,
            project_id=project_id_val,
            token=token_env,
            rate=rate_limiter,
            repo_root=resolved_repo_root,
            enable_harness_tools=True,
            lsp_bridge=lsp,
        )
    else:
        srv, _bridge = build_v8_core_server(
            repo_root=resolved_repo_root,
            brain_root=resolved_brain_root,
            runtime_root=resolved_runtime_root,
            project_id=project_id_val or "default",
            lsp_bridge=lsp,
            enable_extended_tools=bool(args.enable_extended_tools),
            enable_brain_tools=bool(args.enable_brain_tools),
        )
    try:
        run_stdio(srv)
    finally:
        close_fn = getattr(lsp, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                maybe_coro = close_fn()
                if asyncio.iscoroutine(maybe_coro):
                    asyncio.run(maybe_coro)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
