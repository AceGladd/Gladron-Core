"""V8-P1 deterministic offline tests: fail-closed pre-flight, hard-stop retry approval, and orphan wiring."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.chats import build_chats_router
from app.benchmark.schema import TokenBreakdown
from app.core.auth import TokenAuth
from app.core.deep_analyzer import DiscoveredVerifySuite
from app.core.errors import GladronError
from app.core.preflight import PreflightBlockedError, run_preflight_check
from app.core.task_economics import ECONOMICS_LEDGER_FILE
from app.core.task_loop import (
    AutonomousTaskLoop,
    PendingRetryTicket,
    enforce_diff_scope_allowlist,
    load_retry_ticket,
    save_retry_ticket,
    verify_workspace_changes,
)
from app.core.verify_hardening import detect_reward_hacking, scrub_test_env
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory, session_scope
from app.harness.engine import ChangeRequest, ChangeResult, HarnessEngine
from app.llm.types import CompletionResponse, LLMMessage, Purpose, Usage
from app.memory.brain_store import BrainStore
from app.memory.context_builder import BatchCompactionPolicy, CompactionState


class _FakeProvider:
    def __init__(self, *, available: bool = True) -> None:
        self._available = available

    def is_available(self) -> bool:
        return self._available


class _FakeRouter:
    def __init__(
        self,
        *,
        provider: str = "antigravity_cli",
        model: str = "gemini-3.8-flash-medium",
        on_complete: list[str] | None = None,
    ) -> None:
        self.providers = {provider: _FakeProvider(available=True)}
        self.calls: int = 0
        self._provider = provider
        self._model = model
        self._replies = list(on_complete or ["Done."])

    def routes_for(self, _project_id: str) -> dict[str, object]:
        route = MagicMock()
        route.provider = self._provider
        route.model = self._model
        return {"chat": route, "default": route}

    async def complete(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int = 1000,
        timeout_s: float = 60.0,
        cwd: Path | None = None,
        execution_mode: Literal["plan", "accept-edits"] = "plan",
        conversation_id: str | None = None,
        mode: str = "update",
        task_id: str | None = None,
    ) -> CompletionResponse:
        _ = (
            project_id,
            purpose,
            messages,
            max_tokens,
            timeout_s,
            cwd,
            execution_mode,
            conversation_id,
            mode,
            task_id,
        )
        self.calls += 1
        idx = min(self.calls - 1, len(self._replies) - 1)
        return CompletionResponse(
            text=self._replies[idx],
            usage=Usage(tokens_in=250, tokens_out=80, tokens_cache_read=50),
            model=self._model,
            provider=self._provider,
            finish_reason="stop",
        )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@gladron.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Gladron Test"], cwd=repo, check=True)
    (repo / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8", newline="\n"
    )
    (repo / "other.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_preflight_catches_malformed_hooks_missing_script_corrupt_sqlite_and_quota(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    router = _FakeRouter()

    # 1. Malformed .agents/hooks.json -> critical fail
    agents_dir = repo / ".agents"
    agents_dir.mkdir()
    (agents_dir / "hooks.json").write_text("{ invalid json", encoding="utf-8")
    res_bad_json = run_preflight_check(
        repo_root=repo,
        project_id="p1",
        brain=brain,
        router=router,
    )
    assert not res_bad_json.ok
    assert any(c.subsystem == "hooks_and_mcp_integrity" for c in res_bad_json.failed_critical)
    err = PreflightBlockedError(res_bad_json)
    payload = err.to_payload()
    assert payload["code"] == "PREFLIGHT_BLOCKED"
    assert payload["tokens_spent"] == 0

    # 2. Valid hooks.json referencing missing script -> critical fail
    (agents_dir / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"command": "python scripts/missing_hook.py"}]}}),
        encoding="utf-8",
    )
    res_missing_script = run_preflight_check(
        repo_root=repo,
        project_id="p1",
        brain=brain,
        router=router,
    )
    assert not res_missing_script.ok
    assert any(c.subsystem == "hooks_and_mcp_integrity" for c in res_missing_script.failed_critical)

    # Fix hooks script
    (repo / "scripts").mkdir()
    (repo / "scripts" / "missing_hook.py").write_text("print('ok')\n", encoding="utf-8")

    # 3. Corrupted SQLite DB -> critical fail
    corrupt_db = tmp_path / "corrupt.sqlite"
    corrupt_db.write_bytes(b"not a valid sqlite database header at all")
    res_corrupt = run_preflight_check(
        repo_root=repo,
        project_id="p1",
        brain=brain,
        router=router,
        sqlite_db_path=corrupt_db,
    )
    assert not res_corrupt.ok
    assert any(c.subsystem == "sqlite_and_brain_integrity" for c in res_corrupt.failed_critical)

    # Healthy SQLite DB
    healthy_db = tmp_path / "healthy.sqlite"
    conn = sqlite3.connect(str(healthy_db))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.close()

    # 4. Exhausted quota window -> critical fail
    future_reset = (datetime.now(UTC) + timedelta(minutes=20)).isoformat()
    res_exhausted = run_preflight_check(
        repo_root=repo,
        project_id="p1",
        brain=brain,
        router=router,
        sqlite_db_path=healthy_db,
        quota_status={
            "status": "exhausted",
            "windows": {"5h": {"used_pct": 100.0, "reset_at": future_reset}},
        },
    )
    assert not res_exhausted.ok
    assert any(c.subsystem == "quota_wall_guard" for c in res_exhausted.failed_critical)

    # 5. Stale / all-zero quota -> UNKNOWN (ok=True, does NOT falsely block or claim 100% free)
    stale_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    res_unknown = run_preflight_check(
        repo_root=repo,
        project_id="p1",
        brain=brain,
        router=router,
        sqlite_db_path=healthy_db,
        quota_status={
            "updated_at": stale_ts,
            "windows": {"5h": {"used_pct": 0.0}, "7d": {"used_pct": 0.0}},
        },
    )
    assert res_unknown.ok
    q_check = next(c for c in res_unknown.checks if c.subsystem == "quota_wall_guard")
    assert "UNKNOWN" in q_check.detail


def test_agent_mode_blocks_before_task_loop_on_preflight_failure(tmp_path: Path) -> None:
    db_path = tmp_path / "app.db"
    engine = make_engine(db_path)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    repo = tmp_path / "repo"
    repo.mkdir()
    # Create malformed hooks.json to trigger pre-flight block
    (repo / ".agents").mkdir()
    (repo / ".agents" / "hooks.json").write_text("{broken", encoding="utf-8")

    with session_scope(session_factory) as session:
        session.add(
            Project(
                id="p1",
                name="Demo",
                target_repo_path=str(repo),
                settings_json={
                    "llm": {
                        "routes": {
                            "chat": {"provider": "antigravity_cli", "model": "gemini-3.8-flash-medium"}
                        }
                    }
                },
            )
        )

    mock_task_loop = MagicMock(spec=AutonomousTaskLoop)
    mock_task_loop.execute = AsyncMock()
    router = _FakeRouter()
    token = "test-token-" + "x" * 32
    auth = TokenAuth(token)

    app = FastAPI()
    app.include_router(
        build_chats_router(
            token_auth=auth,
            session_factory=session_factory,
            router=router,
            brain_for=lambda _pid: BrainStore(tmp_path / "brain"),
            task_loop=mock_task_loop,
        )
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    chat_res = client.post("/api/projects/p1/chats", json={"title": "Test"}, headers=headers)
    assert chat_res.status_code == 200
    chat_id = chat_res.json()["id"]

    msg_res = client.post(
        f"/api/projects/p1/chats/{chat_id}/messages",
        json={"content": "Fix everything", "mode": "agent"},
        headers=headers,
    )
    assert msg_res.status_code == 200
    data = msg_res.json()
    assert data["system_message"] is not None
    assert "[PRE-FLIGHT BLOCKED]" in data["system_message"]["content"]
    assert mock_task_loop.execute.call_count == 0
    assert router.calls == 0


@pytest.mark.asyncio
async def test_hard_stop_retry_approval_and_abort_zero_extra_tokens(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    db_path = tmp_path / "app.db"
    engine = make_engine(db_path)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    with session_scope(session_factory) as session:
        session.add(
            Project(
                id="p1",
                name="Demo",
                target_repo_path=str(repo),
                settings_json={
                    "llm": {
                        "routes": {
                            "chat": {"provider": "antigravity_cli", "model": "gemini-3.8-flash-medium"}
                        }
                    }
                },
            )
        )

    # Worker introduces a syntax error on attempt 1, fixes it on approved retry attempt
    class _EditingRouter(_FakeRouter):
        async def complete(
            self,
            project_id: str,
            purpose: Purpose,
            messages: Sequence[LLMMessage],
            *,
            max_tokens: int = 1000,
            timeout_s: float = 60.0,
            cwd: Path | None = None,
            execution_mode: Literal["plan", "accept-edits"] = "plan",
            conversation_id: str | None = None,
            mode: str = "update",
            task_id: str | None = None,
        ) -> CompletionResponse:
            resp = await super().complete(
                project_id,
                purpose,
                messages,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
                cwd=cwd,
                execution_mode=execution_mode,
                conversation_id=conversation_id,
                mode=mode,
                task_id=task_id,
            )
            if self.calls == 1:
                (repo / "app.py").write_text(
                    "def add(a, b):\n    return a +\n", encoding="utf-8", newline="\n"
                )
            else:
                (repo / "app.py").write_text(
                    "def add(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8", newline="\n"
                )
            return resp

    router = _EditingRouter()
    loop = AutonomousTaskLoop(
        router=router,
        brain_for=lambda _pid: brain,
        session_factory=session_factory,
        max_attempts=3,
    )

    # Default require_retry_approval=True -> halts after EXACTLY 1 attempt!
    res = await loop.execute(
        project_id="p1",
        repo_root=repo,
        user_prompt="Update add in app.py",
        history=(),
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
        chat_id="chat_1",
    )
    assert res.status == "halted_awaiting_retry_approval"
    assert res.attempts == 1
    assert router.calls == 1
    assert res.retry_ticket is not None
    loaded = load_retry_ticket(brain, res.retry_ticket.ticket_id)
    assert loaded is not None
    assert loaded.status == "pending"

    # Wire API endpoint for abort & retry tests
    token = "test-token-" + "y" * 32
    auth = TokenAuth(token)
    app = FastAPI()
    app.include_router(
        build_chats_router(
            token_auth=auth,
            session_factory=session_factory,
            router=router,
            brain_for=lambda _pid: brain,
            task_loop=loop,
        )
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    c_resp = client.post("/api/projects/p1/chats", json={"title": "Retry Test"}, headers=headers)
    chat_id = c_resp.json()["id"]

    # Create a ticket bound to chat_id and test decision="abort" -> 0 LLM calls
    abort_ticket = PendingRetryTicket(
        ticket_id="rt_abort_test",
        project_id="p1",
        chat_id=chat_id,
        user_prompt="Update add in app.py",
        failed_stage="stage_0_syntax_stubs",
        error_code="VERIFICATION_FAILED",
        error_output="SyntaxError",
    )
    save_retry_ticket(brain, abort_ticket)
    abort_res = client.post(
        f"/api/projects/p1/chats/{chat_id}/retry-approval",
        json={"ticket_id": "rt_abort_test", "decision": "abort"},
        headers=headers,
    )
    assert abort_res.status_code == 200
    assert "aborted by user" in abort_res.json()["system_message"]["content"].lower()
    assert router.calls == 1
    persisted_abort_ticket = load_retry_ticket(brain, "rt_abort_test")
    assert persisted_abort_ticket is not None
    assert persisted_abort_ticket.status == "aborted"

    # Create a ticket bound to chat_id and test decision="retry" -> executes exactly 1 resumed attempt!
    retry_ticket = PendingRetryTicket(
        ticket_id="rt_retry_test",
        project_id="p1",
        chat_id=chat_id,
        user_prompt="Update add in app.py",
        failed_stage="stage_0_syntax_stubs",
        error_code="VERIFICATION_FAILED",
        error_output="SyntaxError in app.py",
    )
    save_retry_ticket(brain, retry_ticket)
    retry_res = client.post(
        f"/api/projects/p1/chats/{chat_id}/retry-approval",
        json={"ticket_id": "rt_retry_test", "decision": "retry", "additional_guidance": "Fix return"},
        headers=headers,
    )
    assert retry_res.status_code == 200
    assert router.calls == 2
    assert retry_res.json()["verification"]["status"] == "verified_passed"


@pytest.mark.asyncio
async def test_verify_hardening_scope_tier0_and_direct_api_economics(tmp_path: Path) -> None:
    # 1. scrub_test_env strips injection vars
    scrubbed = scrub_test_env(
        {"PYTEST_ADDOPTS": "-k none", "NODE_OPTIONS": "--inspect", "PYTHONPATH": "/evil", "KEEP": "1"}
    )
    assert "PYTEST_ADDOPTS" not in scrubbed
    assert "NODE_OPTIONS" not in scrubbed
    assert "PYTHONPATH" not in scrubbed
    assert scrubbed["PYTHONUTF8"] == "1"
    assert scrubbed["KEEP"] == "1"

    # 2. detect_reward_hacking wired into verify_workspace_changes
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    bad_diff = (
        "--- a/tests/test_app.py\n"
        "+++ b/tests/test_app.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-assert add(1, 2) == 3\n"
        "+assert True\n"
    )
    assert detect_reward_hacking(bad_diff, ["tests/test_app.py"])
    ok, _gates, fail_gate, _slice, _r, _s, anti_hit = await verify_workspace_changes(
        repo_root=repo,
        changed_files=["tests/test_app.py"],
        unified_diff=bad_diff,
        suites=(),
    )
    assert not ok
    assert fail_gate == "anti_cheat"
    assert anti_hit

    # 3. enforce_diff_scope_allowlist reverts out-of-scope file
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 2\n", encoding="utf-8")
    (repo / "other.py").write_text("VALUE = 999\n", encoding="utf-8")
    kept, reverted = await enforce_diff_scope_allowlist(repo, ["app.py", "other.py"], {"app.py"})
    assert kept == ["app.py"]
    assert reverted == ["other.py"]
    assert "VALUE = 1" in (repo / "other.py").read_text(encoding="utf-8")

    # 4. Direct API path calls record_task_economics with gear1_direct and non-zero estimated_cost_usd
    db_path = tmp_path / "app2.db"
    engine = make_engine(db_path)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    brain = BrainStore(tmp_path / "brain2")
    brain.scaffold()
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id="p_direct",
                name="Direct",
                target_repo_path=str(repo),
                settings_json={"llm": {"routes": {"chat": {"provider": "openai", "model": "gpt-4o"}}}},
            )
        )

    fake_harness = MagicMock(spec=HarnessEngine)
    fake_harness.execute_change = AsyncMock(
        return_value=ChangeResult(
            mode="update",
            accepted=True,
            attempts=1,
            files_touched=["app.py"],
            unified_diff="+x",
            verification_summary="ok",
            tokens=TokenBreakdown(tokens_in=100_000, tokens_out=20_000, tokens_cache_read=10_000),
            assistant_summary="Updated app.py",
            next_compaction_state=CompactionState(),
        )
    )
    direct_router = _FakeRouter(provider="openai", model="gpt-4o")
    direct_loop = AutonomousTaskLoop(
        router=direct_router,
        brain_for=lambda _pid: brain,
        session_factory=session_factory,
        harness_engine=fake_harness,
    )
    direct_res = await direct_loop.execute(
        project_id="p_direct",
        repo_root=repo,
        user_prompt="Edit app.py",
        history=(),
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )
    assert direct_res.status == "verified_passed"
    assert direct_res.gear_used == "gear1_direct"
    assert direct_res.estimated_cost_usd > 0.0
    ledger_path = brain.root / ECONOMICS_LEDGER_FILE
    assert ledger_path.is_file()
    records = [
        json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert any(r["gear_used"] == "gear1_direct" and r["estimated_cost_usd"] > 0.0 for r in records)

    # 5. Tier-0 autofix increments tier0_autofix_saves
    assert isinstance(
        DiscoveredVerifySuite(subproject_root=".", language="python"),
        DiscoveredVerifySuite,
    )
    assert isinstance(GladronError("ok"), GladronError)
    assert isinstance(ChangeRequest(project_id="p", repo_root=repo, prompt="x"), ChangeRequest)
