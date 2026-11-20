"""Gladron MCP server implementation, tool registrations, and stdio runner."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import os
import re
import sys
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from sqlalchemy.orm import Session, sessionmaker

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.fastmcp import FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.mcpserver import MCPServer as FastMCP

from app.codemap.lsp_bridge import LspBridge
from app.codemap.provider import CodeGraph
from app.core.auth import RateLimiter
from app.core.errors import PathEscapeError, ValidationFailure
from app.core.paths import resolve_within
from app.core.types import Handoff
from app.harness.diff_reviewer import (
    CrossModelDiffReviewer,
    DiffReviewPolicy,
    ReviewCandidateModel,
)
from app.harness.verify_loop import StageCommand, StageRunnerFn
from app.mcp_server.harness_tools import register_harness_tools, render_mcp_client_config
from app.mcp_server.state import ActiveTask, McpState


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

    @server.tool()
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

    @server.tool()
    def gladron_get_rules() -> str:
        """Return the rules text of the active task."""
        ok, err_msg, active = _check()
        if not ok:
            return err_msg

        if active is None:
            return "NO ACTIVE TASK"

        return active.rules_text

    @server.tool()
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

    @server.tool()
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
        "--python",
        dest="python_executable",
        default="python",
        help="Python executable path for generated client config",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    repo_root_raw = args.repo_root or os.environ.get("GLADRON_REPO_ROOT", "")
    project_id_val = args.project_id or os.environ.get("GLADRON_PROJECT_ID", "")

    if args.print_client_config:
        target_root = Path(repo_root_raw) if repo_root_raw else Path.cwd()
        snippet = render_mcp_client_config(
            target_root,
            project_id=project_id_val or "<project-id>",
            python_executable=args.python_executable,
        )
        sys.stdout.write(snippet)
        return 0

    token_env = os.environ.get("GLADRON_MCP_TOKEN", "")
    mcp_state = McpState()
    rate_limiter = RateLimiter(rate_per_s=10.0, burst=20)
    enable_harness = bool(args.enable_harness or repo_root_raw)
    resolved_repo_root = Path(repo_root_raw) if repo_root_raw else (Path.cwd() if enable_harness else None)

    srv = build_server(
        state=mcp_state,
        project_id=project_id_val,
        token=token_env,
        rate=rate_limiter,
        repo_root=resolved_repo_root,
        enable_harness_tools=enable_harness,
    )
    run_stdio(srv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
