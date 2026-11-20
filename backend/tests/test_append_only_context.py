"""Deterministic offline tests for 3-zone append-only context, batch compaction, and DB migration."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from app.api.chats import build_chats_router
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.errors import ValidationFailure
from app.core.ids import new_id
from app.db.base import Base
from app.db.migrate import alembic_config, current_revision, run_migrations
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.db.session import make_engine, make_session_factory, session_scope, sqlite_url
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import CompletionRequest, CompletionResponse, LLMMessage, ModelInfo, Usage
from app.main import create_app
from app.memory.brain_store import BrainStore
from app.memory.context_builder import (
    BatchCompactionPolicy,
    CompactionState,
    HistoryTurn,
    assert_no_volatile_tokens,
    compile_cache_stable_prompt,
    compile_zone_a,
    render_canonical_mapping,
)


def test_byte_for_byte_prefix_stability_across_8_turns() -> None:
    """Across turns 1..8 below trigger, zone_a_sha256 is identical and turn k is exact prefix of k+1."""
    zone_a, expected_sha = compile_zone_a(
        {
            "INVARIANTS": "Never use shell=True. Always use UTF-8.",
            "ACTIVE_RULES": "- F2 anti-stub\n- F5 mypy strict",
            "ADR_CONSTRAINTS": "ADR-001: SQLite WAL mode.",
            "TECH_LOCK": render_canonical_mapping({"python": "3.11.9", "pydantic": "2.11.7"}),
            "CODE_MAP": "backend/app/llm/router.py -> LLMRouter",
        }
    )

    policy = BatchCompactionPolicy(trigger_tokens=12_000, target_tokens=4_000, keep_recent_turns=4)
    state = CompactionState()
    history: list[HistoryTurn] = []
    turn_messages: list[list[LLMMessage]] = []

    for turn_num in range(1, 9):
        user_text = f"User prompt for turn {turn_num}: inspect module {turn_num}."
        prompt, state = compile_cache_stable_prompt(
            zone_a_system=zone_a,
            history=history,
            current_tail=LLMMessage(role="user", content=user_text),
            policy=policy,
            prior_state=state,
        )
        assert prompt.zone_a_sha256 == expected_sha
        assert prompt.compaction_performed is False

        msgs = prompt.to_messages()
        assert msgs[0].role == "system"
        assert msgs[0].cache_control == "ephemeral"
        assert msgs[-1].role == "user"
        assert msgs[-1].cache_control is None

        if len(prompt.zone_b_history) >= 2:
            assert prompt.zone_b_history[-1].cache_control == "ephemeral"
            assert all(m.cache_control is None for m in prompt.zone_b_history[:-1])

        turn_messages.append(msgs)
        history.append(HistoryTurn(role="user", content=user_text, message_id=f"u-{turn_num}"))
        history.append(
            HistoryTurn(
                role="assistant",
                content=f"Assistant answer for turn {turn_num}.",
                message_id=f"a-{turn_num}",
            )
        )

    # Turn k message sequence is an exact byte-for-byte prefix of turn k+1
    for idx in range(len(turn_messages) - 1):
        prev_pairs = [(m.role, m.content) for m in turn_messages[idx]]
        next_pairs = [(m.role, m.content) for m in turn_messages[idx + 1]]
        assert next_pairs[: len(prev_pairs)] == prev_pairs


def test_batch_compaction_fires_once_then_resumes_append_only() -> None:
    """Crossing trigger_tokens compacts ONCE on turn T; turns T+1..T+3 stay strictly append-only."""
    zone_a, _ = compile_zone_a({"INVARIANTS": "Strict deterministic zone A."})
    policy = BatchCompactionPolicy(trigger_tokens=1_200, target_tokens=350, keep_recent_turns=4)
    state = CompactionState()
    history: list[HistoryTurn] = []

    compaction_turn: int | None = None
    post_compaction_messages: list[list[LLMMessage]] = []

    # Build long turns (~160 tokens per user+assistant pair) until compaction fires on turn T,
    # then run 3 more turns T+1..T+3 below the next trigger threshold.
    turn_num = 0
    while True:
        turn_num += 1
        user_text = f"Turn {turn_num} request: " + ("detail " * 40)
        prompt, state = compile_cache_stable_prompt(
            zone_a_system=zone_a,
            history=history,
            current_tail=LLMMessage(role="user", content=user_text),
            policy=policy,
            prior_state=state,
        )
        msgs = prompt.to_messages()

        if compaction_turn is None:
            if prompt.compaction_performed:
                compaction_turn = turn_num
                assert state.compacted_summary is not None
                assert state.compacted_up_to_message_id is not None
                # Zone B has 1 compacted checkpoint + 4 verbatim recent turns
                assert len(prompt.zone_b_history) == 5
                assert prompt.zone_b_history[0].content.startswith("[Compacted conversation checkpoint]")
                post_compaction_messages.append(msgs)
        else:
            # Turns T+1, T+2, T+3 MUST NOT compact again and MUST stay byte-for-byte append-only
            assert prompt.compaction_performed is False
            post_compaction_messages.append(msgs)
            if len(post_compaction_messages) == 4:
                break

        history.append(HistoryTurn(role="user", content=user_text, message_id=f"u-{turn_num}"))
        history.append(
            HistoryTurn(
                role="assistant",
                content=f"Turn {turn_num} answer: " + ("analysis " * 40),
                message_id=f"a-{turn_num}",
            )
        )
        assert turn_num < 30, "Batch compaction never triggered within 30 turns"

    assert compaction_turn is not None
    assert len(post_compaction_messages) == 4
    # Turn T, T+1, T+2, T+3 must form strict byte-for-byte append-only prefixes!
    for idx in range(len(post_compaction_messages) - 1):
        prev_pairs = [(m.role, m.content) for m in post_compaction_messages[idx]]
        next_pairs = [(m.role, m.content) for m in post_compaction_messages[idx + 1]]
        assert next_pairs[: len(prev_pairs)] == prev_pairs


def test_zone_a_no_volatility_across_time_and_key_order() -> None:
    """Zone A yields identical SHA-256 across wall-clock instants and forbids volatile tokens."""
    t1 = datetime.now(UTC)
    text_a, sha_a = compile_zone_a(
        {
            "TECH_LOCK": render_canonical_mapping({"b": 2, "a": 1}),
            "INVARIANTS": "Rule one.",
            "ACTIVE_RULES": "Rule two.",
        }
    )
    time.sleep(0.02)
    t2 = datetime.now(UTC)
    assert t2 >= t1

    text_b, sha_b = compile_zone_a(
        {
            "ACTIVE_RULES": "Rule two.",
            "INVARIANTS": "Rule one.",
            "TECH_LOCK": render_canonical_mapping({"a": 1, "b": 2}),
        }
    )
    assert text_a == text_b
    assert sha_a == sha_b

    with pytest.raises(ValidationFailure, match="iso_timestamp"):
        assert_no_volatile_tokens("Generated at 2026-11-20T17:30:00Z")
    with pytest.raises(ValidationFailure, match="uuid"):
        assert_no_volatile_tokens("Request 550e8400-e29b-41d4-a716-446655440000")
    with pytest.raises(ValidationFailure, match="attempt_counter"):
        assert_no_volatile_tokens("Current Attempt #3 failure")


def test_alembic_upgrade_0002_to_0003_preserves_cost_ledger_rows(tmp_path: Path) -> None:
    """Upgrading an existing v4 (rev 0002) SQLite DB preserves cost_ledger rows with 0 cache defaults."""
    db_path = tmp_path / "v4_legacy.db"
    cfg = alembic_config(sqlite_url(db_path))

    command.upgrade(cfg, "0002")
    assert current_revision(db_path) == "0002"

    now_iso = "2026-11-20 10:00:00"
    engine = make_engine(db_path)
    factory_0002 = make_session_factory(engine)
    try:
        with factory_0002() as session:
            session.add(
                Project(
                    id="proj_v4",
                    name="Legacy V4",
                    target_repo_path="/repo/v4",
                )
            )
            session.commit()
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO cost_ledger (id, project_id, provider, model, purpose, "
                    "tokens_in, tokens_out, estimated_cost_usd, created_at, updated_at) "
                    "VALUES ('cl_v4_1', 'proj_v4', 'anthropic', 'claude-sonnet-4-5', 'chat', "
                    "1500, 300, 0.009, :ts, :ts)"
                ),
                {"ts": now_iso},
            )
    finally:
        engine.dispose()

    run_migrations(db_path)
    assert current_revision(db_path) == "0003"
    # Verify idempotent re-run
    run_migrations(db_path)
    assert current_revision(db_path) == "0003"

    engine = make_engine(db_path)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            row = session.get(CostLedger, "cl_v4_1")
            assert row is not None
            assert row.tokens_in == 1500
            assert row.tokens_out == 300
            assert row.estimated_cost_usd == pytest.approx(0.009)
            assert row.tokens_cache_read == 0
            assert row.tokens_cache_write == 0
            assert row.cache_savings_usd == pytest.approx(0.0)
            assert row.mode == "update"
            assert row.task_id is None
    finally:
        engine.dispose()


class _CachingChatProvider:
    name = "anthropic"

    def __init__(self) -> None:
        self.calls: list[CompletionRequest] = []

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id="claude-sonnet-test",
                provider=self.name,
                input_price_per_mtok=3.0,
                output_price_per_mtok=15.0,
                tags=["coding"],
            )
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        turn_idx = len(self.calls) + 1
        self.calls.append(request)
        if turn_idx == 1:
            usage = Usage(tokens_in=200, tokens_cache_read=0, tokens_cache_write=1_000, tokens_out=50)
        else:
            usage = Usage(tokens_in=100, tokens_cache_read=1_000, tokens_cache_write=0, tokens_out=50)
        return CompletionResponse(
            text=f"Reply {turn_idx}",
            usage=usage,
            model=request.model,
            provider=self.name,
        )


def test_chat_api_append_only_prefix_and_session_cache_telemetry(tmp_path: Path) -> None:
    """Chat API keeps prefix byte-stable across turns and exposes per-message & session cache telemetry."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    session_factory: sessionmaker[Session] = make_session_factory(engine)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    pid = new_id()
    with session_scope(session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="Chat Cache Project",
                target_repo_path=str(repo_dir),
                base_branch="main",
            )
        )

    provider = _CachingChatProvider()
    overrides = tmp_path / "models.toml"
    overrides.write_text(
        '[[model]]\nprovider = "anthropic"\nid = "claude-sonnet-test"\n'
        'input_price_per_mtok = 3.0\noutput_price_per_mtok = 15.0\ntags = ["coding"]\n',
        encoding="utf-8",
        newline="\n",
    )
    registry = ModelRegistry(
        cache_path=tmp_path / "cache.json",
        providers={"anthropic": provider},
        overrides_path=overrides,
    )
    llm_router = LLMRouter(
        providers={"anthropic": provider},
        registry=registry,
        session_factory=session_factory,
        routes_for=lambda _pid: {"chat": Route("anthropic", "claude-sonnet-test")},
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=0,
        ),
        clock=lambda: datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
    )

    token = "d" * 32
    token_auth = TokenAuth(token)
    chats_router = build_chats_router(
        token_auth=token_auth,
        session_factory=session_factory,
        router=llm_router,
        brain_for=lambda p: BrainStore(tmp_path / "brains" / p),
    )
    app = create_app(settings=Settings(), token_auth=token_auth, routers=[chats_router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    headers = {"Authorization": f"Bearer {token}"}

    chat_id = client.post(f"/api/projects/{pid}/chats", headers=headers).json()["id"]

    responses = []
    for i in range(1, 5):
        res = client.post(
            f"/api/projects/{pid}/chats/{chat_id}/messages",
            headers=headers,
            json={"content": f"Question {i}", "mode": "ask"},
        )
        assert res.status_code == 200
        responses.append(res.json())

    # Zone A SHA-256 identical across all 4 turns
    shas = {r["zone_a_sha256"] for r in responses}
    assert len(shas) == 1

    # Turn k message list is exact byte-for-byte prefix of turn k+1
    assert len(provider.calls) == 4
    for idx in range(3):
        prev_pairs = [(m.role, m.content) for m in provider.calls[idx].messages]
        next_pairs = [(m.role, m.content) for m in provider.calls[idx + 1].messages]
        assert next_pairs[: len(prev_pairs)] == prev_pairs

    # Turn 4 telemetry: 1,000 cache read on turn 4, 3,000 cumulative across session
    last = responses[-1]
    assert last["tokens_cache_read"] == 1_000
    assert last["cache_hit_ratio"] == pytest.approx(1_000 / 1_100, abs=1e-6)
    assert last["cache_savings_usd"] > 0.0
    assert last["session_tokens_cache_read"] == 3_000
    assert last["session_tokens_cache_write"] == 1_000
    assert last["session_cache_hit_ratio"] > 0.5
    assert last["session_cache_savings_usd"] > 0.0
    assert last["assistant_message"]["tokens_cache_read"] == 1_000
