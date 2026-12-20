"""Tests for V5 External IDE MCP Harness Tools, auth/rate limits, path bounds, and CLI config."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from mcp.types import CallToolResult
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.fastmcp import FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.mcpserver import MCPServer as FastMCP

from app.audit.diff_applier import (
    CrossModelDiffReviewer,
    DiffReviewPolicy,
    ReviewCandidateModel,
)
from app.core.auth import RateLimiter
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.types import CompletionResponse, LLMMessage, Usage
from app.mcp_server.harness_tools import StageCommand, StageOutcome
from app.mcp_server.server import build_server, main
from app.mcp_server.state import ActiveTask, McpState
from app.memory.context_builder import estimate_tokens


async def _call_tool(
    server: FastMCP,
    name: str,
    args: Mapping[str, object] | None = None,
) -> str:
    """Invoke a registered FastMCP tool in-process and return its text payload."""
    res = await server.call_tool(name, dict(args or {}))
    assert isinstance(res, CallToolResult)
    assert len(res.content) > 0
    item = res.content[0]
    assert hasattr(item, "text")
    return str(item.text)


class _FakeDiffReviewClient:
    """Deterministic fake cross-model review client counting invocations."""

    def __init__(self, *, approved: bool = True) -> None:
        self.calls: list[ReviewCandidateModel] = []
        self._approved = approved

    async def review(
        self,
        candidate: ReviewCandidateModel,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int,
    ) -> CompletionResponse:
        assert max_tokens > 0
        assert len(messages) == 2
        self.calls.append(candidate)
        payload = {
            "approved": self._approved,
            "blocking_issues": [],
            "non_blocking_notes": [f"reviewed by {candidate.model}"],
        }
        return CompletionResponse(
            text=json.dumps(payload),
            provider=candidate.provider,
            model=candidate.model,
            usage=Usage(tokens_in=120, tokens_out=40),
        )


def _init_sample_repo(repo_root: Path) -> None:
    """Create a small deterministic Python repository for MCP harness testing."""
    src = repo_root / "src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (src / "math_utils.py").write_text(
        '"""Math utility helpers."""\n\n'
        "def compute_total(values: list[int]) -> int:\n"
        '    """Return sum of values."""\n'
        "    return sum(values)\n",
        encoding="utf-8",
        newline="\n",
    )
    (src / "service.py").write_text(
        '"""Service layer calling math_utils."""\n\n'
        "from src.math_utils import compute_total\n\n"
        "def run_invoice(items: list[int]) -> int:\n"
        '    """Compute invoice total."""\n'
        "    return compute_total(items)\n",
        encoding="utf-8",
        newline="\n",
    )
    (src / "auth_policy.py").write_text(
        '"""Security policy helper."""\n\n'
        "def allow_request(role: str) -> bool:\n"
        '    """Check admin role."""\n'
        '    return role == "admin"\n',
        encoding="utf-8",
        newline="\n",
    )


def _setup_ledger_db(
    tmp_path: Path, project_id: str, repo_root: Path,
) -> tuple[Engine, sessionmaker[Session]]:
    engine = make_engine(tmp_path / "mcp_harness.db")
    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)
    with session_scope(sf) as session:
        session.add(
            Project(
                id=project_id,
                name="MCP Harness Demo",
                target_repo_path=str(repo_root),
            )
        )
        session.add(
            CostLedger(
                project_id=project_id,
                purpose="code_edit",
                provider="anthropic",
                model="claude-sonnet-4-6",
                tokens_in=200,
                tokens_out=150,
                tokens_cache_read=0,
                tokens_cache_write=4_000,
                estimated_cost_usd=0.018,
                cache_savings_usd=0.0,
                mode="mcp",
                task_id="task-1",
            )
        )
        session.add(
            CostLedger(
                project_id=project_id,
                purpose="code_edit",
                provider="anthropic",
                model="claude-sonnet-4-6",
                tokens_in=200,
                tokens_out=120,
                tokens_cache_read=4_000,
                tokens_cache_write=0,
                estimated_cost_usd=0.004,
                cache_savings_usd=0.0108,
                mode="mcp",
                task_id="task-2",
            )
        )
    return engine, sf


@pytest.mark.asyncio
async def test_mcp_harness_tools_all_five_work_and_respect_auth_and_path_bounds(
    tmp_path: Path,
) -> None:
    """All 5 MCP harness tools work, preserve original 4 tools, enforce auth/rate, and block escapes."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_sample_repo(repo)
    outside_file = tmp_path / "outside.py"

    project_id = "proj_mcp_v5"
    token = "secret_mcp_token_v5"
    engine, sf = _setup_ledger_db(tmp_path, project_id, repo)

    try:
        state = McpState()
        prompt_path = repo / ".gladron" / "tasks" / "task_1.md"
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text("# Active Task 1\nImplement feature.", encoding="utf-8", newline="\n")
        state.set_active(
            ActiveTask(
                project_id=project_id,
                module_order=1,
                attempt=1,
                worktree=repo,
                prompt_path=prompt_path,
                rules_text="Follow AGENTS.md strictly.",
                handoff_path=repo / ".gladron" / "handoff" / "mod-1.json",
                created_at=datetime.now(UTC),
            )
        )

        review_client = _FakeDiffReviewClient(approved=True)
        reviewer = CrossModelDiffReviewer(
            review_client,
            policy=DiffReviewPolicy(min_review_risk="HIGH"),
        )
        review_models = (
            ReviewCandidateModel(provider="anthropic", model="claude-sonnet-4-6"),
            ReviewCandidateModel(provider="google", model="gemini-2.5-pro"),
        )

        fail_stage_flag = {"should_fail": False}

        async def _fake_stage_runner(cmd: StageCommand, cwd: Path) -> StageOutcome:
            assert cwd == repo.resolve()
            if fail_stage_flag["should_fail"]:
                noisy_log = "\n".join(
                    [f"INFO noisy line {i}" for i in range(400)]
                    + [
                        "src/math_utils.py:4: error: Incompatible return value type "
                        '(got "str", expected "int")  [return-value]'
                    ]
                )
                return StageOutcome(
                    stage=cmd.stage,
                    tool=cmd.tool,
                    passed=False,
                    raw_output=noisy_log,
                )
            return StageOutcome(stage=cmd.stage, tool=cmd.tool, passed=True, raw_output="OK")

        server = build_server(
            state=state,
            project_id=project_id,
            token=token,
            rate=RateLimiter(rate_per_s=200.0, burst=200),
            token_supplier=lambda: token,
            repo_root=repo,
            session_factory=sf,
            verify_commands=(
                StageCommand(stage="stage_1_lint_type", tool="mypy", args=("mypy", "src")),
            ),
            stage_runner=_fake_stage_runner,
            diff_reviewer=reviewer,
            review_models=review_models,
            author_provider="anthropic",
            author_model="claude-sonnet-4-6",
        )

        # 0. Verify all 4 original tools + 5 harness tools + 4 code-search tools = 13 total tools
        tools = await server.list_tools()
        tool_names = sorted(t.name for t in tools)
        assert tool_names == [
            "gladron_apply_and_verify",
            "gladron_ask_brain",
            "gladron_callers",
            "gladron_cpac_report",
            "gladron_find",
            "gladron_get_rules",
            "gladron_get_task",
            "gladron_repomap",
            "gladron_report_done",
            "gladron_review_diff",
            "gladron_slice",
            "gladron_symbol_context",
            "gladron_verify",
        ]

        # Original 4 worker tools still intact
        assert "Active Task 1" in await _call_tool(server, "gladron_get_task")
        assert "Follow AGENTS.md" in await _call_tool(server, "gladron_get_rules")

        # 1. gladron_repomap (deterministic & byte-stable)
        rm1 = await _call_tool(server, "gladron_repomap", {"token_budget": 1500})
        rm2 = await _call_tool(server, "gladron_repomap", {"token_budget": 1500})
        assert rm1 == rm2
        assert rm1.startswith("# RepoMap sha256=")
        assert "src/math_utils.py" in rm1
        assert "src/service.py" in rm1

        rm_focus = await _call_tool(
            server,
            "gladron_repomap",
            {"focus_files": ["src/service.py"], "token_budget": 1200},
        )
        assert "src/service.py" in rm_focus

        # 2. gladron_symbol_context (0-token search + anti-over-pruning expansion)
        ctx = await _call_tool(
            server,
            "gladron_symbol_context",
            {"query_or_symbol": "compute_total", "token_budget": 2000},
        )
        assert ctx.startswith("# SymbolContext")
        assert "def compute_total" in ctx

        ctx_explicit = await _call_tool(
            server,
            "gladron_symbol_context",
            {"query_or_symbol": "src/service.py::run_invoice", "token_budget": 2000},
        )
        assert "def run_invoice" in ctx_explicit
        assert "compute_total" in ctx_explicit

        # 3. gladron_apply_and_verify (valid patch, syntax rollback, and gate fail log slice)
        valid_patch = (
            '<<<FILE path="src/math_utils.py" mode="search_replace">>>\n'
            "<<<SEARCH>>>\n"
            "    return sum(values)\n"
            "<<<REPLACE>>>\n"
            "    return sum(values) if values else 0\n"
            "<<<END_PATCH>>>\n"
        )
        apply_ok = await _call_tool(
            server,
            "gladron_apply_and_verify",
            {"patches_payload": valid_patch, "run_gates": True},
        )
        assert apply_ok.startswith("VERIFIED OK:")
        assert "if values else 0" in (repo / "src" / "math_utils.py").read_text(encoding="utf-8")

        broken_syntax_patch = (
            '<<<FILE path="src/math_utils.py" mode="full">>>\n'
            "def compute_total(:\n"
            "<<<END_PATCH>>>\n"
        )
        apply_bad_syntax = await _call_tool(
            server,
            "gladron_apply_and_verify",
            {"patches_payload": broken_syntax_patch, "run_gates": True},
        )
        assert "syntax validation failed" in apply_bad_syntax
        # Disk stayed clean (atomic rollback)
        assert "if values else 0" in (repo / "src" / "math_utils.py").read_text(encoding="utf-8")

        fail_stage_flag["should_fail"] = True
        gate_fail_patch = (
            '<<<FILE path="src/math_utils.py" mode="search_replace">>>\n'
            "<<<SEARCH>>>\n"
            "    return sum(values) if values else 0\n"
            "<<<REPLACE>>>\n"
            "    total = sum(values) if values else 0\n"
            "    return total\n"
            "<<<END_PATCH>>>\n"
        )
        verify_fail = await _call_tool(
            server,
            "gladron_apply_and_verify",
            {"patches_payload": gate_fail_patch, "run_gates": True},
        )
        assert verify_fail.startswith("VERIFY FAILED (stage_1_lint_type):")
        assert "Incompatible return value type" in verify_fail
        assert estimate_tokens(verify_fail) <= 950
        fail_stage_flag["should_fail"] = False

        # 4. gladron_review_diff (LOW skipped; HIGH triggers cross-family reviewer)
        low_diff = (
            "--- a/src/math_utils.py\n"
            "+++ b/src/math_utils.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-    return sum(values)\n"
            "+    return sum(values) if values else 0\n"
        )
        low_res = json.loads(
            await _call_tool(
                server,
                "gladron_review_diff",
                {"unified_diff": low_diff, "task_summary": "Handle empty list"},
            )
        )
        assert low_res["risk_level"] == "LOW"
        assert low_res["skipped"] is True
        assert low_res["approved"] is True
        assert len(review_client.calls) == 0

        high_diff = (
            "--- a/src/auth_policy.py\n"
            "+++ b/src/auth_policy.py\n"
            "@@ -1,3 +1,3 @@\n"
            '-    return role == "admin"\n'
            '+    return role in {"admin", "operator"}\n'
        )
        high_res = json.loads(
            await _call_tool(
                server,
                "gladron_review_diff",
                {"unified_diff": high_diff, "task_summary": "Allow operator role"},
            )
        )
        assert high_res["risk_level"] == "HIGH"
        assert high_res["skipped"] is False
        assert high_res["cross_family"] is True
        assert high_res["approved"] is True
        assert high_res["reviewer_model"] == "google/gemini-2.5-pro"
        assert len(review_client.calls) == 1

        # 5. gladron_cpac_report (real CostLedger metrics)
        cpac_res = json.loads(await _call_tool(server, "gladron_cpac_report", {}))
        assert cpac_res["project_id"] == project_id
        assert cpac_res["total_calls"] == 2
        assert cpac_res["accepted_tasks"] == 2
        assert cpac_res["total_cost_usd"] == pytest.approx(0.022)
        assert cpac_res["cpac_usd"] == pytest.approx(0.011)
        assert cpac_res["cache_savings_usd"] == pytest.approx(0.0108)
        assert cpac_res["cache_hit_pct"] > 45.0

        # 6. Path escape blocking across repo-touching harness tools
        esc_repomap = await _call_tool(
            server,
            "gladron_repomap",
            {"focus_files": ["../../outside.py"]},
        )
        assert "path escape rejected" in esc_repomap

        esc_symbol = await _call_tool(
            server,
            "gladron_symbol_context",
            {"query_or_symbol": "../../outside.py::secret"},
        )
        assert "path escape rejected" in esc_symbol

        escape_patch = (
            '<<<FILE path="../outside.py" mode="full">>>\n'
            'EXPLOIT = "blocked"\n'
            "<<<END_PATCH>>>\n"
        )
        esc_apply = await _call_tool(
            server,
            "gladron_apply_and_verify",
            {"patches_payload": escape_patch, "run_gates": False},
        )
        assert "path escape rejected" in esc_apply
        assert not outside_file.exists()

        # 7. Auth enforcement across all 5 harness tools
        unauth_server = build_server(
            state=state,
            project_id=project_id,
            token=token,
            rate=RateLimiter(rate_per_s=100.0, burst=100),
            token_supplier=lambda: "wrong_token",
            repo_root=repo,
            session_factory=sf,
        )
        for tool_name, payload in (
            ("gladron_repomap", {}),
            ("gladron_symbol_context", {"query_or_symbol": "compute_total"}),
            ("gladron_apply_and_verify", {"patches_payload": valid_patch}),
            ("gladron_review_diff", {"unified_diff": low_diff, "task_summary": "x"}),
            ("gladron_cpac_report", {}),
        ):
            assert await _call_tool(unauth_server, tool_name, payload) == "unauthorized"

        # 8. Rate limiting enforcement across all 5 harness tools
        tight_rate = RateLimiter(rate_per_s=0.0001, burst=1)
        rate_server = build_server(
            state=state,
            project_id=project_id,
            token=token,
            rate=tight_rate,
            token_supplier=lambda: token,
            repo_root=repo,
            session_factory=sf,
        )
        # First call consumes burst=1
        first = await _call_tool(rate_server, "gladron_cpac_report", {})
        assert project_id in first
        # Subsequent calls are rate-limited
        for tool_name, payload in (
            ("gladron_repomap", {}),
            ("gladron_symbol_context", {"query_or_symbol": "compute_total"}),
            ("gladron_apply_and_verify", {"patches_payload": valid_patch}),
            ("gladron_review_diff", {"unified_diff": low_diff, "task_summary": "x"}),
            ("gladron_cpac_report", {}),
        ):
            assert await _call_tool(rate_server, tool_name, payload) == "rate limited"
    finally:
        engine.dispose()


def test_mcp_cli_print_client_config_outputs_ide_snippets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--print-client-config emits copy-paste MCP JSON for Antigravity, Claude Code, and Cursor."""
    rc = main(
        [
            "--print-client-config",
            "--repo-root",
            str(tmp_path),
            "--project-id",
            "proj_cli_test",
            "--python",
            "python3",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    for ide_key in ("antigravity", "claude_code", "cursor"):
        assert ide_key in parsed
        srv = parsed[ide_key]["mcpServers"]["gladron-harness"]
        assert srv["command"] == "python3"
        assert "--enable-harness" in srv["args"]
        assert srv["env"]["GLADRON_PROJECT_ID"] == "proj_cli_test"
        assert srv["env"]["GLADRON_MCP_TOKEN"] == "${GLADRON_MCP_TOKEN}"
        assert srv["env"]["GLADRON_REPO_ROOT"] == tmp_path.resolve().as_posix()
