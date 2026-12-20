"""External IDE MCP Harness Tools: RepoMap, SymbolContext, Apply+Verify, DiffReview, and CPAC."""

from __future__ import annotations

import ast
import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from mcp.types import ToolAnnotations
from sqlalchemy import select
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
    assess_diff_risk,
)
from app.codemap.context_packer import pack_task_context
from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
from app.codemap.lsp_bridge import LspBridge
from app.codemap.provider import CodeGraph
from app.codemap.repomap import build_focus_repo_map, build_repo_map
from app.codemap.symbol_tools import extract_symbol_slice, search_text
from app.core.auth import RateLimiter
from app.core.errors import ExecError, NotFoundError, PathEscapeError, ValidationFailure
from app.core.paths import resolve_within
from app.core.redactor import get_redactor
from app.core.safe_exec import safe_run_async
from app.db.models_ext import CostLedger
from app.db.session import session_scope
from app.patcher.adaptive import (
    PatchApplyError,
    PatchBatchResult,
    SyntaxValidationError,
    apply_patch_text,
)

DEFAULT_MAX_SLICED_TOKENS: Final[int] = 1_200
StageName = Literal[
    "stage_0_syntax_stubs",
    "stage_1_lint_type",
    "stage_2_targeted_tests",
    "stage_3_security",
]


@dataclass(frozen=True, slots=True)
class StageCommand:
    """Verification stage command definition executed by MCP harness verify tools."""

    stage: StageName
    tool: str
    args: tuple[str, ...]
    timeout_s: float = 120.0


@dataclass(frozen=True, slots=True)
class StageOutcome:
    """Captured result from executing a single verification stage."""

    stage: StageName
    tool: str
    passed: bool
    raw_output: str
    returncode: int | None = 0


StageRunnerFn = Callable[[StageCommand, Path], Awaitable[StageOutcome]]


@dataclass(frozen=True, slots=True)
class SlicedLog:
    """Compact bounded verification diagnostic snippet."""

    tool: str
    rendered: str
    truncated: bool


def slice_verification_log(
    raw_output: str,
    *,
    tool: str = "generic",
    max_tokens: int = DEFAULT_MAX_SLICED_TOKENS,
) -> SlicedLog:
    """Return a bounded diagnostic slice prioritizing error/failure lines."""
    max_chars = max(200, max_tokens * 4)
    cleaned = raw_output.strip()
    if len(cleaned) <= max_chars:
        return SlicedLog(tool=tool, rendered=cleaned, truncated=False)
    lines = cleaned.splitlines()
    hit_lines = [
        ln
        for ln in lines
        if any(tok in ln.lower() for tok in ("error", "fail", "exception", "traceback", "assert"))
    ]
    chosen = "\n".join(hit_lines) if hit_lines else cleaned
    if len(chosen) > max_chars:
        head = chosen[: max_chars // 2]
        tail = chosen[-(max_chars // 2) :]
        return SlicedLog(tool=tool, rendered=f"{head}\n...[truncated]...\n{tail}", truncated=True)
    return SlicedLog(tool=tool, rendered=chosen, truncated=True)


async def _default_stage_runner(cmd: StageCommand, repo_root: Path) -> StageOutcome:
    try:
        res = await safe_run_async(list(cmd.args), cwd=repo_root, timeout_s=cmd.timeout_s)
    except ExecError as exc:
        return StageOutcome(
            stage=cmd.stage,
            tool=cmd.tool,
            passed=False,
            raw_output=str(exc),
            returncode=None,
        )
    combined = f"{res.stdout}\n{res.stderr}".strip()
    return StageOutcome(
        stage=cmd.stage,
        tool=cmd.tool,
        passed=(res.returncode == 0 and not res.timed_out),
        raw_output=combined,
        returncode=res.returncode,
    )


def run_builtin_stage0(repo_root: Path, rel_paths: Sequence[str]) -> StageOutcome:
    """Fast local syntax check on touched Python/JSON files."""
    errors: list[str] = []
    for rel in rel_paths:
        target = repo_root / rel
        if not target.is_file():
            continue
        suffix = target.suffix.lower()
        try:
            text = target.read_text(encoding="utf-8-sig")
            if suffix == ".py":
                ast.parse(text, filename=rel)
            elif suffix == ".json":
                json.loads(text)
        except (OSError, SyntaxError, ValueError) as exc:
            errors.append(f"{rel}: {exc}")
    if errors:
        return StageOutcome(
            stage="stage_0_syntax_stubs",
            tool="syntax",
            passed=False,
            raw_output="\n".join(errors),
            returncode=1,
        )
    return StageOutcome(
        stage="stage_0_syntax_stubs",
        tool="syntax",
        passed=True,
        raw_output="",
        returncode=0,
    )


_HARNESS_RO_ANNOT = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
_HARNESS_EDIT_ANNOT = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
)

_MAX_QUERY_CHARS: Final[int] = 500
_MAX_PATCH_PAYLOAD_CHARS: Final[int] = 500_000
_MAX_DIFF_CHARS: Final[int] = 250_000
_MAX_SUMMARY_CHARS: Final[int] = 4_000
_MIN_TOKEN_BUDGET: Final[int] = 100
_MAX_TOKEN_BUDGET: Final[int] = 16_000
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z]:")

_STAGE_ORDER: Final[dict[str, int]] = {
    "stage_0_syntax_stubs": 0,
    "stage_1_lint_type": 1,
    "stage_2_targeted_tests": 2,
    "stage_3_security": 3,
}


def _validate_rel_path(repo_root: Path, raw_path: str, *, must_exist: bool = False) -> str:
    """Validate and normalize a repository-relative path, rejecting traversal or escapes."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        raise PathEscapeError("empty path is not allowed")
    parts = [part for part in cleaned.split("/") if part]
    if ".." in parts or cleaned.startswith("/") or _DRIVE_RE.match(cleaned):
        raise PathEscapeError(f"path traversal rejected: {raw_path!r}")
    resolved = resolve_within(cleaned, [repo_root], must_exist=must_exist)
    return resolved.relative_to(repo_root).as_posix()


def _parse_symbol_query(
    repo_root: Path,
    query_or_symbol: str,
) -> tuple[str | None, str | None]:
    """Parse 'path/to/file.py::Symbol' or 'path/to/file.py:Symbol' or plain symbol/query."""
    stripped = query_or_symbol.strip()
    if "::" in stripped:
        file_part, sym_part = stripped.split("::", 1)
        norm_rel = _validate_rel_path(repo_root, file_part, must_exist=True)
        sym = sym_part.strip() or None
        return norm_rel, sym

    # Handle single ':' only when it is not a Windows drive letter and left side looks like a path
    if ":" in stripped and not _DRIVE_RE.match(stripped):
        left, right = stripped.split(":", 1)
        if ("/" in left or "\\" in left or "." in left) and right.strip():
            norm_rel = _validate_rel_path(repo_root, left, must_exist=True)
            return norm_rel, right.strip()

    # Reject explicit traversal payloads passed as query strings
    cleaned = stripped.replace("\\", "/")
    if ".." in cleaned.split("/") or cleaned.startswith("/") or _DRIVE_RE.match(cleaned):
        raise PathEscapeError(f"path traversal rejected in query: {query_or_symbol!r}")

    return None, stripped


def _build_repomap_sync(
    repo_root: Path,
    focus_files: Sequence[str],
    token_budget: int,
    graph: CodeGraph | None,
) -> str:
    norm_focus = [_validate_rel_path(repo_root, item, must_exist=False) for item in focus_files]
    if norm_focus:
        result = build_focus_repo_map(
            repo_root,
            focus_files=norm_focus,
            graph=graph,
            token_budget=token_budget,
        )
    else:
        result = build_repo_map(
            repo_root,
            graph=graph,
            token_budget=token_budget,
        )
    header = (
        f"# RepoMap sha256={result.map_sha256[:16]} "
        f"tokens={result.tokens} "
        f"files={len(result.files_included)}/{result.total_repo_files}"
    )
    if not result.text:
        return f"{header}\n(no indexed source files)"
    return f"{header}\n{result.text}"


def _build_symbol_context_sync(
    repo_root: Path,
    query_or_symbol: str,
    token_budget: int,
    graph: CodeGraph | None,
) -> tuple[list[tuple[str, str | None]], str, list[tuple[str, int]]]:
    """Resolve query into validated (file, symbol) targets and return search hits for LSP lookup."""
    explicit_file, symbol_query = _parse_symbol_query(repo_root, query_or_symbol)
    targets: list[tuple[str, str | None]] = []
    search_hits: list[tuple[str, int]] = []

    if explicit_file is not None:
        targets.append((explicit_file, symbol_query))
        return targets, symbol_query or explicit_file, search_hits

    if symbol_query is None:
        return targets, "", search_hits
    seen_files: set[str] = set()
    sym_hint: str | None = symbol_query if _IDENT_RE.match(symbol_query) else None

    if graph is not None and sym_hint is not None:
        for gsym in graph.find(sym_hint):
            if gsym.file not in seen_files:
                candidate = repo_root / gsym.file
                if candidate.is_file():
                    seen_files.add(gsym.file)
                    targets.append((gsym.file, sym_hint))
                    search_hits.append((gsym.file, max(1, gsym.line_start or 1)))
            if len(targets) >= 4:
                break

    if len(targets) < 4:
        search_res = search_text(repo_root, symbol_query, max_hits=20)
        def_targets: list[tuple[str, str | None]] = []
        ref_targets: list[tuple[str, str | None]] = []
        for match in search_res.matches:
            if match.file in seen_files:
                continue
            seen_files.add(match.file)
            search_hits.append((match.file, match.line))
            if sym_hint is not None:
                try:
                    extract_symbol_slice(repo_root, match.file, sym_hint)
                    def_targets.append((match.file, sym_hint))
                    continue
                except (NotFoundError, ValidationFailure, PathEscapeError):
                    ref_targets.append((match.file, None))
                    continue
            ref_targets.append((match.file, None))

        for item in (*def_targets, *ref_targets):
            if len(targets) >= 4:
                break
            targets.append(item)

    return targets, symbol_query, search_hits


def _pack_context_sync(
    repo_root: Path,
    targets: Sequence[tuple[str, str | None]],
    token_budget: int,
    graph: CodeGraph | None,
    lsp_notes: Sequence[str],
) -> str:
    report = pack_task_context(
        repo_root,
        targets=targets,
        graph=graph,
        token_budget=token_budget,
    )
    parts: list[str] = [
        (
            f"# SymbolContext tokens={report.tokens_used}/{report.budget_tokens} "
            f"slices={len(report.included_slices)} "
            f"expanded={len(report.auto_expanded_deps)}"
        )
    ]
    if lsp_notes:
        parts.append("# LSP/Index Locations\n" + "\n".join(lsp_notes))
    if report.rendered:
        parts.append(report.rendered)
    return "\n\n".join(parts)


def _apply_patches_sync(repo_root: Path, patches_payload: str) -> PatchBatchResult:
    return apply_patch_text(repo_root, patches_payload)


def _query_cpac_sync(
    session_factory: sessionmaker[Session],
    project_id: str,
) -> dict[str, object]:
    with session_scope(session_factory) as session:
        rows = list(
            session.scalars(
                select(CostLedger).where(CostLedger.project_id == project_id)
            ).all()
        )

    total_calls = len(rows)
    tokens_in = sum(r.tokens_in for r in rows)
    tokens_cache_read = sum(r.tokens_cache_read for r in rows)
    tokens_cache_write = sum(r.tokens_cache_write for r in rows)
    tokens_out = sum(r.tokens_out for r in rows)
    total_cost = round(sum(r.estimated_cost_usd for r in rows), 10)
    cache_savings = round(sum(r.cache_savings_usd for r in rows), 10)

    total_all_in = tokens_in + tokens_cache_read + tokens_cache_write
    cache_hit_ratio = (tokens_cache_read / total_all_in) if total_all_in > 0 else 0.0

    task_attempts: dict[str, int] = {}
    for idx, row in enumerate(rows):
        tid = row.task_id if row.task_id else f"call-{idx}"
        task_attempts[tid] = task_attempts.get(tid, 0) + 1

    accepted_tasks = len(task_attempts)
    first_pass_count = sum(1 for attempts in task_attempts.values() if attempts == 1)
    first_pass_rate = (first_pass_count / accepted_tasks) if accepted_tasks > 0 else 0.0
    cpac_usd = round(total_cost / accepted_tasks, 10) if accepted_tasks > 0 else None

    return {
        "project_id": project_id,
        "total_calls": total_calls,
        "accepted_tasks": accepted_tasks,
        "cpac_usd": cpac_usd,
        "total_cost_usd": total_cost,
        "cache_savings_usd": cache_savings,
        "cache_hit_ratio": round(cache_hit_ratio, 6),
        "cache_hit_pct": round(cache_hit_ratio * 100.0, 2),
        "first_pass_rate": round(first_pass_rate, 6),
        "tokens_in": tokens_in,
        "tokens_cache_read": tokens_cache_read,
        "tokens_cache_write": tokens_cache_write,
        "tokens_out": tokens_out,
    }


def render_mcp_client_config(
    repo_root: Path,
    *,
    project_id: str = "<project-id>",
    python_executable: str = "python",
) -> str:
    """Render copy-paste MCP JSON configs for Antigravity, Claude Code, and Cursor (no secrets)."""
    resolved_repo = repo_root.resolve().as_posix()
    entry: dict[str, object] = {
        "command": python_executable,
        "args": ["-m", "app.mcp_server.server", "--enable-harness"],
        "env": {
            "GLADRON_PROJECT_ID": project_id,
            "GLADRON_REPO_ROOT": resolved_repo,
            "GLADRON_MCP_TOKEN": "${GLADRON_MCP_TOKEN}",  # nosec B105
        },
    }
    payload: dict[str, object] = {
        "antigravity": {"mcpServers": {"gladron-harness": entry}},
        "claude_code": {"mcpServers": {"gladron-harness": entry}},
        "cursor": {"mcpServers": {"gladron-harness": entry}},
    }
    return json.dumps(payload, indent=2) + "\n"


def register_harness_tools(
    server: FastMCP,
    *,
    project_id: str,
    repo_root: Path,
    token_check: Callable[[], None],
    rate: RateLimiter,
    session_factory: sessionmaker[Session] | None = None,
    graph_provider: Callable[[], CodeGraph | None] | None = None,
    lsp_bridge: LspBridge | None = None,
    verify_commands: Sequence[StageCommand] = (),
    stage_runner: StageRunnerFn | None = None,
    max_sliced_tokens: int = DEFAULT_MAX_SLICED_TOKENS,
    diff_reviewer: CrossModelDiffReviewer | None = None,
    review_models: Sequence[ReviewCandidateModel] = (),
    review_policy: DiffReviewPolicy | None = None,
    author_provider: str = "external-ide",
    author_model: str = "external-ide",
) -> None:
    """Register the five V5 Harness MCP tools on a FastMCP server with auth and rate guards."""
    default_project_id = project_id
    resolved_root = repo_root.resolve()
    ordered_commands = tuple(sorted(verify_commands, key=lambda c: _STAGE_ORDER[c.stage]))
    runner = stage_runner if stage_runner is not None else _default_stage_runner
    active_policy = review_policy if review_policy is not None else DiffReviewPolicy()

    def _guard() -> str | None:
        try:
            token_check()
        except Exception:
            return "unauthorized"

        if not rate.allow(f"mcp:{default_project_id}"):
            return "rate limited"

        return None

    def _get_graph() -> CodeGraph | None:
        if graph_provider is None:
            return None
        return graph_provider()

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_repomap(
        focus_files: list[str] | None = None,
        token_budget: int = 2000,
    ) -> str:
        """Return a byte-stable PageRank repository skeleton map (0 LLM tokens)."""
        err = _guard()
        if err is not None:
            return err

        if token_budget < _MIN_TOKEN_BUDGET or token_budget > _MAX_TOKEN_BUDGET:
            return (
                f"error: token_budget must be between {_MIN_TOKEN_BUDGET} and {_MAX_TOKEN_BUDGET}"
            )

        focus = list(focus_files) if focus_files is not None else []
        if len(focus) > 100:
            return "error: focus_files exceeds 100 items"

        try:
            return await asyncio.to_thread(
                _build_repomap_sync,
                resolved_root,
                focus,
                token_budget,
                _get_graph(),
            )
        except PathEscapeError as exc:
            return f"error: path escape rejected: {exc}"
        except Exception as exc:
            return f"error: repomap failed: {exc}"

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_symbol_context(
        query_or_symbol: str,
        token_budget: int = 2500,
    ) -> str:
        """Run 0-token search + LSP/CodeGraph + anti-over-pruning context packing."""
        err = _guard()
        if err is not None:
            return err

        if not query_or_symbol.strip():
            return "error: query_or_symbol must not be blank"
        if len(query_or_symbol) > _MAX_QUERY_CHARS:
            return f"error: query_or_symbol exceeds {_MAX_QUERY_CHARS} characters"
        if token_budget < _MIN_TOKEN_BUDGET or token_budget > _MAX_TOKEN_BUDGET:
            return (
                f"error: token_budget must be between {_MIN_TOKEN_BUDGET} and {_MAX_TOKEN_BUDGET}"
            )

        graph = _get_graph()
        try:
            targets, label, search_hits = await asyncio.to_thread(
                _build_symbol_context_sync,
                resolved_root,
                query_or_symbol,
                token_budget,
                graph,
            )
        except PathEscapeError as exc:
            return f"error: path escape rejected: {exc}"
        except NotFoundError as exc:
            return f"error: target not found: {exc}"
        except Exception as exc:
            return f"error: symbol lookup failed: {exc}"

        if not targets:
            return f"NO MATCHES FOUND for {label!r}"

        lsp_notes: list[str] = []
        if lsp_bridge is not None and search_hits:
            hit_file, hit_line = search_hits[0]
            try:
                defs = await lsp_bridge.goto_definition(hit_file, hit_line, 1)
                lsp_notes.extend(f"def {loc.file}:{loc.line}:{loc.col}" for loc in defs[:5])
                refs = await lsp_bridge.find_references(hit_file, hit_line, 1)
                lsp_notes.extend(f"ref {loc.file}:{loc.line}:{loc.col}" for loc in refs[:5])
            except Exception as exc:
                lsp_notes.append(f"lsp_fallback: {exc}")

        try:
            return await asyncio.to_thread(
                _pack_context_sync,
                resolved_root,
                targets,
                token_budget,
                graph,
                lsp_notes,
            )
        except PathEscapeError as exc:
            return f"error: path escape rejected: {exc}"
        except (NotFoundError, ValidationFailure) as exc:
            return f"error: context packing failed: {exc}"

    @server.tool(annotations=_HARNESS_EDIT_ANNOT)
    async def gladron_apply_and_verify(
        patches_payload: str,
        run_gates: bool = True,
    ) -> str:
        """Apply atomic AdaptivePatcher blocks and run fast-first VerifyLoop gates."""
        err = _guard()
        if err is not None:
            return err

        if not patches_payload.strip():
            return "error: patches_payload must not be blank"
        if len(patches_payload) > _MAX_PATCH_PAYLOAD_CHARS:
            return f"error: patches_payload exceeds {_MAX_PATCH_PAYLOAD_CHARS} characters"

        try:
            batch = await asyncio.to_thread(_apply_patches_sync, resolved_root, patches_payload)
        except PathEscapeError as exc:
            return f"error: path escape rejected: {exc}"
        except SyntaxValidationError as exc:
            return f"error: syntax validation failed (rolled back): {exc}"
        except (PatchApplyError, ValidationFailure) as exc:
            return f"error: patch apply failed (rolled back): {exc}"

        touched_files = sorted(set(batch.applied_files) | set(batch.deleted_files))
        if not run_gates:
            return f"APPLIED OK (gates skipped): files={touched_files}"

        stages_passed = 0
        if touched_files:
            s0: StageOutcome = await asyncio.to_thread(
                run_builtin_stage0,
                resolved_root,
                touched_files,
            )
            if not s0.passed:
                sliced = slice_verification_log(
                    s0.raw_output,
                    tool=s0.tool,
                    max_tokens=max_sliced_tokens,
                )
                return f"VERIFY FAILED ({s0.stage}):\n{sliced.rendered}"
            stages_passed += 1

        for cmd in ordered_commands:
            outcome = await runner(cmd, resolved_root)
            if not outcome.passed:
                sliced = slice_verification_log(
                    outcome.raw_output,
                    tool=outcome.tool,
                    max_tokens=max_sliced_tokens,
                )
                return f"VERIFY FAILED ({outcome.stage}):\n{sliced.rendered}"
            stages_passed += 1

        return f"VERIFIED OK: files={touched_files} stages_passed={stages_passed}"

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_review_diff(
        unified_diff: str,
        task_summary: str,
    ) -> str:
        """Run deterministic diff risk classification and optional cross-model review."""
        err = _guard()
        if err is not None:
            return err

        if not unified_diff.strip():
            return "error: unified_diff must not be blank"
        if len(unified_diff) > _MAX_DIFF_CHARS:
            return f"error: unified_diff exceeds {_MAX_DIFF_CHARS} characters"
        if len(task_summary) > _MAX_SUMMARY_CHARS:
            return f"error: task_summary exceeds {_MAX_SUMMARY_CHARS} characters"

        assessment = assess_diff_risk(unified_diff, policy=active_policy)

        if diff_reviewer is not None and review_models:
            try:
                verdict = await diff_reviewer.review_diff(
                    task_criteria=task_summary,
                    unified_diff=unified_diff,
                    affected_signatures=(),
                    author_provider=author_provider,
                    author_model=author_model,
                    available_models=review_models,
                    policy=active_policy,
                )
            except Exception as exc:
                return f"error: cross-model review failed: {exc}"

            return json.dumps(
                {
                    "risk_level": verdict.risk_level,
                    "risk_reasons": assessment.reasons,
                    "changed_files": assessment.files_touched,
                    "approved": verdict.approved,
                    "skipped": verdict.skipped,
                    "cross_family": verdict.cross_family,
                    "reviewer_model": verdict.reviewer_model,
                    "fallback_reason": verdict.fallback_reason,
                    "blocking_issues": [issue.model_dump() for issue in verdict.blocking_issues],
                    "non_blocking_notes": verdict.non_blocking_notes,
                },
                indent=2,
            )

        return json.dumps(
            {
                "risk_level": assessment.risk_level,
                "risk_reasons": assessment.reasons,
                "changed_files": assessment.files_touched,
                "added_lines": assessment.lines_added,
                "removed_lines": assessment.lines_removed,
                "deleted_test_or_assert": assessment.deleted_test_or_assertion,
                "approved": assessment.risk_level != "HIGH",
                "skipped": True,
                "cross_family": False,
                "reviewer_model": "deterministic-only",
                "blocking_issues": [],
                "non_blocking_notes": [
                    "Deterministic risk classification only; configure CrossModelDiffReviewer "
                    "to invoke cross-family LLM review on HIGH-risk diffs."
                ],
            },
            indent=2,
        )

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_cpac_report(project_id: str | None = None) -> str:
        """Return real CostLedger CPAC, cache hit %, and net USD savings summary."""
        err = _guard()
        if err is not None:
            return err

        target_pid = project_id.strip() if project_id is not None and project_id.strip() else ""
        resolved_pid = target_pid if target_pid else default_project_id

        if session_factory is None:
            return json.dumps(
                {
                    "project_id": resolved_pid,
                    "status": "no_database_configured",
                    "total_calls": 0,
                    "accepted_tasks": 0,
                    "cpac_usd": None,
                    "total_cost_usd": 0.0,
                    "cache_savings_usd": 0.0,
                    "cache_hit_ratio": 0.0,
                    "cache_hit_pct": 0.0,
                    "first_pass_rate": 0.0,  # nosec B105
                },
                indent=2,
            )

        try:
            report = await asyncio.to_thread(_query_cpac_sync, session_factory, resolved_pid)
        except Exception as exc:
            return f"error: cpac report failed: {exc}"

        return json.dumps(report, indent=2)

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_find(
        query: str,
        top_k: int = 6,
        project_id: str | None = None,
    ) -> str:
        """Zero-token Hybrid RRF search (SQLite FTS5 + Git Co-Change + Seeded PPR) in <300 tokens."""
        err = _guard()
        if err is not None:
            return err

        if not query.strip():
            return "error: query must not be blank"
        if len(query) > _MAX_QUERY_CHARS:
            return f"error: query exceeds {_MAX_QUERY_CHARS} characters"
        clamped_k = max(1, min(15, int(top_k)))
        resolved_pid = (project_id or "").strip() or default_project_id

        def _run_find() -> str:
            db_path = resolved_root / ".gladron" / RETRIEVAL_INDEX_DB
            retriever = HybridRetriever(db_path, resolved_root)
            delta = retriever.sync_delta()
            hits = retriever.retrieve(query, top_k=clamped_k, graph=_get_graph())
            payload = {
                "project_id": resolved_pid,
                "indexed_files": delta.total_indexed_files,
                "co_change_edges": delta.co_change_edges,
                "results": [
                    {
                        "path": h.path,
                        "rrf_score": round(h.rrf_score, 5),
                        "symbols": list(h.matched_symbols[:6]),
                        "ranks": {
                            "bm25": h.bm25_rank,
                            "co_change": h.co_change_rank,
                            "ppr": h.ppr_rank,
                        },
                    }
                    for h in hits
                ],
            }
            return get_redactor().redact(json.dumps(payload, indent=2))

        try:
            return await asyncio.to_thread(_run_find)
        except Exception as exc:
            return f"error: gladron_find failed: {exc}"

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_slice(
        target: str,
        max_tokens: int = 500,
        project_id: str | None = None,
    ) -> str:
        """Return ONLY the exact AST symbol body + signature + 1-hop summary capped to max_tokens."""
        err = _guard()
        if err is not None:
            return err

        if not target.strip():
            return "error: target must not be blank"
        if len(target) > _MAX_QUERY_CHARS:
            return f"error: target exceeds {_MAX_QUERY_CHARS} characters"
        budget = max(_MIN_TOKEN_BUDGET, min(2_000, int(max_tokens)))
        _ = project_id

        graph = _get_graph()
        try:
            targets, label, _ = await asyncio.to_thread(
                _build_symbol_context_sync,
                resolved_root,
                target,
                budget,
                graph,
            )
            if not targets:
                return f"NO MATCHES FOUND for {label!r}"
            packed = await asyncio.to_thread(
                _pack_context_sync,
                resolved_root,
                targets[:2],
                budget,
                graph,
                (),
            )
            return get_redactor().redact(packed)
        except PathEscapeError as exc:
            return f"error: path escape rejected: {exc}"
        except (NotFoundError, ValidationFailure) as exc:
            return f"error: gladron_slice failed: {exc}"
        except Exception as exc:
            return f"error: gladron_slice failed: {exc}"

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_callers(
        symbol: str,
        depth: int = 1,
        project_id: str | None = None,
    ) -> str:
        """Return incoming call sites and dependent files (file:line) without repo-wide grep."""
        err = _guard()
        if err is not None:
            return err

        clean_sym = symbol.strip()
        if not clean_sym:
            return "error: symbol must not be blank"
        if len(clean_sym) > _MAX_QUERY_CHARS:
            return f"error: symbol exceeds {_MAX_QUERY_CHARS} characters"
        clamped_depth = max(1, min(2, int(depth)))
        resolved_pid = (project_id or "").strip() or default_project_id

        def _run_callers() -> str:
            graph = _get_graph()
            call_sites: list[dict[str, object]] = []
            seen_sites: set[tuple[str, int]] = set()
            dependent_files: list[str] = []

            if graph is not None:
                for gsym in graph.find(clean_sym):
                    for dep in graph.dependents(gsym.file, depth=clamped_depth):
                        if dep not in dependent_files:
                            dependent_files.append(dep)

            hits = search_text(resolved_root, clean_sym, max_hits=25)
            for m in hits.matches:
                key = (m.file, m.line)
                if key in seen_sites:
                    continue
                seen_sites.add(key)
                call_sites.append(
                    {
                        "file": m.file,
                        "line": m.line,
                        "snippet": m.text.strip()[:140],
                    }
                )
                if len(call_sites) >= 15:
                    break

            payload = {
                "project_id": resolved_pid,
                "symbol": clean_sym,
                "depth": clamped_depth,
                "dependent_files": dependent_files[:12],
                "call_sites": call_sites,
            }
            return get_redactor().redact(json.dumps(payload, indent=2))

        try:
            return await asyncio.to_thread(_run_callers)
        except Exception as exc:
            return f"error: gladron_callers failed: {exc}"

    @server.tool(annotations=_HARNESS_RO_ANNOT)
    async def gladron_verify(
        files: list[str] | None = None,
        project_id: str | None = None,
    ) -> str:
        """Run Stage 0/1/2 verification and return pre-sliced <700-token diagnostic JSON."""
        err = _guard()
        if err is not None:
            return err

        resolved_pid = (project_id or "").strip() or default_project_id
        raw_files = list(files) if files is not None else []
        if len(raw_files) > 100:
            return "error: files exceeds 100 items"

        try:
            validated_files = [
                _validate_rel_path(resolved_root, item, must_exist=False) for item in raw_files
            ]
        except PathEscapeError as exc:
            return f"error: path escape rejected: {exc}"

        stages: list[dict[str, object]] = []
        passed_all = True

        if validated_files:
            s0: StageOutcome = await asyncio.to_thread(
                run_builtin_stage0,
                resolved_root,
                validated_files,
            )
            sliced_s0 = (
                ""
                if s0.passed
                else slice_verification_log(
                    s0.raw_output,
                    tool=s0.tool,
                    max_tokens=min(700, max_sliced_tokens),
                ).rendered
            )
            stages.append(
                {
                    "stage": s0.stage,
                    "tool": s0.tool,
                    "passed": s0.passed,
                    "diagnostics": sliced_s0,
                }
            )
            if not s0.passed:
                passed_all = False

        if passed_all:
            for cmd in ordered_commands:
                outcome = await runner(cmd, resolved_root)
                sliced = (
                    ""
                    if outcome.passed
                    else slice_verification_log(
                        outcome.raw_output,
                        tool=outcome.tool,
                        max_tokens=min(700, max_sliced_tokens),
                    ).rendered
                )
                stages.append(
                    {
                        "stage": outcome.stage,
                        "tool": outcome.tool,
                        "passed": outcome.passed,
                        "diagnostics": sliced,
                    }
                )
                if not outcome.passed:
                    passed_all = False
                    break

        payload = {
            "project_id": resolved_pid,
            "passed": passed_all,
            "files_checked": validated_files,
            "stages": stages,
        }
        return get_redactor().redact(json.dumps(payload, indent=2))
