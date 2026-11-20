"""Deterministic offline tests for provider-native prompt caching and cache cost telemetry."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.ids import new_id
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.db.session import make_engine, make_session_factory, session_scope
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.providers.gemini import GeminiProvider
from app.llm.providers.openai_compat import OpenAICompatProvider
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route, RouterSettings
from app.llm.types import CompletionRequest, LLMMessage, ModelInfo, Usage


@pytest.fixture
def db_session_factory() -> sessionmaker[Session]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    return make_session_factory(engine)


async def test_anthropic_emits_structured_cache_control_caps_at_4_and_parses_usage() -> None:
    """Anthropic emits ephemeral cache blocks, enforces max 4 breakpoints, and parses cache tokens."""
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "id": "msg_cache_01",
                "content": [{"type": "text", "text": "cached reply"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 250,
                    "cache_read_input_tokens": 4_000,
                    "cache_creation_input_tokens": 1_000,
                    "output_tokens": 120,
                },
            },
        )

    provider = AnthropicProvider(
        key_getter=lambda: "sk-ant-test",
        transport=httpx.MockTransport(handler),
    )

    # Mark 2 system blocks + 5 message turns = 7 markers (must cap cleanly to 4: last system + 3 latest msgs)
    messages = [
        LLMMessage(role="system", content="Older system fragment", cache_control="ephemeral"),
        LLMMessage(role="system", content="Pinned Zone A invariants", cache_control="ephemeral"),
        LLMMessage(role="user", content="u1", cache_control="ephemeral"),
        LLMMessage(role="assistant", content="a1", cache_control="ephemeral"),
        LLMMessage(role="user", content="u2", cache_control="ephemeral"),
        LLMMessage(role="assistant", content="a2", cache_control="ephemeral"),
        LLMMessage(role="user", content="u3", cache_control="ephemeral"),
    ]
    req = CompletionRequest(model="claude-sonnet-4-5", messages=messages)
    resp = await provider.complete(req)

    assert resp.text == "cached reply"
    assert resp.usage.tokens_in == 250
    assert resp.usage.tokens_cache_read == 4_000
    assert resp.usage.tokens_cache_write == 1_000
    assert resp.usage.tokens_out == 120
    assert resp.usage.total_tokens_in == 5_250
    assert resp.usage.cache_hit_ratio == pytest.approx(4_000 / 5_250, abs=1e-9)

    assert len(captured) == 1
    payload = captured[0]
    sys_blocks = payload["system"]
    assert isinstance(sys_blocks, list)
    assert len(sys_blocks) == 2
    assert "cache_control" not in sys_blocks[0]
    assert sys_blocks[1] == {
        "type": "text",
        "text": "Pinned Zone A invariants",
        "cache_control": {"type": "ephemeral"},
    }

    sent_msgs = payload["messages"]
    assert isinstance(sent_msgs, list)
    assert len(sent_msgs) == 5
    # First two messages dropped their cache_control; last 3 retained structured ephemeral blocks
    assert isinstance(sent_msgs[0]["content"], str)
    assert isinstance(sent_msgs[1]["content"], str)
    for idx in (2, 3, 4):
        content_blocks = sent_msgs[idx]["content"]
        assert isinstance(content_blocks, list)
        assert content_blocks[0]["cache_control"] == {"type": "ephemeral"}

    # Verify total cache_control breakpoints across system + messages == 4
    sys_cc = sum(1 for blk in sys_blocks if isinstance(blk, dict) and "cache_control" in blk)
    msg_cc = sum(
        1
        for msg in sent_msgs
        if isinstance(msg, dict)
        and isinstance(msg.get("content"), list)
        and any(isinstance(b, dict) and "cache_control" in b for b in msg["content"])
    )
    assert sys_cc + msg_cc == 4


async def test_gemini_attaches_cached_content_and_parses_cached_tokens() -> None:
    """Gemini attaches cachedContent (omitting systemInstruction) and subtracts cached tokens safely."""
    captured: list[dict[str, object]] = []
    responses = [
        {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": "gemini cached ok"}]},
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 5_000,
                "cachedContentTokenCount": 3_800,
                "candidatesTokenCount": 90,
            },
        },
        {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": "non-negative clamp"}]},
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 100,
                "cachedContentTokenCount": 500,
                "candidatesTokenCount": 20,
            },
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=responses.pop(0))

    provider = GeminiProvider(
        key_getter=lambda: "gm-test-key",
        transport=httpx.MockTransport(handler),
    )

    req = CompletionRequest(
        model="gemini-2.5-flash",
        messages=[
            LLMMessage(role="system", content="Baked into cache"),
            LLMMessage(role="user", content="Answer based on cached context."),
        ],
        gemini_cached_content="cachedContents/abc123",
    )
    resp = await provider.complete(req)
    assert resp.usage == Usage(tokens_in=1_200, tokens_cache_read=3_800, tokens_out=90)
    assert resp.usage.cache_hit_ratio == pytest.approx(3_800 / 5_000, abs=1e-9)
    assert captured[0]["cachedContent"] == "cachedContents/abc123"
    assert "systemInstruction" not in captured[0]

    # Second call ensures tokens_in clamps at 0 if cachedContentTokenCount > promptTokenCount
    req2 = CompletionRequest(
        model="gemini-2.5-flash",
        messages=[
            LLMMessage(role="system", content="Regular system prompt"),
            LLMMessage(role="user", content="Ping"),
        ],
    )
    resp2 = await provider.complete(req2)
    assert resp2.usage.tokens_in == 0
    assert resp2.usage.tokens_cache_read == 500
    assert resp2.usage.tokens_out == 20
    assert "systemInstruction" in captured[1]
    assert "cachedContent" not in captured[1]


async def test_openai_compat_parses_cached_tokens_and_preserves_order() -> None:
    """OpenAI-compat preserves message order, parses prompt_tokens_details.cached_tokens, and defaults 0."""
    captured: list[dict[str, object]] = []
    payloads = [
        {
            "id": "chatcmpl_1",
            "model": "gpt-4.1",
            "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": "ok cached"}}
            ],
            "usage": {
                "prompt_tokens": 2_000,
                "completion_tokens": 150,
                "prompt_tokens_details": {"cached_tokens": 1_500},
            },
        },
        {
            "id": "chatcmpl_2",
            "model": "gpt-4.1",
            "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": "ok uncached"}}
            ],
            "usage": {
                "prompt_tokens": 600,
                "completion_tokens": 40,
            },
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=payloads.pop(0))

    provider = OpenAICompatProvider(
        name="openai",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: "sk-test",
        transport=httpx.MockTransport(handler),
    )

    msgs = [
        LLMMessage(role="system", content="Deterministic prefix"),
        LLMMessage(role="user", content="Turn 1"),
        LLMMessage(role="assistant", content="Reply 1"),
        LLMMessage(role="user", content="Turn 2"),
    ]
    resp1 = await provider.complete(
        CompletionRequest(model="gpt-4.1", messages=msgs, cache_key="prefix-sha-1")
    )
    assert resp1.usage == Usage(tokens_in=500, tokens_cache_read=1_500, tokens_out=150)
    assert resp1.usage.cache_hit_ratio == pytest.approx(0.75, abs=1e-9)
    assert captured[0]["messages"] == [
        {"role": "system", "content": "Deterministic prefix"},
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Reply 1"},
        {"role": "user", "content": "Turn 2"},
    ]

    resp2 = await provider.complete(CompletionRequest(model="gpt-4.1", messages=msgs))
    assert resp2.usage == Usage(tokens_in=600, tokens_cache_read=0, tokens_out=40)


async def test_llm_router_computes_cache_adjusted_cost_and_writes_ledger(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """LLMRouter prices uncached/cache_read/cache_write/out separately and records savings in CostLedger."""
    pid = new_id()
    with session_scope(db_session_factory) as session:
        session.add(
            Project(
                id=pid,
                name="Cache Ledger Project",
                target_repo_path=str(tmp_path),
                base_branch="main",
            )
        )

    def anthropic_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_router_1",
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 100_000,
                    "cache_read_input_tokens": 500_000,
                    "cache_creation_input_tokens": 200_000,
                    "output_tokens": 50_000,
                },
            },
        )

    ant = AnthropicProvider(
        key_getter=lambda: "sk-ant-test",
        transport=httpx.MockTransport(anthropic_handler),
    )

    overrides_toml = tmp_path / "models.toml"
    overrides_toml.write_text(
        "\n".join(
            [
                "[[model]]",
                'provider = "anthropic"',
                'id = "claude-sonnet-test"',
                "input_price_per_mtok = 3.0",
                "output_price_per_mtok = 15.0",
                'tags = ["coding"]',
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    registry = ModelRegistry(
        cache_path=tmp_path / "models_cache.json",
        providers={"anthropic": ant},
        overrides_path=overrides_toml,
    )
    # Register a second model with explicit cache prices to verify override precedence
    registry.register_custom_model(
        ModelInfo(
            id="claude-sonnet-explicit",
            provider="anthropic",
            input_price_per_mtok=4.0,
            output_price_per_mtok=20.0,
            cache_read_price_per_mtok=0.20,
            cache_write_price_per_mtok=5.0,
            tags=["coding"],
        )
    )

    router = LLMRouter(
        providers={"anthropic": ant},
        registry=registry,
        session_factory=db_session_factory,
        routes_for=lambda _pid: {"chat": Route("anthropic", "claude-sonnet-test")},
        settings_for=lambda _pid: RouterSettings(
            daily_budget_usd=None,
            local_only=False,
            worker_family=None,
            max_retries=0,
        ),
        clock=lambda: datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
    )

    resp = await router.complete(
        pid,
        "chat",
        [
            LLMMessage(role="system", content="Zone A", cache_control="ephemeral"),
            LLMMessage(role="user", content="Hello"),
        ],
        mode="create",
        task_id="task-cache-01",
    )

    # Anthropic fallback multipliers: cache_read=0.10x ($0.30/M), cache_write=1.25x ($3.75/M)
    # Actual = 0.1*3.0 + 0.5*0.30 + 0.2*3.75 + 0.05*15.0 = 0.30 + 0.15 + 0.75 + 0.75 = 1.95
    # Hypothetical uncached = 0.8*3.0 + 0.05*15.0 = 2.40 + 0.75 = 3.15
    # Savings = 3.15 - 1.95 = 1.20
    assert resp.cache_savings_usd == pytest.approx(1.20, abs=1e-9)

    with session_scope(db_session_factory) as session:
        rows = list(session.scalars(select(CostLedger).where(CostLedger.project_id == pid)).all())
        assert len(rows) == 1
        row = rows[0]
        assert row.tokens_in == 100_000
        assert row.tokens_cache_read == 500_000
        assert row.tokens_cache_write == 200_000
        assert row.tokens_out == 50_000
        assert row.estimated_cost_usd == pytest.approx(1.95, abs=1e-9)
        assert row.cache_savings_usd == pytest.approx(1.20, abs=1e-9)
        assert row.mode == "create"
        assert row.task_id == "task-cache-01"
