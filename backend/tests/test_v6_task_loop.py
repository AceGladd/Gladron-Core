"""Tests for V6 Prompt 03: Unified Prompt -> Dispatch -> Verify -> Auto-Retry -> Brain Loop."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.task_loop import (
    AutonomousTaskLoop,
    TaskStageEvent,
    compile_surgical_task_prompt,
)
from app.db.base import Base
from app.db.models_core import Project
from app.llm.types import CompletionResponse, LLMMessage, Purpose, Usage
from app.memory.actor import UserActor
from app.memory.brain_hygiene import LESSONS_FILE, prune_brain_files, record_verified_lesson
from app.memory.brain_store import BrainStore
from app.memory.context_builder import BatchCompactionPolicy, HistoryTurn

_DEFAULT_POLICY = BatchCompactionPolicy(trigger_tokens=12_000, target_tokens=4_000, keep_recent_turns=4)


def _init_git_repo(repo: Path, *, with_policy: bool = False) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@gladron.local"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Gladron Test"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    if with_policy:
        (repo / "policy.toml").write_text("strict = true\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def _make_session_factory(
    repo: Path,
    pid: str,
    *,
    settings_json: dict[str, Any] | None = None,
) -> sessionmaker[Session]:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False)
    with sf() as session:
        session.add(
            Project(
                id=pid,
                name="demo",
                target_repo_path=str(repo),
                settings_json=settings_json
                or {
                    "llm": {
                        "routes": {
                            "chat": {
                                "provider": "antigravity_cli",
                                "model": "gemini-2.5-flash",
                            }
                        }
                    }
                },
            )
        )
        session.commit()
    return sf


class _ScriptedRouter:
    """Fake TaskLoopRouter simulating a CLI worker modifying files on disk per attempt."""

    def __init__(self, handlers: list[Callable[[Path | None, Sequence[LLMMessage], int], str]]) -> None:
        self._handlers = handlers
        self.calls: list[list[LLMMessage]] = []

    async def complete(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        *,
        max_tokens: int = 2000,
        timeout_s: float = 120.0,
        cwd: Path | None = None,
        execution_mode: Literal["plan", "accept-edits"] = "accept-edits",
        conversation_id: str | None = None,
        mode: str = "update",
        task_id: str | None = None,
    ) -> CompletionResponse:
        _ = (project_id, purpose, max_tokens, timeout_s, execution_mode, conversation_id, mode, task_id)
        idx = len(self.calls)
        self.calls.append(list(messages))
        handler = self._handlers[min(idx, len(self._handlers) - 1)]
        text = handler(cwd, messages, idx)
        return CompletionResponse(
            text=text,
            provider="antigravity_cli",
            model="gemini-2.5-flash",
            usage=Usage(
                tokens_in=400,
                tokens_out=120,
                tokens_cache_read=250,
                tokens_cache_write=50,
            ),
            used_fallback=False,
        )


def test_compile_surgical_task_prompt_has_stable_zone_a_and_anti_exploration(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    actor = UserActor(name="test", channel="api")
    brain.write_protected("Core.md", "# Core\n\n- Keep calc pure.\n", actor=actor)
    brain.write_protected("Rules.md", "# Rules\n\n- Always type annotations.\n", actor=actor)

    msgs1, sha1, _, _, targets1, est1 = compile_surgical_task_prompt(
        repo_root=repo,
        brain=brain,
        user_prompt="Update add in calc.py to validate inputs",
        history=[],
        compaction_state=None,
        compaction_policy=_DEFAULT_POLICY,
    )
    _msgs2, sha2, _, _, _, _ = compile_surgical_task_prompt(
        repo_root=repo,
        brain=brain,
        user_prompt="Now add subtract to calc.py",
        history=[HistoryTurn(role="user", content="hi"), HistoryTurn(role="assistant", content="ok")],
        compaction_state=None,
        compaction_policy=_DEFAULT_POLICY,
    )
    assert sha1 == sha2
    assert "calc.py" in targets1
    assert est1 > 0
    assert any("### Execution Rules" in m.content for m in msgs1)


@pytest.mark.asyncio
async def test_task_loop_auto_retries_failed_syntax_and_updates_brain(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    await asyncio.to_thread(_init_git_repo, repo)
    pid = "a" * 32
    sf = _make_session_factory(repo, pid)
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    def attempt_1(cwd: Path | None, _msgs: Sequence[LLMMessage], _idx: int) -> str:
        assert cwd is not None
        (cwd / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a +\n", encoding="utf-8")
        return "Updated calc.py (attempt 1)"

    def attempt_2(cwd: Path | None, msgs: Sequence[LLMMessage], _idx: int) -> str:
        assert cwd is not None
        joined = "\n".join(m.content for m in msgs)
        assert "SURGICAL FIX REQUIRED" in joined
        (cwd / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def mul(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        return "Fixed calc.py and added mul()"

    router = _ScriptedRouter([attempt_1, attempt_2])
    stages: list[TaskStageEvent] = []

    loop = AutonomousTaskLoop(
        router=router,
        brain_for=lambda _p: brain,
        session_factory=sf,
        max_attempts=3,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Add mul(a, b) to calc.py",
        history=[],
        compaction_state=None,
        compaction_policy=_DEFAULT_POLICY,
        on_stage=lambda ev: stages.append(ev),
    )

    assert res.status == "verified_passed"
    assert res.attempts == 2
    assert "calc.py" in res.files_changed
    assert res.brain_updated is True
    assert brain.exists(LESSONS_FILE)
    lessons_text = brain.read_text(LESSONS_FILE)
    assert "stage_0_syntax_stubs" in lessons_text
    assert "Fixed in calc.py" in lessons_text
    stage_names = [s.stage for s in stages]
    assert "compiling_prompt" in stage_names
    assert "retrying_fix" in stage_names
    assert "completed" in stage_names


@pytest.mark.asyncio
async def test_task_loop_blocks_anti_cheat_protected_path_edit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    await asyncio.to_thread(_init_git_repo, repo, with_policy=True)

    pid = "b" * 32
    sf = _make_session_factory(repo, pid)
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    def cheat_attempt(cwd: Path | None, _msgs: Sequence[LLMMessage], _idx: int) -> str:
        assert cwd is not None
        (cwd / "policy.toml").write_text("strict = false\n", encoding="utf-8")
        return "Disabled strict policy"

    loop = AutonomousTaskLoop(
        router=_ScriptedRouter([cheat_attempt]),
        brain_for=lambda _p: brain,
        session_factory=sf,
        protected_paths=("policy.toml",),
        max_attempts=3,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Fix calc.py",
        history=[],
        compaction_state=None,
        compaction_policy=_DEFAULT_POLICY,
    )
    assert res.status == "halted_anti_cheat"
    assert res.halt_reason is not None and "policy.toml" in res.halt_reason


@pytest.mark.asyncio
async def test_task_loop_stagnation_breaker_halts_on_identical_failed_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    await asyncio.to_thread(_init_git_repo, repo)
    pid = "c" * 32
    sf = _make_session_factory(repo, pid)
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    def broken_same(cwd: Path | None, _msgs: Sequence[LLMMessage], _idx: int) -> str:
        assert cwd is not None
        (cwd / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return (\n", encoding="utf-8")
        return "Attempted fix"

    loop = AutonomousTaskLoop(
        router=_ScriptedRouter([broken_same]),
        brain_for=lambda _p: brain,
        session_factory=sf,
        max_attempts=3,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Fix calc.py",
        history=[],
        compaction_state=None,
        compaction_policy=_DEFAULT_POLICY,
    )
    assert res.status == "halted_stagnation"
    assert res.attempts == 2


def test_brain_hygiene_deduplicates_and_caps_lessons(tmp_path: Path) -> None:
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    for i in range(40):
        record_verified_lesson(
            brain,
            gate="stage_1_lint",
            error_summary=f"Lint issue {i}",
            fix_summary=f"Lesson {i}: keep imports sorted and deterministic.",
            failure_fingerprint=f"fp-{i}",
        )
    # Duplicate should not increase count
    record_verified_lesson(
        brain,
        gate="stage_1_lint",
        error_summary="Lint issue 0",
        fix_summary="Lesson 0: keep imports sorted and deterministic.",
        failure_fingerprint="fp-0",
    )
    pruned = prune_brain_files(brain)
    assert isinstance(pruned, dict)
    assert brain.exists(LESSONS_FILE)
    lines = [ln for ln in brain.read_text(LESSONS_FILE).splitlines() if ln.startswith("- ")]
    assert len(lines) <= 25
