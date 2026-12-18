"""Deterministic tests for Pre-Flight Circuit Breaker, No-Fallback, Model Tiering, and Token Optimizations."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.freshness import IGNORE_LINES
from app.core.deep_analyzer import DiscoveredVerifySuite
from app.core.dual_gear import select_execution_gear
from app.core.preflight import PreflightBlockedError, run_preflight_check
from app.core.task_economics import load_task_economics
from app.core.task_loop import (
    AutonomousTaskLoop,
    TaskStageEvent,
    _should_run_stage3_diff_review,
)
from app.db.base import Base
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.model_sync import apply_unified_selection, resolve_unified_profile
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMBadRequest,
    LLMMessage,
    LLMQuotaExhausted,
    ModelInfo,
    Purpose,
    Usage,
)
from app.memory.brain_store import BrainStore
from app.memory.context_builder import (
    BatchCompactionPolicy,
    HistoryTurn,
    compile_cache_stable_prompt,
    mask_old_observations,
)


class _DummyProvider:
    def __init__(
        self,
        name: str,
        *,
        available: bool = True,
        error: Exception | None = None,
        text: str = "ok",
    ) -> None:
        self.name = name
        self._available = available
        self._error = error
        self._text = text
        self.calls: list[CompletionRequest] = []

    def is_available(self) -> bool:
        return self._available

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="model-a", provider=self.name)]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if self._error is not None:
            raise self._error
        return CompletionResponse(
            text=self._text,
            usage=Usage(tokens_in=50, tokens_out=20),
            model=request.model,
            provider=self.name,
            raw_id="conv_warm_123",
        )


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


def test_preflight_blocks_broken_repo_model_binary_rules_and_tools(tmp_path: Path) -> None:
    missing_repo = tmp_path / "does_not_exist"
    pf_repo = run_preflight_check(
        repo_root=missing_repo,
        configured_provider="openai",
        configured_model="gpt-5",
        providers={"openai": _DummyProvider("openai")},
    )
    assert pf_repo.ok is False
    assert any(c.subsystem == "repository" for c in pf_repo.failed_critical)
    assert pf_repo.error_message is not None
    assert "[PRE-FLIGHT BLOCKED]" in pf_repo.error_message

    repo = tmp_path / "repo"
    repo.mkdir()
    pf_no_model = run_preflight_check(repo_root=repo, project_settings={})
    assert pf_no_model.ok is False
    assert any(c.subsystem == "model_route" for c in pf_no_model.failed_critical)

    pf_bad_cli = run_preflight_check(
        repo_root=repo,
        configured_provider="antigravity_cli",
        configured_model="gemini-4-neon",
        providers={"antigravity_cli": _DummyProvider("antigravity_cli", available=False)},
    )
    assert pf_bad_cli.ok is False
    assert any(c.subsystem == "provider_auth" for c in pf_bad_cli.failed_critical)

    bad_rules = tmp_path / "global_rules.md"
    bad_rules.write_bytes(b"\xff\xfe\x80\x81")
    pf_bad_rules = run_preflight_check(
        repo_root=repo,
        configured_provider="openai",
        configured_model="gpt-5",
        providers={"openai": _DummyProvider("openai")},
        global_rules_path=bad_rules,
    )
    assert pf_bad_rules.ok is False
    assert any(c.subsystem == "brain_rules" for c in pf_bad_rules.failed_critical)

    bad_suite = DiscoveredVerifySuite(
        subproject_root=".",
        language="python",
        lint_cmds=[["definitely_nonexistent_verify_binary_xyz", "check"]],
    )
    pf_bad_tools = run_preflight_check(
        repo_root=repo,
        configured_provider="openai",
        configured_model="gpt-5",
        providers={"openai": _DummyProvider("openai")},
        suites=[bad_suite],
    )
    assert pf_bad_tools.ok is False
    assert any(c.subsystem == "verify_tools" for c in pf_bad_tools.failed_critical)


@pytest.mark.asyncio
async def test_router_never_falls_back_silently_on_quota(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    primary = _DummyProvider("primary", error=LLMQuotaExhausted("quota exceeded"))
    fallback = _DummyProvider("fallback", text="should never run")
    registry = ModelRegistry(
        cache_path=tmp_path / "models.json",
        providers={"primary": primary, "fallback": fallback},
        overrides_path=tmp_path / "none.toml",
    )
    router = LLMRouter(
        providers={"primary": primary, "fallback": fallback},
        registry=registry,
        session_factory=session_factory,
        routes_for=lambda _pid: {
            "chat": Route(
                provider="primary",
                model="model-a",
                fallback_provider="fallback",
                fallback_model="model-b",
            )
        },
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=0,
        ),
    )

    with pytest.raises(LLMQuotaExhausted):
        await router.complete("p1", "chat", [LLMMessage(role="user", content="hello")])

    assert len(primary.calls) == 1
    assert fallback.calls == []


def test_unified_model_profile_has_small_task_slot_and_no_fallback() -> None:
    catalog = [
        ModelInfo(id="gemini-4-neon", provider="antigravity_cli"),
        ModelInfo(id="gemini-3-flash", provider="antigravity_cli"),
        ModelInfo(id="claude-sonnet-4", provider="antigravity_cli"),
    ]
    updated = apply_unified_selection(
        {},
        tool_id="antigravity",
        provider_id="antigravity_cli",
        primary_model_id="gemini-4-neon",
        catalog_models=catalog,
        small_task_provider="antigravity_cli",
        small_task_model="gemini-3-flash",
    )
    routes = updated["llm"]["routes"]
    for entry in routes.values():
        assert "fallback_provider" not in entry
        assert "fallback_model" not in entry

    profile = resolve_unified_profile(
        updated,
        global_mode="cli",
        vault=None,
        providers={"antigravity_cli": _DummyProvider("antigravity_cli")},
        catalog_models=catalog,
    )
    assert profile.primary_model == "gemini-4-neon"
    assert profile.small_task_model == "gemini-3-flash"
    assert profile.fast_model == "gemini-3-flash"


def test_brain_complexity_classifier_routes_small_vs_primary() -> None:
    trivial = select_execution_gear(
        prompt="Fix typo in banner text",
        target_files=["app/ui.py"],
        attempt=1,
        has_small_task_model=True,
    )
    assert trivial.model_tier == "small_fast"

    retry_fix = select_execution_gear(
        prompt="Refactor entire authentication architecture and database schema",
        target_files=["a.py", "b.py", "c.py", "d.py"],
        attempt=2,
        failed_gate="stage_1_lint:ruff",
        has_small_task_model=True,
    )
    assert retry_fix.model_tier == "small_fast"

    complex_task = select_execution_gear(
        prompt="Refactor authentication architecture and migrate database schema",
        target_files=["a.py", "b.py", "c.py", "d.py"],
        attempt=1,
        has_small_task_model=True,
    )
    assert complex_task.model_tier == "primary"

    no_small_slot = select_execution_gear(
        prompt="Fix typo in banner text",
        target_files=["app/ui.py"],
        attempt=1,
        has_small_task_model=False,
    )
    assert no_small_slot.model_tier == "primary"


@pytest.mark.asyncio
async def test_task_loop_preflight_zero_calls_and_warm_session_retry_and_economics(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    brain_root = tmp_path / "brain"

    pid = "proj_warm_01"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="WarmProj",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json={
                    "llm": {
                        "routes": {
                            "chat": {"provider": "antigravity_cli", "model": "gemini-4-neon"},
                            "preflight": {"provider": "antigravity_cli", "model": "gemini-3-flash"},
                        }
                    },
                    "model_preference": {
                        "provider": "antigravity_cli",
                        "model": "gemini-4-neon",
                        "small_task_provider": "antigravity_cli",
                        "small_task_model": "gemini-3-flash",
                    },
                },
            )
        )

    recorded_calls: list[tuple[Purpose, list[LLMMessage], str | None]] = []

    class _WarmRouter:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _DummyProvider("antigravity_cli")}

        def routes_for(self, _pid: str) -> dict[str, Route]:
            return {
                "chat": Route("antigravity_cli", "gemini-4-neon"),
                "preflight": Route("antigravity_cli", "gemini-3-flash"),
            }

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
            _ = (project_id, max_tokens, timeout_s, cwd, execution_mode, mode, task_id)
            recorded_calls.append((purpose, list(messages), conversation_id))
            model_used = "gemini-3-flash" if purpose == "preflight" else "gemini-4-neon"
            return CompletionResponse(
                text=f"attempt {len(recorded_calls)} done",
                usage=Usage(tokens_in=100, tokens_out=30),
                model=model_used,
                provider="antigravity_cli",
                raw_id="conv_session_abc",
            )

    # 1. Pre-Flight blocks when repo does not exist (0 LLM calls)
    loop_blocked = AutonomousTaskLoop(
        router=_WarmRouter(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )
    with pytest.raises(PreflightBlockedError) as exc_info:
        await loop_blocked.execute(
            project_id=pid,
            repo_root=tmp_path / "missing_repo",
            user_prompt="Update app.py",
            history=[],
            compaction_state=None,
            compaction_policy=BatchCompactionPolicy(),
        )
    assert "[PRE-FLIGHT BLOCKED]" in exc_info.value.message
    assert recorded_calls == []

    # 2. Warm session reuse on retry + economics recorded on halted_max_attempts
    snap_counter = [0]

    async def _fake_snap(_repo: Path) -> dict[str, tuple[int, int]]:
        snap_counter[0] += 1
        return {"app.py": (snap_counter[0], 10)}

    async def _fake_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "diff --git a/app.py b/app.py\n+x = 2\n"

    fail_counter = [0]

    async def _fake_verify(**_kwargs: object) -> tuple[bool, list[object], str, str, int, int, bool]:
        fail_counter[0] += 1
        return (
            False,
            [],
            "stage_1_lint:ruff",
            f"app.py:{fail_counter[0]}:1: F401 unused import",
            400,
            80,
            False,
        )

    monkeypatch.setattr("app.core.task_loop._snapshot_dirty_files", _fake_snap)
    monkeypatch.setattr("app.core.task_loop._git_diff_text", _fake_diff)
    monkeypatch.setattr("app.core.task_loop.verify_workspace_changes", _fake_verify)

    loop = AutonomousTaskLoop(
        router=_WarmRouter(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )
    result = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Fix app.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
        require_retry_approval=False,
    )

    assert result.status == "halted_max_attempts"
    assert len(recorded_calls) == 2
    # Attempt 1: cold session (conversation_id is None), small_fast tier for 1-file trivial edit
    assert recorded_calls[0][0] == "preflight"
    assert recorded_calls[0][2] is None
    # Attempt 2: warm session reuses conversation_id and sends ONLY compact [fix_user_msg]
    assert recorded_calls[1][0] == "preflight"
    assert recorded_calls[1][2] == "conv_session_abc"
    assert len(recorded_calls[1][1]) == 1
    assert "SURGICAL FIX REQUIRED" in recorded_calls[1][1][0].content

    # Economics ledger recorded even on halted_max_attempts
    records = load_task_economics(BrainStore(brain_root))
    assert len(records) == 1
    assert records[0].status == "halted_max_attempts"
    assert records[0].model_tier == "small_fast"
    assert records[0].zone_c_tokens > 0
    assert records[0].duration_ms >= 0


@pytest.mark.asyncio
async def test_warm_session_expired_id_recovers_cleanly_once(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    brain_root = tmp_path / "brain"

    pid = "proj_exp_01"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="ExpProj",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json={
                    "llm": {"routes": {"chat": {"provider": "antigravity_cli", "model": "gemini-4-neon"}}}
                },
            )
        )

    conv_ids_seen: list[str | None] = []

    class _ExpiringRouter:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _DummyProvider("antigravity_cli")}

        def routes_for(self, _pid: str) -> dict[str, Route]:
            return {"chat": Route("antigravity_cli", "gemini-4-neon")}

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
            _ = (project_id, purpose, messages, max_tokens, timeout_s, cwd, execution_mode, mode, task_id)
            conv_ids_seen.append(conversation_id)
            if conversation_id == "conv_expired":
                raise LLMBadRequest("conversation not found or expired")
            return CompletionResponse(
                text="ok",
                usage=Usage(tokens_in=20, tokens_out=10),
                model="gemini-4-neon",
                provider="antigravity_cli",
                raw_id="conv_expired",
            )

    snap_n = [0]

    async def _fake_snap(_repo: Path) -> dict[str, tuple[int, int]]:
        snap_n[0] += 1
        return {"app.py": (snap_n[0], 10)}

    async def _fake_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "diff --git a/app.py b/app.py\n+x = 2\n"

    verify_n = [0]

    async def _fake_verify(**_kwargs: object) -> tuple[bool, list[object], str, str, int, int, bool]:
        verify_n[0] += 1
        if verify_n[0] == 1:
            return False, [], "stage_1_lint:ruff", "app.py:1:1: F401", 100, 30, False
        return True, [], "", "", 0, 0, False

    monkeypatch.setattr("app.core.task_loop._snapshot_dirty_files", _fake_snap)
    monkeypatch.setattr("app.core.task_loop._git_diff_text", _fake_diff)
    monkeypatch.setattr("app.core.task_loop.verify_workspace_changes", _fake_verify)

    loop = AutonomousTaskLoop(
        router=_ExpiringRouter(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Fix app.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
        require_retry_approval=False,
    )
    assert res.status == "verified_passed"
    # Attempt 1 (None) -> Attempt 2 tries warm ("conv_expired"), fails, retries fresh (None)
    assert conv_ids_seen == [None, "conv_expired", None]


def test_zero_token_observation_masking_and_stage3_gating() -> None:
    big_code = "```python\n" + "\n".join(f"line_{i} = {i} * 123456789" for i in range(25)) + "\n```"
    turns = [
        HistoryTurn(role="user", content=f"Turn 1\n{big_code}", message_id="m1"),
        HistoryTurn(role="assistant", content=f"Turn 2\n{big_code}", message_id="m2"),
        HistoryTurn(role="user", content=f"Turn 3\n{big_code}", message_id="m3"),
        HistoryTurn(role="assistant", content=f"Turn 4\n{big_code}", message_id="m4"),
        HistoryTurn(role="user", content=f"Turn 5\n{big_code}", message_id="m5"),
    ]
    masked = mask_old_observations(turns, keep_recent_turns=3)
    assert "[observation masked — " in masked[0].content
    assert "[observation masked — " in masked[1].content
    assert masked[2].content == turns[2].content
    assert masked[3].content == turns[3].content
    assert masked[4].content == turns[4].content

    # ReFold K-turn cadence preserves cache prefix until fold boundary; at fold_cadence_k=5,
    # old observations are masked before folding while recent turns remain intact.
    prompt, _ = compile_cache_stable_prompt(
        zone_a_system="System rules",
        history=turns,
        current_tail=LLMMessage(role="user", content="Latest request"),
        policy=BatchCompactionPolicy(keep_recent_turns=3, fold_cadence_k=5),
    )
    assert prompt.compaction_performed is True
    assert "[observation masked — " in prompt.zone_b_history[0].content
    assert "[observation masked — " not in prompt.zone_b_history[-1].content

    # Stage-3 diff review gating
    assert _should_run_stage3_diff_review(["tests/test_x.py", "docs/readme.md"], "+ok") is False
    assert _should_run_stage3_diff_review(["backend/app/core/auth.py"], "+ok") is True
    assert _should_run_stage3_diff_review(["backend/app/core/auth.py"], "+" + ("x" * 20_000)) is False


def test_builtin_ast_provider_skips_noise_dirs_and_writes_compact_json(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.py").write_text("def hello() -> int:\n    return 1\n", encoding="utf-8")

    for noisy in ("assets_zed", "spikes", "audit", "docs", "test-results", "logs"):
        d = repo / noisy
        d.mkdir(parents=True)
        (d / "ignored.py").write_text("def should_not_be_indexed() -> None:\n    pass\n", encoding="utf-8")
        assert f"{noisy}/" in IGNORE_LINES

    out_dir = tmp_path / "out"
    provider = BuiltinAstProvider()
    summary = provider.build(repo, out_dir)
    assert summary.node_count > 0

    raw_text = (out_dir / "graph.json").read_text(encoding="utf-8")
    # Compact JSON has no pretty-print indentation newlines inside the object
    assert len(raw_text.strip().splitlines()) == 1
    parsed = json.loads(raw_text)
    indexed_files = {node["file"] for node in parsed["nodes"]}
    assert "src/main.py" in indexed_files
    for noisy in ("assets_zed", "spikes", "audit", "docs", "test-results", "logs"):
        assert f"{noisy}/ignored.py" not in indexed_files


def _four_tier_settings() -> dict[str, object]:
    return {
        "use_global_models": False,
        "model_tiers": {
            "tier1_architect": {"provider": "antigravity_cli", "model": "claude-opus-4"},
            "tier2_coder": {"provider": "antigravity_cli", "model": "gemini-4-neon"},
            "tier3_reviewer": {"provider": "antigravity_cli", "model": "claude-sonnet-4"},
            "tier4_fast": {"provider": "antigravity_cli", "model": "gemini-3-flash"},
        },
        "llm": {
            "routes": {
                "diagnose": {"provider": "antigravity_cli", "model": "claude-opus-4"},
                "chat": {"provider": "antigravity_cli", "model": "gemini-4-neon"},
                "audit": {"provider": "antigravity_cli", "model": "claude-sonnet-4"},
                "preflight": {"provider": "antigravity_cli", "model": "gemini-3-flash"},
            }
        },
    }


@pytest.mark.asyncio
async def test_cascade_t1_pass_through_t2_edit_t3_approve_t4_skipped(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo_c1"
    repo.mkdir()
    for name in ("auth.py", "session.py", "tokens.py", "routes.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    brain_root = tmp_path / "brain_c1"
    pid = "proj_cascade_1"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="Cascade1",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json=_four_tier_settings(),
            )
        )

    calls: list[tuple[Purpose, Literal["plan", "accept-edits"], int]] = []

    class _CascadeRouter1:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _DummyProvider("antigravity_cli")}

        def routes_for(self, _pid: str) -> dict[str, Route]:
            return {
                "diagnose": Route("antigravity_cli", "claude-opus-4"),
                "chat": Route("antigravity_cli", "gemini-4-neon"),
                "audit": Route("antigravity_cli", "claude-sonnet-4"),
                "preflight": Route("antigravity_cli", "gemini-3-flash"),
            }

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
            _ = (project_id, messages, timeout_s, cwd, conversation_id, mode, task_id)
            calls.append((purpose, execution_mode, max_tokens))
            if purpose == "diagnose":
                return CompletionResponse(
                    text="PASS_THROUGH\n- auth.py\n- session.py",
                    usage=Usage(tokens_in=120, tokens_out=15, tokens_cache_read=20),
                    model="claude-opus-4",
                    provider="antigravity_cli",
                )
            if purpose == "chat":
                return CompletionResponse(
                    text="Implemented auth changes.",
                    usage=Usage(tokens_in=600, tokens_out=240, tokens_cache_read=150),
                    model="gemini-4-neon",
                    provider="antigravity_cli",
                )
            if purpose == "audit":
                return CompletionResponse(
                    text="APPROVE",
                    usage=Usage(tokens_in=200, tokens_out=5, tokens_cache_read=0),
                    model="claude-sonnet-4",
                    provider="antigravity_cli",
                )
            raise AssertionError(f"Unexpected purpose: {purpose}")

    snap_n = [0]

    async def _fake_snap(_repo: Path) -> dict[str, tuple[int, int]]:
        snap_n[0] += 1
        return {"auth.py": (snap_n[0], 10), "session.py": (snap_n[0], 20)}

    async def _fake_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "diff --git a/auth.py b/auth.py\n+x = 2\n"

    async def _fake_verify(**_kwargs: object) -> tuple[bool, list[object], str, str, int, int, bool]:
        return True, [], "", "", 0, 0, False

    monkeypatch.setattr("app.core.task_loop._snapshot_dirty_files", _fake_snap)
    monkeypatch.setattr("app.core.task_loop._git_diff_text", _fake_diff)
    monkeypatch.setattr("app.core.task_loop.verify_workspace_changes", _fake_verify)

    events: list[TaskStageEvent] = []
    loop = AutonomousTaskLoop(
        router=_CascadeRouter1(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Refactor authentication across auth.py, session.py, tokens.py, routes.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
        on_stage=events.append,
    )

    assert res.status == "verified_passed"
    assert calls == [
        ("diagnose", "plan", 600),
        ("chat", "accept-edits", 4000),
        ("audit", "plan", 350),
    ]
    by_stage = {s.stage: s for s in res.stage_telemetry}
    assert by_stage["T1"].action == "pass_through"
    assert by_stage["T1"].model == "claude-opus-4"
    assert by_stage["T2"].action == "implemented"
    assert by_stage["T2"].files_changed_count == 2
    assert by_stage["T3"].action == "approve"
    assert by_stage["T4"].action == "skipped"
    assert by_stage["T4"].tokens_in == 0

    lines = res.assistant_summary.splitlines()
    assert lines == [
        "T1 [claude-opus-4] — pass_through | in: 120 | out: 15 | cache: 20",
        "T2 [gemini-4-neon] — implemented (2 files) | in: 600 | out: 240 | cache: 150",
        "T3 [claude-sonnet-4] — approve | in: 200 | out: 5 | cache: 0",
        "T4 [gemini-3-flash] — skipped | in: 0 | out: 0 | cache: 0",
        "TOTAL — in: 920 | out: 260 | cache: 170 | gates: PASS | saved: 16%",
    ]
    emitted_tiers = [
        (e.detail.get("cascade_stage"), e.detail.get("active_tier"), e.detail.get("active_model"))
        for e in events
        if "cascade_stage" in e.detail
    ]
    assert emitted_tiers == [
        ("T1", "tier1_architect", "claude-opus-4"),
        ("T2", "tier2_coder", "gemini-4-neon"),
        ("T3", "tier3_reviewer", "claude-sonnet-4"),
    ]


@pytest.mark.asyncio
async def test_cascade_t1_refined_plan_t2_edit_t3_revise_t4_localized_fix(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo_c2"
    repo.mkdir()
    for name in ("auth.py", "session.py", "tokens.py", "routes.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    brain_root = tmp_path / "brain_c2"
    pid = "proj_cascade_2"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="Cascade2",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json=_four_tier_settings(),
            )
        )

    recorded_msgs: list[tuple[Purpose, Literal["plan", "accept-edits"], str]] = []

    class _CascadeRouter2:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _DummyProvider("antigravity_cli")}

        def routes_for(self, _pid: str) -> dict[str, Route]:
            return {
                "diagnose": Route("antigravity_cli", "claude-opus-4"),
                "chat": Route("antigravity_cli", "gemini-4-neon"),
                "audit": Route("antigravity_cli", "claude-sonnet-4"),
                "preflight": Route("antigravity_cli", "gemini-3-flash"),
            }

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
            _ = (project_id, max_tokens, timeout_s, cwd, conversation_id, mode, task_id)
            recorded_msgs.append((purpose, execution_mode, messages[-1].content))
            if purpose == "diagnose":
                return CompletionResponse(
                    text="1. Add token expiry check in auth.py\n2. Guard empty header in routes.py",
                    usage=Usage(tokens_in=150, tokens_out=40, tokens_cache_read=10),
                    model="claude-opus-4",
                    provider="antigravity_cli",
                )
            if purpose == "chat":
                return CompletionResponse(
                    text="Implemented token expiry check.",
                    usage=Usage(tokens_in=700, tokens_out=260, tokens_cache_read=100),
                    model="gemini-4-neon",
                    provider="antigravity_cli",
                )
            if purpose == "audit":
                return CompletionResponse(
                    text="REVISE:\n- Handle None token in auth.py line 4\n- Add explicit return type",
                    usage=Usage(tokens_in=220, tokens_out=30, tokens_cache_read=0),
                    model="claude-sonnet-4",
                    provider="antigravity_cli",
                )
            if purpose == "preflight":
                return CompletionResponse(
                    text="Applied localized null guard and return type.",
                    usage=Usage(tokens_in=180, tokens_out=50, tokens_cache_read=40),
                    model="gemini-3-flash",
                    provider="antigravity_cli",
                )
            raise AssertionError(f"Unexpected purpose: {purpose}")

    snap_n = [0]

    async def _fake_snap(_repo: Path) -> dict[str, tuple[int, int]]:
        snap_n[0] += 1
        return {"auth.py": (snap_n[0], 10)}

    async def _fake_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "diff --git a/auth.py b/auth.py\n+def check(tok): return bool(tok)\n"

    async def _fake_verify(**_kwargs: object) -> tuple[bool, list[object], str, str, int, int, bool]:
        return True, [], "", "", 0, 0, False

    monkeypatch.setattr("app.core.task_loop._snapshot_dirty_files", _fake_snap)
    monkeypatch.setattr("app.core.task_loop._git_diff_text", _fake_diff)
    monkeypatch.setattr("app.core.task_loop.verify_workspace_changes", _fake_verify)

    events: list[TaskStageEvent] = []
    loop = AutonomousTaskLoop(
        router=_CascadeRouter2(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Refactor authentication across auth.py, session.py, tokens.py, routes.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
        on_stage=events.append,
    )

    assert res.status == "verified_passed"
    assert [p for p, _, _ in recorded_msgs] == ["diagnose", "chat", "audit", "preflight"]
    assert [m for _, m, _ in recorded_msgs] == ["plan", "accept-edits", "plan", "accept-edits"]
    assert "### T1 Architect Brief" in recorded_msgs[1][2]
    assert "Handle None token in auth.py line 4" in recorded_msgs[3][2]

    lines = res.assistant_summary.splitlines()
    assert lines == [
        "T1 [claude-opus-4] — refined_plan | in: 150 | out: 40 | cache: 10",
        "T2 [gemini-4-neon] — implemented (1 files) | in: 700 | out: 260 | cache: 100",
        "T3 [claude-sonnet-4] — revise | in: 220 | out: 30 | cache: 0",
        "T4 [gemini-3-flash] — fixed | in: 180 | out: 50 | cache: 40",
        "TOTAL — in: 1250 | out: 380 | cache: 150 | gates: PASS | saved: 11%",
    ]
    assert [e.detail.get("cascade_stage") for e in events if "cascade_stage" in e.detail] == [
        "T1",
        "T2",
        "T3",
        "T4",
    ]


@pytest.mark.asyncio
async def test_cascade_trivial_tier4_fast_skips_t1_and_t3_cleanly(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo_c3"
    repo.mkdir()
    (repo / "banner.py").write_text("TITLE = 'Helo'\n", encoding="utf-8")
    brain_root = tmp_path / "brain_c3"
    pid = "proj_cascade_3"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="Cascade3",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json=_four_tier_settings(),
            )
        )

    called_purposes: list[Purpose] = []

    class _TrivialRouter:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _DummyProvider("antigravity_cli")}

        def routes_for(self, _pid: str) -> dict[str, Route]:
            return {
                "diagnose": Route("antigravity_cli", "claude-opus-4"),
                "chat": Route("antigravity_cli", "gemini-4-neon"),
                "audit": Route("antigravity_cli", "claude-sonnet-4"),
                "preflight": Route("antigravity_cli", "gemini-3-flash"),
            }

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
                messages,
                max_tokens,
                timeout_s,
                cwd,
                execution_mode,
                conversation_id,
                mode,
                task_id,
            )
            called_purposes.append(purpose)
            return CompletionResponse(
                text="Fixed typo.",
                usage=Usage(tokens_in=90, tokens_out=20, tokens_cache_read=30),
                model="gemini-3-flash",
                provider="antigravity_cli",
            )

    snap_n = [0]

    async def _fake_snap(_repo: Path) -> dict[str, tuple[int, int]]:
        snap_n[0] += 1
        return {"banner.py": (snap_n[0], 15)}

    async def _fake_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "diff --git a/banner.py b/banner.py\n+TITLE = 'Hello'\n"

    async def _fake_verify(**_kwargs: object) -> tuple[bool, list[object], str, str, int, int, bool]:
        return True, [], "", "", 0, 0, False

    monkeypatch.setattr("app.core.task_loop._snapshot_dirty_files", _fake_snap)
    monkeypatch.setattr("app.core.task_loop._git_diff_text", _fake_diff)
    monkeypatch.setattr("app.core.task_loop.verify_workspace_changes", _fake_verify)

    loop = AutonomousTaskLoop(
        router=_TrivialRouter(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Fix typo in banner.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )

    assert res.status == "verified_passed"
    assert called_purposes == ["preflight"]
    by_stage = {s.stage: s for s in res.stage_telemetry}
    assert by_stage["T1"].action == "skipped"
    assert by_stage["T1"].tokens_in == 0
    assert by_stage["T3"].action == "skipped"
    assert by_stage["T3"].tokens_in == 0
    assert by_stage["T4"].action == "skipped"
    assert by_stage["T2"].model == "gemini-3-flash"
    assert by_stage["T2"].action == "implemented"
    assert "TOTAL — in: 90 | out: 20 | cache: 30 | gates: PASS" in res.assistant_summary


@pytest.mark.asyncio
async def test_structured_prompt_triggers_pass_through_local_zero_t1_tokens(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.dual_gear import is_prompt_already_structured

    structured_prompt = (
        "## Refactor billing\n"
        "1. Update `billing.py` to validate currency codes.\n"
        "2. Update `invoices.py` to emit structured errors.\n"
    )
    assert is_prompt_already_structured(structured_prompt) is True
    assert is_prompt_already_structured("Refactor authentication across auth.py, session.py") is False

    repo = tmp_path / "repo_struct"
    repo.mkdir()
    for name in ("billing.py", "invoices.py", "ledger.py", "tax.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    brain_root = tmp_path / "brain_struct"
    pid = "proj_struct_1"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="StructProj",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json=_four_tier_settings(),
            )
        )

    calls: list[tuple[Purpose, Path | None, Literal["plan", "accept-edits"]]] = []

    class _StructRouter:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _DummyProvider("antigravity_cli")}

        def routes_for(self, _pid: str) -> dict[str, Route]:
            return {
                "diagnose": Route("antigravity_cli", "claude-opus-4"),
                "chat": Route("antigravity_cli", "gemini-4-neon"),
                "audit": Route("antigravity_cli", "claude-sonnet-4"),
                "preflight": Route("antigravity_cli", "gemini-3-flash"),
            }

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
            _ = (project_id, messages, max_tokens, timeout_s, conversation_id, mode, task_id)
            calls.append((purpose, cwd, execution_mode))
            if purpose == "chat":
                return CompletionResponse(
                    text="Done.",
                    usage=Usage(tokens_in=200, tokens_out=50),
                    model="gemini-4-neon",
                    provider="antigravity_cli",
                )
            if purpose == "audit":
                return CompletionResponse(
                    text="APPROVE",
                    usage=Usage(tokens_in=100, tokens_out=5),
                    model="claude-sonnet-4",
                    provider="antigravity_cli",
                )
            raise AssertionError(f"Unexpected purpose: {purpose}")

    snap_n = [0]

    async def _fake_snap(_repo: Path) -> dict[str, tuple[int, int]]:
        snap_n[0] += 1
        return {"billing.py": (snap_n[0], 10), "invoices.py": (snap_n[0], 10)}

    async def _fake_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "diff --git a/billing.py b/billing.py\n+x = 2\n"

    async def _fake_verify(**_kwargs: object) -> tuple[bool, list[object], str, str, int, int, bool]:
        return True, [], "", "", 0, 0, False

    monkeypatch.setattr("app.core.task_loop._snapshot_dirty_files", _fake_snap)
    monkeypatch.setattr("app.core.task_loop._git_diff_text", _fake_diff)
    monkeypatch.setattr("app.core.task_loop.verify_workspace_changes", _fake_verify)

    loop = AutonomousTaskLoop(
        router=_StructRouter(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )
    res = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt=structured_prompt,
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )

    assert res.status == "verified_passed"
    assert [p for p, _, _ in calls] == ["chat", "audit"]
    assert calls[0][1] == repo
    assert calls[1][1] is None
    by_stage = {s.stage: s for s in res.stage_telemetry}
    assert by_stage["T1"].action == "pass_through_local"
    assert by_stage["T1"].tokens_in == 0
    assert by_stage["T1"].tokens_out == 0
    assert "T1 [claude-opus-4] — pass_through_local | in: 0 | out: 0 | cache: 0" in res.assistant_summary


@pytest.mark.asyncio
async def test_t1_and_t3_isolated_cwd_compact_diff_and_t3_tiny_diff_skip(
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo_iso"
    repo.mkdir()
    for name in ("utils.py", "helpers.py", "formatters.py", "parsers.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    brain_root = tmp_path / "brain_iso"
    pid = "proj_iso_1"
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="IsoProj",
                target_repo_path=str(repo),
                base_branch="main",
                settings_json=_four_tier_settings(),
            )
        )

    recorded: list[tuple[Purpose, Path | None, list[LLMMessage]]] = []

    class _IsoRouter:
        def __init__(self) -> None:
            self.providers = {"antigravity_cli": _DummyProvider("antigravity_cli")}

        def routes_for(self, _pid: str) -> dict[str, Route]:
            return {
                "diagnose": Route("antigravity_cli", "claude-opus-4"),
                "chat": Route("antigravity_cli", "gemini-4-neon"),
                "audit": Route("antigravity_cli", "claude-sonnet-4"),
                "preflight": Route("antigravity_cli", "gemini-3-flash"),
            }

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
            _ = (project_id, max_tokens, timeout_s, execution_mode, conversation_id, mode, task_id)
            recorded.append((purpose, cwd, list(messages)))
            if purpose == "diagnose":
                return CompletionResponse(
                    text="PASS_THROUGH",
                    usage=Usage(tokens_in=50, tokens_out=5),
                    model="claude-opus-4",
                    provider="antigravity_cli",
                )
            if purpose == "chat":
                return CompletionResponse(
                    text="Edited.",
                    usage=Usage(tokens_in=150, tokens_out=40),
                    model="gemini-4-neon",
                    provider="antigravity_cli",
                )
            if purpose == "audit":
                return CompletionResponse(
                    text="APPROVE",
                    usage=Usage(tokens_in=80, tokens_out=5),
                    model="claude-sonnet-4",
                    provider="antigravity_cli",
                )
            raise AssertionError(f"Unexpected purpose: {purpose}")

    snap_n = [0]
    changed_mode = ["single"]

    async def _fake_snap(_repo: Path) -> dict[str, tuple[int, int]]:
        snap_n[0] += 1
        if changed_mode[0] == "single":
            return {"utils.py": (snap_n[0], 10)}
        return {"utils.py": (snap_n[0], 10), "helpers.py": (snap_n[0], 10)}

    async def _fake_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "diff --git a/utils.py b/utils.py\n+x = 2\n"

    async def _fake_compact_diff(_repo: Path, paths: Sequence[str] | None = None) -> str:
        _ = paths
        return "COMPACT_U1_DIFF\n+x = 2\n"

    async def _fake_verify(**_kwargs: object) -> tuple[bool, list[object], str, str, int, int, bool]:
        return True, [], "", "", 0, 0, False

    monkeypatch.setattr("app.core.task_loop._snapshot_dirty_files", _fake_snap)
    monkeypatch.setattr("app.core.task_loop._git_diff_text", _fake_diff)
    monkeypatch.setattr("app.core.task_loop._git_diff_compact", _fake_compact_diff)
    monkeypatch.setattr("app.core.task_loop.verify_workspace_changes", _fake_verify)

    loop = AutonomousTaskLoop(
        router=_IsoRouter(),
        brain_for=lambda _p: BrainStore(brain_root),
        session_factory=session_factory,
        max_attempts=2,
    )

    # 1) Tiny 1-file non-security change -> T1 runs with cwd=None, T3 is skipped (0 tokens)
    res_tiny = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Redesign architecture for utils.py, helpers.py, formatters.py, parsers.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )
    assert res_tiny.status == "verified_passed"
    assert [p for p, _, _ in recorded] == ["diagnose", "chat"]
    assert recorded[0][1] is None
    assert "NO TOOLS:" in recorded[0][2][0].content
    by_stage_tiny = {s.stage: s for s in res_tiny.stage_telemetry}
    assert by_stage_tiny["T3"].action == "skipped"
    assert by_stage_tiny["T3"].tokens_in == 0

    # 2) Multi-file change -> T3 runs with cwd=None and compact diff
    recorded.clear()
    changed_mode[0] = "multi"
    res_multi = await loop.execute(
        project_id=pid,
        repo_root=repo,
        user_prompt="Redesign architecture for utils.py, helpers.py, formatters.py, parsers.py",
        history=[],
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )
    assert res_multi.status == "verified_passed"
    assert [p for p, _, _ in recorded] == ["diagnose", "chat", "audit"]
    assert recorded[2][1] is None
    assert "NO TOOLS:" in recorded[2][2][0].content
    assert "COMPACT_U1_DIFF" in recorded[2][2][-1].content


@pytest.mark.asyncio
async def test_antigravity_cli_disables_slash_commands_in_isolated_plan_mode() -> None:
    from app.core.safe_exec import ExecResult
    from app.llm.providers.antigravity_cli import AntigravityCliProvider

    captured_argv: list[list[str]] = []

    def _fake_runner(argv: Sequence[str], *, cwd: Path, timeout_s: float) -> ExecResult:
        _ = (cwd, timeout_s)
        captured_argv.append(list(argv))
        return ExecResult(
            args=tuple(argv),
            returncode=0,
            stdout=json.dumps({"status": "SUCCESS", "response": "PASS_THROUGH"}),
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    provider = AntigravityCliProvider(binary_path="agy.exe", runner=_fake_runner)
    resp = await provider.complete(
        CompletionRequest(
            model="claude-opus-4",
            messages=[LLMMessage(role="user", content="Plan this")],
            cwd=None,
            execution_mode="plan",
        )
    )
    assert resp.text == "PASS_THROUGH"
    assert len(captured_argv) == 1
    assert "--disable-slash-commands" in captured_argv[0]
