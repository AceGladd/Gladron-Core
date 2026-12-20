"""Tests for Gladron MCP server tools, state registry, rate limiting, and auth."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from mcp.types import CallToolResult

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer as FastMCP
else:
    try:
        from mcp.server.fastmcp import FastMCP
    except (ImportError, ModuleNotFoundError):
        from mcp.server.mcpserver import MCPServer as FastMCP

from app.core.auth import RateLimiter
from app.core.errors import NotFoundError, ValidationFailure
from app.core.redactor import get_redactor

# Handoff JSON parsed directly in standalone test.
from app.mcp_server.server import build_server
from app.mcp_server.state import ActiveTask, McpState
from app.memory.actor import UserActor


# We invoke the registered tool handlers via the SDK's in-process call_tool utility
# on the FastMCP instance, verifying registration, schema validation, and dispatch.
async def _call_tool(
    server: FastMCP,
    name: str,
    args: dict[str, object] | None = None,
) -> str:
    """Invoke tool through FastMCP in-process runner and extract text result."""
    res = await server.call_tool(name, args or {})
    assert isinstance(res, CallToolResult)
    assert len(res.content) > 0
    item = res.content[0]
    assert hasattr(item, "text")
    return str(item.text)


def _create_task(
    worktree: Path,
    *,
    project_id: str = "proj_test_01",
    module_order: int = 1,
    attempt: int = 1,
    canceled: bool = False,
    prompt_content: str = "# Task: Implement M1\nWrite code.",
    token_sha256: str | None = None,
) -> ActiveTask:
    """Create task directories, files, and ActiveTask model for testing."""
    task_dir = worktree / ".gladron" / "tasks"
    task_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = task_dir / f"task_{module_order}.md"
    prompt_path.write_text(prompt_content, encoding="utf-8")

    handoff_dir = worktree / ".gladron" / "handoff"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = handoff_dir / f"mod-{module_order}.json"

    return ActiveTask(
        project_id=project_id,
        module_order=module_order,
        attempt=attempt,
        worktree=worktree,
        prompt_path=prompt_path,
        handoff_path=handoff_path,
        rules_text="Rule 1: Always write tests.\nRule 2: No stubs.",
        created_at=datetime.now(UTC),
        canceled=canceled,
        token_sha256=token_sha256,
    )


@pytest.mark.asyncio
async def test_tool_list_equals_exactly_the_four_names() -> None:
    """Verify server registers exactly the four specified tool names and no others."""
    state = McpState()
    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(state=state, project_id="proj_01", token="token123", rate=rate)

    tools = await server.list_tools()
    tool_names = sorted(t.name for t in tools)
    assert tool_names == [
        "gladron_ask_brain",
        "gladron_get_rules",
        "gladron_get_task",
        "gladron_report_done",
    ]


@pytest.mark.asyncio
async def test_mcp_tools_happy_path(tmp_path: Path) -> None:
    """Verify happy path execution for get_task, get_rules, report_done, and ask_brain."""
    state = McpState()
    task = _create_task(tmp_path, prompt_content="Detailed instructions for Module 1.")
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    token = "auth_token_xyz"

    async def fake_brain(pid: str, question: str) -> str | None:
        return f"Brain Answer: 42 for {question}"

    server = build_server(
        state=state,
        project_id=task.project_id,
        token=token,
        rate=rate,
        brain_answer=fake_brain,
        token_supplier=lambda: token,
    )

    # 1. gladron_get_task
    task_res = await _call_tool(server, "gladron_get_task")
    assert task_res == "Detailed instructions for Module 1."

    # 2. gladron_get_rules
    rules_res = await _call_tool(server, "gladron_get_rules")
    assert rules_res == task.rules_text

    # 3. gladron_report_done
    report_res = await _call_tool(
        server,
        "gladron_report_done",
        {
            "summary": "Completed module 1 implementation",
            "files_changed": ["src/mod1.py", "tests/test_mod1.py"],
            "commands_run": ["pytest tests/test_mod1.py"],
            "open_questions": [],
            "dependencies_added": [],
            "status": "done",
        },
    )
    assert report_res == "handoff recorded"

    # Verify handoff file was written atomically and parses cleanly
    assert task.handoff_path.is_file()
    handoff = json.loads(task.handoff_path.read_text(encoding="utf-8"))
    assert handoff["module"] == 1
    assert handoff["attempt"] == 1
    assert handoff["status"] == "done"
    assert handoff["summary"] == "Completed module 1 implementation"
    assert handoff["files_changed"] == ["src/mod1.py", "tests/test_mod1.py"]

    # 4. gladron_ask_brain
    brain_res = await _call_tool(server, "gladron_ask_brain", {"question": "What is the timeout?"})
    assert brain_res == "Brain Answer: 42 for What is the timeout?"


@pytest.mark.asyncio
async def test_wrong_token_rejected_on_every_tool_without_leaks(tmp_path: Path) -> None:
    """Verify wrong token returns 'unauthorized' on every tool without information leaks."""
    state = McpState()
    task = _create_task(tmp_path)
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="correct_token_123",
        rate=rate,
        token_supplier=lambda: "wrong_token_999",
    )

    tools_to_test: list[tuple[str, dict[str, object]]] = [
        ("gladron_get_task", {}),
        ("gladron_get_rules", {}),
        (
            "gladron_report_done",
            {
                "summary": "done",
                "files_changed": ["a.py"],
                "commands_run": ["cmd"],
            },
        ),
        ("gladron_ask_brain", {"question": "help"}),
    ]

    for tool_name, args in tools_to_test:
        res = await _call_tool(server, tool_name, args)
        assert res == "unauthorized"
        assert "correct_token_123" not in res
        assert "wrong_token_999" not in res


@pytest.mark.asyncio
async def test_token_sha256_verification(tmp_path: Path) -> None:
    """Verify SHA-256 token matching when ActiveTask specifies token_sha256."""
    token = "secret_session_token"
    token_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()

    state = McpState()
    task = _create_task(tmp_path, token_sha256=token_sha)
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)

    # Valid token matching SHA-256
    server_ok = build_server(
        state=state,
        project_id=task.project_id,
        token=token,
        rate=rate,
        token_supplier=lambda: token,
    )
    res_ok = await _call_tool(server_ok, "gladron_get_rules")
    assert res_ok == task.rules_text

    # Incorrect token
    server_bad = build_server(
        state=state,
        project_id=task.project_id,
        token="different_token",
        rate=rate,
        token_supplier=lambda: "different_token",
    )
    res_bad = await _call_tool(server_bad, "gladron_get_rules")
    assert res_bad == "unauthorized"


@pytest.mark.asyncio
async def test_canceled_task_message(tmp_path: Path) -> None:
    """Verify canceled tasks report cancellation immediately."""
    state = McpState()
    task = _create_task(tmp_path, canceled=True)
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=rate,
        token_supplier=lambda: "tok",
    )

    res = await _call_tool(server, "gladron_get_task")
    assert res == "CANCELED: stop immediately"

    # Also verify cancellation via .gladron/CANCEL marker file
    task_uncanceled = _create_task(tmp_path, canceled=False)
    state.set_active(task_uncanceled)
    cancel_marker = tmp_path / ".gladron" / "CANCEL"
    cancel_marker.write_text("CANCELLED\n", encoding="utf-8")

    res2 = await _call_tool(server, "gladron_get_task")
    assert res2 == "CANCELED: stop immediately"


@pytest.mark.asyncio
async def test_no_active_task(tmp_path: Path) -> None:
    """Verify handling when no active task is registered in state."""
    state = McpState()
    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id="empty_proj",
        token="tok",
        rate=rate,
        token_supplier=lambda: "tok",
    )

    assert await _call_tool(server, "gladron_get_task") == "NO ACTIVE TASK"
    assert await _call_tool(server, "gladron_get_rules") == "NO ACTIVE TASK"
    assert (
        await _call_tool(
            server,
            "gladron_report_done",
            {"summary": "s", "files_changed": [], "commands_run": []},
        )
        == "NO ACTIVE TASK"
    )


@pytest.mark.asyncio
async def test_report_done_path_traversal_rejected(tmp_path: Path) -> None:
    """Verify relative paths with '..' or absolute paths in files_changed are rejected."""
    state = McpState()
    task = _create_task(tmp_path)
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=rate,
        token_supplier=lambda: "tok",
    )

    for bad_path in ["../outside.py", "/etc/passwd", r"C:\escaped.py", "dir/../../escape.py"]:
        res = await _call_tool(
            server,
            "gladron_report_done",
            {
                "summary": "s",
                "files_changed": [bad_path],
                "commands_run": ["cmd"],
            },
        )
        assert "path traversal in files_changed rejected" in res


@pytest.mark.asyncio
async def test_report_done_oversized_fields_rejected(tmp_path: Path) -> None:
    """Verify summary over 4000 chars and lists with >100 items or >300 char items fail."""
    state = McpState()
    task = _create_task(tmp_path)
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=rate,
        token_supplier=lambda: "tok",
    )

    # 1. Summary exceeds 4000
    res1 = await _call_tool(
        server,
        "gladron_report_done",
        {
            "summary": "a" * 4001,
            "files_changed": ["f.py"],
            "commands_run": ["c"],
        },
    )
    assert "summary exceeds 4000 characters" in res1

    # 2. Files list exceeds 100 items
    res2 = await _call_tool(
        server,
        "gladron_report_done",
        {
            "summary": "ok",
            "files_changed": [f"file_{i}.py" for i in range(101)],
            "commands_run": ["c"],
        },
    )
    assert "files_changed exceeds 100 items" in res2

    # 3. Item exceeds 300 characters
    res3 = await _call_tool(
        server,
        "gladron_report_done",
        {
            "summary": "ok",
            "files_changed": ["x" * 301],
            "commands_run": ["c"],
        },
    )
    assert "exceeds 300 characters" in res3


@pytest.mark.asyncio
async def test_report_done_cannot_write_outside_worktree(tmp_path: Path) -> None:
    """Verify report_done cannot write handoff file outside the active task worktree."""
    worktree = tmp_path / "repo"
    worktree.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside_escape"
    outside.mkdir(parents=True, exist_ok=True)

    task = _create_task(worktree)
    # Target handoff path deliberately outside worktree
    escaped_task = ActiveTask(
        project_id=task.project_id,
        module_order=task.module_order,
        attempt=task.attempt,
        worktree=worktree,
        prompt_path=task.prompt_path,
        handoff_path=outside / "escaped_handoff.json",
        rules_text=task.rules_text,
        created_at=task.created_at,
    )

    state = McpState()
    state.set_active(escaped_task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=rate,
        token_supplier=lambda: "tok",
    )

    res = await _call_tool(
        server,
        "gladron_report_done",
        {
            "summary": "attempting escape",
            "files_changed": ["a.py"],
            "commands_run": ["c"],
        },
    )
    assert "report_done cannot write outside the worktree" in res
    assert not (outside / "escaped_handoff.json").exists()


@pytest.mark.asyncio
async def test_question_rate_limit_and_queuing(tmp_path: Path) -> None:
    """Verify max 10 questions per task constraint and queued human answering."""
    state = McpState()
    task = _create_task(tmp_path)
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=rate,
        brain_answer=None,  # Human answer mode
        token_supplier=lambda: "tok",
    )

    # Ask 10 questions - all should be queued
    for i in range(10):
        res = await _call_tool(server, "gladron_ask_brain", {"question": f"Question {i+1}"})
        assert "QUEUED: a human will answer" in res

    # 11th question must be rejected by rate limit
    res11 = await _call_tool(server, "gladron_ask_brain", {"question": "Question 11"})
    assert "rate limit exceeded" in res11

    # Also verify direct call on state.ask raises ValidationFailure on 11th
    with pytest.raises(ValidationFailure, match="rate limit exceeded"):
        state.ask(task.project_id, "Question 11 direct")

    # Verify pending questions count
    pending = state.pending_questions(task.project_id)
    assert len(pending) == 10

    # Answer a question with UserActor
    first_q = pending[0]
    actor = UserActor(name="Alice", channel="cli")
    state.answer(first_q.id, "Here is the answer", actor=actor)

    # First question is no longer pending
    new_pending = state.pending_questions(task.project_id)
    assert len(new_pending) == 9

    # Answering unknown question raises NotFoundError
    with pytest.raises(NotFoundError):
        state.answer("non_existent_qid", "answer", actor=actor)


@pytest.mark.asyncio
async def test_secrets_in_questions_are_redacted(tmp_path: Path) -> None:
    """Verify secrets registered in Redactor are scrubbed before storing questions."""
    secret_token = "TOP_SECRET_API_TOKEN_ABC123"
    get_redactor().register(secret_token)

    state = McpState()
    task = _create_task(tmp_path)
    state.set_active(task)

    rate = RateLimiter(rate_per_s=100.0, burst=100)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=rate,
        token_supplier=lambda: "tok",
    )

    await _call_tool(
        server,
        "gladron_ask_brain",
        {"question": f"How do I use {secret_token} securely?"},
    )

    questions = state.questions
    assert len(questions) == 1
    assert secret_token not in questions[0].text
    assert "[REDACTED" in questions[0].text


@pytest.mark.asyncio
async def test_state_file_reload_picks_up_changed_task(tmp_path: Path) -> None:
    """Verify GLADRON_STATE_FILE reloads ActiveTask on every tool call."""
    state_file = tmp_path / "active_task.json"
    os.environ["GLADRON_STATE_FILE"] = str(state_file)

    try:
        task1 = _create_task(tmp_path, module_order=1, prompt_content="Content for Mod 1")
        state_file.write_text(task1.to_json(), encoding="utf-8")

        state = McpState()
        rate = RateLimiter(rate_per_s=100.0, burst=100)
        server = build_server(
            state=state,
            project_id=task1.project_id,
            token="tok",
            rate=rate,
            token_supplier=lambda: "tok",
        )

        res1 = await _call_tool(server, "gladron_get_task")
        assert res1 == "Content for Mod 1"
        assert state.get(task1.project_id) is not None
        assert state.get(task1.project_id).module_order == 1  # type: ignore[union-attr]  # type check workaround

        # Change task in state file
        task2 = _create_task(tmp_path, module_order=2, prompt_content="Content for Mod 2")
        state_file.write_text(task2.to_json(), encoding="utf-8")

        res2 = await _call_tool(server, "gladron_get_task")
        assert res2 == "Content for Mod 2"
        assert state.get(task1.project_id).module_order == 2  # type: ignore[union-attr]  # type check workaround
    finally:
        os.environ.pop("GLADRON_STATE_FILE", None)


@pytest.mark.asyncio
async def test_rate_limiter_denies_excess_calls(tmp_path: Path) -> None:
    """Verify RateLimiter denies tool calls once burst tokens are exhausted."""
    state = McpState()
    task = _create_task(tmp_path)
    state.set_active(task)

    # Burst of 1 token with zero refill rate
    rate = RateLimiter(rate_per_s=0.0001, burst=1)
    server = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=rate,
        token_supplier=lambda: "tok",
    )

    # First call consumes burst token
    res1 = await _call_tool(server, "gladron_get_rules")
    assert res1 == task.rules_text

    # Second call is rate-limited
    res2 = await _call_tool(server, "gladron_get_rules")
    assert res2 == "rate limited"


@pytest.mark.asyncio
async def test_mcp_2_3_server_and_tool_annotations(tmp_path: Path) -> None:
    """build_server and build_v8_core_server return MCPServer with explicit ToolAnnotations."""
    from mcp.server.mcpserver import MCPServer

    from app.mcp_server.server import build_v8_core_server

    state = McpState()
    task = _create_task(tmp_path)
    state.set_active(task)
    core_srv = build_server(
        state=state,
        project_id=task.project_id,
        token="tok",
        rate=RateLimiter(rate_per_s=100.0, burst=100),
        token_supplier=lambda: "tok",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    v8_srv, _ = build_v8_core_server(repo_root=repo, brain_root=tmp_path / "brain")

    for srv in (core_srv, v8_srv):
        assert isinstance(srv, MCPServer)
        tools = await srv.list_tools()
        assert len(tools) >= 4
        for tool in tools:
            ann = tool.annotations
            assert ann is not None, f"Missing ToolAnnotations on {tool.name}"
            assert isinstance(ann.read_only_hint, bool)
            assert isinstance(ann.destructive_hint, bool)
            assert isinstance(ann.idempotent_hint, bool)
            assert isinstance(ann.open_world_hint, bool)
            dumped = ann.model_dump(by_alias=True)
            assert isinstance(dumped["readOnlyHint"], bool)
            assert isinstance(dumped["destructiveHint"], bool)
            assert isinstance(dumped["idempotentHint"], bool)
            assert isinstance(dumped["openWorldHint"], bool)
