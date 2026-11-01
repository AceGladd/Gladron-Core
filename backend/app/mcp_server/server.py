"""Gladron MCP server implementation, tool registrations, and stdio runner."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.fastmcp import FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.mcpserver import MCPServer as FastMCP

from app.core.auth import RateLimiter
from app.core.errors import PathEscapeError, ValidationFailure
from app.core.paths import resolve_within
from app.core.types import Handoff
from app.mcp_server.state import ActiveTask, McpState


def build_server(
    *,
    state: McpState,
    project_id: str,
    token: str,
    rate: RateLimiter,
    brain_answer: Callable[[str, str], Awaitable[str | None]] | None = None,
    token_supplier: Callable[[], str] | None = None,
) -> FastMCP:
    """Build and configure the Gladron MCP server registering exactly four worker tools."""
    server = FastMCP(f"gladron-{project_id}")

    def _check() -> tuple[bool, str, ActiveTask | None]:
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
            return False, "unauthorized", None

        token_matches = hmac.compare_digest(provided_token, token)
        if active and active.token_sha256:
            provided_sha = hashlib.sha256(provided_token.encode("utf-8")).hexdigest()
            sha_matches = hmac.compare_digest(provided_sha, active.token_sha256)
            if not (token_matches and sha_matches):
                return False, "unauthorized", None
        elif not token_matches:
            return False, "unauthorized", None

        # 3. Check rate limiting
        if not rate.allow(f"mcp:{project_id}"):
            return False, "rate limited", None

        return True, "ok", active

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

    return server


def run_stdio(server: FastMCP) -> None:
    """Run FastMCP server using stdio transport."""
    server.run(transport="stdio")


if __name__ == "__main__":
    token_env = os.environ.get("GLADRON_MCP_TOKEN", "")
    project_id_env = os.environ.get("GLADRON_PROJECT_ID", "")

    mcp_state = McpState()
    rate_limiter = RateLimiter(rate_per_s=10.0, burst=20)
    srv = build_server(
        state=mcp_state,
        project_id=project_id_env,
        token=token_env,
        rate=rate_limiter,
    )
    run_stdio(srv)
