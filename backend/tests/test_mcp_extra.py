"""Tests for extra Gladron MCP tools (CodeMap, TechIntel, ARR) and config writer."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Collection, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar

import pytest
from mcp.types import CallToolResult

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.fastmcp import FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.mcpserver import MCPServer as FastMCP

from app.codemap.provider import QueryResult
from app.codemap.service import CodeMapService
from app.core.auth import RateLimiter
from app.core.enums import Verdict
from app.core.errors import ValidationFailure
from app.mcp_server.config_writer import (
    McpConfigSchema,
    build_entry,
    load_mcp_config_schema,
    remove_entry,
    write_entry,
)
from app.mcp_server.extra_tools import ArrServiceProtocol as ArrService
from app.mcp_server.extra_tools import register_extra_tools
from app.mcp_server.server import build_server
from app.mcp_server.state import McpState
from app.techintel.flow import Alternative, DependencyDecision, DependencyFlow

T = TypeVar("T")


def _run_async(coro: Awaitable[T]) -> T:
    """Helper runner executing coroutine in mock runner."""
    raise RuntimeError("synchronous tools should not invoke run_async")


async def _call_tool(
    server: FastMCP,
    name: str,
    args: Mapping[str, object] | None = None,
) -> str:
    """Invoke tool through FastMCP in-process runner and extract text result."""
    res = await server.call_tool(name, dict(args) if args is not None else {})
    assert isinstance(res, CallToolResult)
    assert len(res.content) > 0
    item = res.content[0]
    assert hasattr(item, "text")
    return str(item.text)


class FakeCodeMapService(CodeMapService):
    """Fake CodeMapService recording calls and returning configured QueryResults."""

    def __init__(self, *, ok: bool = True, text: str = "map response") -> None:
        self.ok = ok
        self.text = text
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def query(self, project_id: str, question: str) -> QueryResult:
        self.calls.append(("query", (project_id, question)))
        return QueryResult(ok=self.ok, text=self.text, exit_code=0 if self.ok else 1, truncated=False)

    def path(self, project_id: str, source: str, target: str) -> QueryResult:
        self.calls.append(("path", (project_id, source, target)))
        return QueryResult(ok=self.ok, text=self.text, exit_code=0 if self.ok else 1, truncated=False)

    def explain(self, project_id: str, symbol: str) -> QueryResult:
        self.calls.append(("explain", (project_id, symbol)))
        return QueryResult(ok=self.ok, text=self.text, exit_code=0 if self.ok else 1, truncated=False)


class FakeDependencyFlow(DependencyFlow):
    """Fake DependencyFlow returning configured DependencyDecision."""

    def __init__(self, decision: DependencyDecision) -> None:
        self.decision = decision
        self.calls: list[dict[str, object]] = []

    def propose(
        self,
        project_id: str | None,
        *,
        name: str,
        ecosystem: Literal["pypi", "npm"],
        purpose: str,
        module_allows: Collection[str] | None = None,
    ) -> DependencyDecision:
        self.calls.append(
            {
                "project_id": project_id,
                "name": name,
                "ecosystem": ecosystem,
                "purpose": purpose,
                "module_allows": module_allows,
            }
        )
        return self.decision


class FakeArrService(ArrService):
    """Fake ArrService recording ARR creation requests."""

    def __init__(self, arr_id: str = "arr_test_123") -> None:
        self.arr_id = arr_id
        self.calls: list[dict[str, object]] = []

    def open(
        self,
        project_id: str,
        *,
        kind: Literal["contract", "adr"],
        target: str,
        title: str,
        justification: str,
        proposed_diff: str = "",
        module_id: str | None = None,
    ) -> str:
        self.calls.append(
            {
                "project_id": project_id,
                "kind": kind,
                "target": target,
                "title": title,
                "justification": justification,
                "proposed_diff": proposed_diff,
            }
        )
        return self.arr_id


# ============================================================================
# Tool Registration & Extra Tools Tests
# ============================================================================


@pytest.mark.asyncio
async def test_server_has_exactly_nine_tools_after_registration() -> None:
    """Verify registering extra tools yields exactly nine tools on the FastMCP server."""
    state = McpState()
    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(state=state, project_id="p1", token="tok", rate=rate)

    map_svc = FakeCodeMapService()
    decision = DependencyDecision(
        approved=True,
        needs_human=False,
        name="requests",
        ecosystem="pypi",
        pinned="2.31.0",
        verdict=Verdict.APPROVE,
        reasons=(),
        alternatives=(),
        profile_id="prof1",
        already_locked=False,
    )
    flow = FakeDependencyFlow(decision)
    arr = FakeArrService()

    register_extra_tools(
        server,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_svc,
        flow=flow,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    tools = await server.list_tools()
    tool_names = sorted(t.name for t in tools)
    assert len(tool_names) == 9
    assert tool_names == [
        "gladron_ask_brain",
        "gladron_get_rules",
        "gladron_get_task",
        "gladron_map_explain",
        "gladron_map_path",
        "gladron_map_query",
        "gladron_propose_dependency",
        "gladron_report_done",
        "gladron_request_contract_change",
    ]


@pytest.mark.asyncio
async def test_codemap_tools_ok_and_error_handling() -> None:
    """Verify CodeMap tools return text when ok and 'ERROR: text' when failing."""
    rate = RateLimiter(rate_per_s=100.0, burst=100)

    # 1. OK path
    server_ok = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)
    map_ok = FakeCodeMapService(ok=True, text="symbol Foo found at line 12")
    arr = FakeArrService()
    decision = DependencyDecision(
        approved=True,
        needs_human=False,
        name="pkg",
        ecosystem="pypi",
        pinned="1.0",
        verdict=Verdict.APPROVE,
        reasons=(),
        alternatives=(),
        profile_id=None,
        already_locked=False,
    )
    flow = FakeDependencyFlow(decision)

    register_extra_tools(
        server_ok,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_ok,
        flow=flow,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    q_res = await _call_tool(server_ok, "gladron_map_query", {"question": "Where is Foo?"})
    assert q_res == "symbol Foo found at line 12"

    p_res = await _call_tool(server_ok, "gladron_map_path", {"source": "Foo", "target": "Bar"})
    assert p_res == "symbol Foo found at line 12"

    e_res = await _call_tool(server_ok, "gladron_map_explain", {"symbol": "Foo"})
    assert e_res == "symbol Foo found at line 12"

    # 2. Error path
    server_err = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)
    map_err = FakeCodeMapService(ok=False, text="symbol not found in trusted map")
    register_extra_tools(
        server_err,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_err,
        flow=flow,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    err_res = await _call_tool(server_err, "gladron_map_query", {"question": "missing"})
    assert err_res == "ERROR: symbol not found in trusted map"


@pytest.mark.asyncio
async def test_codemap_tools_rate_limiting() -> None:
    """Verify CodeMap tools return 'rate limited' when RateLimiter bucket is exhausted."""
    # Burst 1 with zero refill rate
    rate = RateLimiter(rate_per_s=0.0001, burst=1)
    server = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)
    map_svc = FakeCodeMapService(ok=True, text="ok")
    arr = FakeArrService()
    decision = DependencyDecision(
        approved=True,
        needs_human=False,
        name="pkg",
        ecosystem="pypi",
        pinned="1.0",
        verdict=Verdict.APPROVE,
        reasons=(),
        alternatives=(),
        profile_id=None,
        already_locked=False,
    )
    flow = FakeDependencyFlow(decision)

    register_extra_tools(
        server,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_svc,
        flow=flow,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    res1 = await _call_tool(server, "gladron_map_explain", {"symbol": "Foo"})
    assert res1 == "ok"

    res2 = await _call_tool(server, "gladron_map_explain", {"symbol": "Foo"})
    assert res2 == "rate limited"


@pytest.mark.asyncio
async def test_propose_dependency_decision_text_and_module_allows() -> None:
    """Verify gladron_propose_dependency formats approved, review, and rejected decisions."""
    rate = RateLimiter(rate_per_s=100.0, burst=100)
    map_svc = FakeCodeMapService()
    arr = FakeArrService()

    # 1. Approved decision
    dec_approved = DependencyDecision(
        approved=True,
        needs_human=False,
        name="requests",
        ecosystem="pypi",
        pinned="2.31.0",
        verdict=Verdict.APPROVE,
        reasons=(),
        alternatives=(),
        profile_id="p1",
        already_locked=False,
    )
    flow1 = FakeDependencyFlow(dec_approved)
    server1 = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)
    allowed_modules = ["requests", "urllib3"]
    register_extra_tools(
        server1,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_svc,
        flow=flow1,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: allowed_modules,
    )

    res1 = await _call_tool(
        server1,
        "gladron_propose_dependency",
        {"name": "requests", "ecosystem": "pypi", "purpose": "HTTP requests"},
    )
    assert res1 == "APPROVED requests==2.31.0"
    assert flow1.calls[0]["module_allows"] == allowed_modules

    # 2. Needs human decision
    dec_human = DependencyDecision(
        approved=False,
        needs_human=True,
        name="some-pkg",
        ecosystem="pypi",
        pinned="0.1.0",
        verdict=Verdict.REVIEW,
        reasons=("license AGPL requires human review", "young package"),
        alternatives=(),
        profile_id="p2",
        already_locked=False,
    )
    flow2 = FakeDependencyFlow(dec_human)
    server2 = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)
    register_extra_tools(
        server2,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_svc,
        flow=flow2,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    res2 = await _call_tool(
        server2,
        "gladron_propose_dependency",
        {"name": "some-pkg", "ecosystem": "pypi", "purpose": "Testing"},
    )
    assert res2 == "NEEDS HUMAN: license AGPL requires human review; young package"

    # 3. Rejected decision with alternatives
    dec_rejected = DependencyDecision(
        approved=False,
        needs_human=False,
        name="malicious-pkg",
        ecosystem="pypi",
        pinned="1.0.0",
        verdict=Verdict.REJECT,
        reasons=("critical vulnerability detected",),
        alternatives=(
            Alternative(name="httpx", ecosystem="pypi", reason="safe", verified=True),
            Alternative(name="aiohttp", ecosystem="pypi", reason="unverified", verified=False),
        ),
        profile_id="p3",
        already_locked=False,
    )
    flow3 = FakeDependencyFlow(dec_rejected)
    server3 = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)
    register_extra_tools(
        server3,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_svc,
        flow=flow3,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    res3 = await _call_tool(
        server3,
        "gladron_propose_dependency",
        {"name": "malicious-pkg", "ecosystem": "pypi", "purpose": "Network"},
    )
    expected_rejected = (
        "REJECTED: critical vulnerability detected. "
        "ALTERNATIVES (verified): httpx | (unverified): aiohttp"
    )
    assert res3 == expected_rejected


@pytest.mark.asyncio
async def test_arr_tool_kind_inference_and_response() -> None:
    """Verify gladron_request_contract_change infers kind ('adr' vs 'contract') and returns ID."""
    rate = RateLimiter(rate_per_s=100.0, burst=100)
    map_svc = FakeCodeMapService()
    decision = DependencyDecision(
        approved=True,
        needs_human=False,
        name="pkg",
        ecosystem="pypi",
        pinned="1.0",
        verdict=Verdict.APPROVE,
        reasons=(),
        alternatives=(),
        profile_id=None,
        already_locked=False,
    )
    flow = FakeDependencyFlow(decision)
    arr = FakeArrService(arr_id="arr_abc_999")
    server = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)

    register_extra_tools(
        server,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_svc,
        flow=flow,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    # 1. Contract change (target does not start with ADR-)
    res1 = await _call_tool(
        server,
        "gladron_request_contract_change",
        {
            "target": "docs/INTERFACES.md",
            "title": "Add helper method",
            "justification": "Required for Module 9",
            "proposed_diff": "+ def foo() -> None: ...",
        },
    )
    assert "ARR arr_abc_999 opened; stop work on this point and continue with unrelated parts" in res1
    assert arr.calls[0]["kind"] == "contract"
    assert arr.calls[0]["target"] == "docs/INTERFACES.md"

    # 2. ADR change (target starts with ADR-)
    res2 = await _call_tool(
        server,
        "gladron_request_contract_change",
        {
            "target": "ADR-0042",
            "title": "Revise caching strategy",
            "justification": "Memory reduction",
        },
    )
    assert "ARR arr_abc_999 opened" in res2
    assert arr.calls[1]["kind"] == "adr"
    assert arr.calls[1]["target"] == "ADR-0042"


@pytest.mark.asyncio
async def test_extra_tools_reject_invalid_and_oversized_inputs() -> None:
    """Verify extra tools reject inputs exceeding length limits or invalid parameters."""
    rate = RateLimiter(rate_per_s=100.0, burst=100)
    map_svc = FakeCodeMapService()
    decision = DependencyDecision(
        approved=True,
        needs_human=False,
        name="pkg",
        ecosystem="pypi",
        pinned="1.0",
        verdict=Verdict.APPROVE,
        reasons=(),
        alternatives=(),
        profile_id=None,
        already_locked=False,
    )
    flow = FakeDependencyFlow(decision)
    arr = FakeArrService()
    server = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)

    register_extra_tools(
        server,
        project_id="p1",
        token_check=lambda: None,
        rate=rate,
        map_service=map_svc,
        flow=flow,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    # Question > 500
    res_q = await _call_tool(server, "gladron_map_query", {"question": "x" * 501})
    assert "ERROR: input exceeds 500 characters" in res_q

    # Path source > 500
    res_p = await _call_tool(server, "gladron_map_path", {"source": "s" * 501, "target": "t"})
    assert "ERROR: input exceeds 500 characters" in res_p

    # Explain symbol > 500
    res_e = await _call_tool(server, "gladron_map_explain", {"symbol": "s" * 501})
    assert "ERROR: input exceeds 500 characters" in res_e

    # Dependency purpose > 500
    res_d = await _call_tool(
        server,
        "gladron_propose_dependency",
        {"name": "requests", "ecosystem": "pypi", "purpose": "p" * 501},
    )
    assert "ERROR: input exceeds 500 characters" in res_d

    # ARR justification > 4000
    res_a = await _call_tool(
        server,
        "gladron_request_contract_change",
        {"target": "t", "title": "tit", "justification": "j" * 4001},
    )
    assert "ERROR: justification exceeds 4000 characters" in res_a


@pytest.mark.asyncio
async def test_token_check_failure_blocks_every_tool() -> None:
    """Verify failing token check returns 'unauthorized' across all five extra tools."""
    rate = RateLimiter(rate_per_s=100.0, burst=100)
    map_svc = FakeCodeMapService()
    decision = DependencyDecision(
        approved=True,
        needs_human=False,
        name="pkg",
        ecosystem="pypi",
        pinned="1.0",
        verdict=Verdict.APPROVE,
        reasons=(),
        alternatives=(),
        profile_id=None,
        already_locked=False,
    )
    flow = FakeDependencyFlow(decision)
    arr = FakeArrService()
    server = build_server(state=McpState(), project_id="p1", token="tok", rate=rate)

    def failing_check() -> None:
        raise PermissionError("token invalid")

    register_extra_tools(
        server,
        project_id="p1",
        token_check=failing_check,
        rate=rate,
        map_service=map_svc,
        flow=flow,
        arr=arr,
        run_async=_run_async,
        module_allows=lambda: None,
    )

    for tool_name, args in [
        ("gladron_map_query", {"question": "q"}),
        ("gladron_map_path", {"source": "s", "target": "t"}),
        ("gladron_map_explain", {"symbol": "sym"}),
        ("gladron_propose_dependency", {"name": "p", "ecosystem": "pypi", "purpose": "pur"}),
        ("gladron_request_contract_change", {"target": "t", "title": "ti", "justification": "j"}),
    ]:
        res = await _call_tool(server, tool_name, args)
        assert res == "unauthorized"


# ============================================================================
# Config Writer Tests
# ============================================================================


def test_build_entry_never_reads_vault() -> None:
    """Verify build_entry constructs entry from arguments without reading secret vault."""
    py_path = Path("C:/Python311/python.exe")
    entry = build_entry(
        python=py_path,
        project_id="proj_xyz",
        token="session_tok_777",
        state_file=Path("C:/AppData/Gladron/state.json"),
    )

    assert entry.name == "gladron"
    assert entry.command == str(py_path)
    assert entry.args == ("-m", "app.mcp_server.server")
    assert entry.env["GLADRON_MCP_TOKEN"] == "session_tok_777"
    assert entry.env["GLADRON_PROJECT_ID"] == "proj_xyz"
    assert entry.env["GLADRON_STATE_FILE"] == str(Path("C:/AppData/Gladron/state.json"))


def test_write_entry_new_file(tmp_path: Path) -> None:
    """Verify write_entry creates a new JSON config file when none exists."""
    cfg_path = tmp_path / "mcp_config.json"
    schema = load_mcp_config_schema()

    entry = build_entry(
        python=Path("venv/Scripts/python.exe"),
        project_id="proj_01",
        token="tok_123",
        state_file=tmp_path / "state.json",
    )

    written = write_entry(cfg_path, entry, schema=schema)
    assert written == cfg_path
    assert cfg_path.is_file()

    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert schema.servers_key in data
    assert "gladron" in data[schema.servers_key]
    assert data[schema.servers_key]["gladron"]["command"] == str(Path("venv/Scripts/python.exe"))


def test_write_entry_preserves_existing_servers_and_creates_backup_once(tmp_path: Path) -> None:
    """Verify writing entry preserves existing servers, creates backup once, and updates cleanly."""
    cfg_path = tmp_path / "mcp_config.json"
    schema = McpConfigSchema(
        servers_key="mcpServers",
        entry_shape={"command": "command", "args": "args", "env": "env"},
    )

    initial_content = {
        "mcpServers": {
            "existing_server": {
                "command": "node",
                "args": ["server.js"],
                "env": {"DEBUG": "1"},
            }
        },
        "globalSettings": {"theme": "dark"},
    }
    cfg_path.write_text(json.dumps(initial_content, indent=2) + "\n", encoding="utf-8")

    entry1 = build_entry(
        python=Path("venv/v1/python.exe"),
        project_id="proj_01",
        token="tok_v1",
        state_file=tmp_path / "state.json",
    )

    # 1. First write creates backup
    write_entry(cfg_path, entry1, schema=schema)
    backup_path = Path(f"{cfg_path}.gladron-backup")
    assert backup_path.is_file()
    assert json.loads(backup_path.read_text(encoding="utf-8")) == initial_content

    # 2. Existing server and global settings preserved
    data1 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "existing_server" in data1["mcpServers"]
    assert data1["globalSettings"] == {"theme": "dark"}
    assert data1["mcpServers"]["gladron"]["command"] == str(Path("venv/v1/python.exe"))

    # 3. Second write updates gladron entry, backup is NOT overwritten
    entry2 = build_entry(
        python=Path("venv/v2/python.exe"),
        project_id="proj_01",
        token="tok_v2",
        state_file=tmp_path / "state.json",
    )
    write_entry(cfg_path, entry2, schema=schema)

    # Backup still contains the original pre-install content
    assert json.loads(backup_path.read_text(encoding="utf-8")) == initial_content

    # Updated gladron entry reflects v2
    data2 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data2["mcpServers"]["gladron"]["command"] == str(Path("venv/v2/python.exe"))


def test_remove_entry_restores_semantic_equality(tmp_path: Path) -> None:
    """Verify remove_entry deletes gladron and restores backup when semantic equality holds."""
    cfg_path = tmp_path / "mcp_config.json"
    schema = load_mcp_config_schema()

    initial_content = {
        "mcpServers": {
            "node_worker": {"command": "node", "args": ["main.js"], "env": {}}
        }
    }
    cfg_path.write_text(json.dumps(initial_content, indent=2) + "\n", encoding="utf-8")

    entry = build_entry(
        python=Path("venv/bin/python"),
        project_id="p1",
        token="tok",
        state_file=tmp_path / "s.json",
    )
    write_entry(cfg_path, entry, schema=schema)

    backup_path = Path(f"{cfg_path}.gladron-backup")
    assert backup_path.is_file()

    # Remove entry
    removed = remove_entry(cfg_path, schema=schema)
    assert removed is True

    # Backup restored and deleted
    assert not backup_path.exists()
    current_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert current_data == initial_content


def test_write_and_remove_malformed_json_raises_validation_failure(tmp_path: Path) -> None:
    """Verify malformed JSON raises ValidationFailure and leaves file untouched."""
    cfg_path = tmp_path / "corrupt.json"
    bad_content = "{ this is not valid json : 123"
    cfg_path.write_text(bad_content, encoding="utf-8")

    schema = load_mcp_config_schema()
    entry = build_entry(
        python=Path("python"),
        project_id="p1",
        token="tok",
        state_file=tmp_path / "s.json",
    )

    # 1. write_entry fails
    with pytest.raises(ValidationFailure, match="malformed JSON"):
        write_entry(cfg_path, entry, schema=schema)
    assert cfg_path.read_text(encoding="utf-8") == bad_content

    # 2. remove_entry fails
    with pytest.raises(ValidationFailure, match="malformed JSON"):
        remove_entry(cfg_path, schema=schema)
    assert cfg_path.read_text(encoding="utf-8") == bad_content
