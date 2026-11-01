"""Extra tools registration for Gladron MCP server: CodeMap, TechIntel, and ARR."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from typing import TYPE_CHECKING, Literal, TypeVar

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.fastmcp import FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.mcpserver import MCPServer as FastMCP

from app.codemap.service import CodeMapService
from app.core.auth import RateLimiter
from app.llm.contracts import ArrService
from app.techintel.flow import DependencyFlow

T = TypeVar("T")


def register_extra_tools(
    server: FastMCP,
    *,
    project_id: str,
    token_check: Callable[[], None],
    rate: RateLimiter,
    map_service: CodeMapService,
    flow: DependencyFlow,
    arr: ArrService,
    run_async: Callable[[Awaitable[T]], T],
    module_allows: Callable[[], Collection[str] | None],
) -> None:
    """Register CodeMap, dependency flow, and ARR tools on the FastMCP server."""

    def _guard() -> str | None:
        try:
            token_check()
        except Exception:
            return "unauthorized"

        if not rate.allow(f"mcp:{project_id}"):
            return "rate limited"

        return None

    @server.tool()
    def gladron_map_query(question: str) -> str:
        """Query codebase architecture and semantic symbol graphs."""
        err = _guard()
        if err is not None:
            return err

        if len(question) > 500:
            return "ERROR: input exceeds 500 characters"

        res = map_service.query(project_id, question)
        return res.text if res.ok else f"ERROR: {res.text}"

    @server.tool()
    def gladron_map_path(source: str, target: str) -> str:
        """Find dependency or call paths between source and target symbols."""
        err = _guard()
        if err is not None:
            return err

        if len(source) > 500 or len(target) > 500:
            return "ERROR: input exceeds 500 characters"

        res = map_service.path(project_id, source, target)
        return res.text if res.ok else f"ERROR: {res.text}"

    @server.tool()
    def gladron_map_explain(symbol: str) -> str:
        """Explain symbols and architectural dependencies."""
        err = _guard()
        if err is not None:
            return err

        if len(symbol) > 500:
            return "ERROR: input exceeds 500 characters"

        res = map_service.explain(project_id, symbol)
        return res.text if res.ok else f"ERROR: {res.text}"

    @server.tool()
    def gladron_propose_dependency(
        name: str,
        ecosystem: Literal["pypi", "npm"],
        purpose: str,
    ) -> str:
        """Propose a new external dependency for policy evaluation and locking."""
        err = _guard()
        if err is not None:
            return err

        if len(name) > 500 or len(purpose) > 500:
            return "ERROR: input exceeds 500 characters"

        if ecosystem not in ("pypi", "npm"):
            return f"ERROR: unsupported ecosystem: {ecosystem}"

        allows = module_allows()
        decision = flow.propose(
            project_id,
            name=name,
            ecosystem=ecosystem,
            purpose=purpose,
            module_allows=allows,
        )

        if decision.approved:
            return f"APPROVED {decision.name}=={decision.pinned}"

        if decision.needs_human:
            reasons_str = "; ".join(decision.reasons) if decision.reasons else "manual review required"
            return f"NEEDS HUMAN: {reasons_str}"

        reasons_str = "; ".join(decision.reasons) if decision.reasons else "policy rejection"
        verified_names = ", ".join(a.name for a in decision.alternatives if a.verified) or "none"
        unverified_names = ", ".join(a.name for a in decision.alternatives if not a.verified) or "none"
        alts_part = f"ALTERNATIVES (verified): {verified_names} | (unverified): {unverified_names}"
        return f"REJECTED: {reasons_str}. {alts_part}"

    @server.tool()
    def gladron_request_contract_change(
        target: str,
        title: str,
        justification: str,
        proposed_diff: str = "",
    ) -> str:
        """Open an Architecture Revision Request for contract or ADR modification."""
        err = _guard()
        if err is not None:
            return err

        if len(target) > 500 or len(title) > 500:
            return "ERROR: input exceeds 500 characters"

        if len(justification) > 4000:
            return "ERROR: justification exceeds 4000 characters"

        clean_target = target.strip()
        kind: Literal["contract", "adr"] = "adr" if clean_target.startswith("ADR-") else "contract"

        arr_id = arr.open(
            project_id,
            kind=kind,
            target=clean_target,
            title=title,
            justification=justification,
            proposed_diff=proposed_diff,
        )
        return (
            f"ARR {arr_id} opened; stop work on this point and continue with "
            "unrelated parts or finish; a human will decide"
        )
