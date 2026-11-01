"""Unit and integration tests for Anthropic provider adapter."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Final

import httpx
import pytest

from app.core.errors import GladronError, ValidationFailure
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.types import (
    CompletionRequest,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMRateLimited,
)

DISTINCT_KEY: Final[str] = "secret-distinctive-test-key-anthropic-456"
CLAUDE_MODEL: Final[str] = "claude-3-5-sonnet-20241022"


class MockAsyncTransport(httpx.AsyncBaseTransport):
    """Async transport simulator capturing calls and providing canned HTTP responses."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        json_body: object = None,
        text_body: str | None = None,
        pages: list[dict[str, object]] | None = None,
    ) -> None:
        self.calls: list[httpx.Request] = []
        self.status_code = status_code
        self.headers = dict(headers) if headers else {"content-type": "application/json"}
        self.json_body = json_body if json_body is not None else {}
        self.text_body = text_body
        self.pages = list(pages) if pages is not None else []
        self._page_idx = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)

        if self.pages:
            body = self.pages[self._page_idx]
            if self._page_idx < len(self.pages) - 1:
                self._page_idx += 1
            content = json.dumps(body).encode("utf-8")
        elif self.text_body is not None:
            content = self.text_body.encode("utf-8")
        else:
            content = json.dumps(self.json_body).encode("utf-8")

        return httpx.Response(
            status_code=self.status_code,
            headers=self.headers,
            content=content,
            request=request,
        )


@pytest.mark.anyio
async def test_model_pagination_two_pages() -> None:
    """Verify list_models traverses cursor pagination across multiple pages."""
    p1 = {
        "data": [{"id": "claude-3-5-sonnet-20241022"}],
        "has_more": True,
        "last_id": "claude-3-5-sonnet-20241022",
    }
    p2 = {
        "data": [{"id": "claude-3-haiku-20240307"}],
        "has_more": False,
        "last_id": "claude-3-haiku-20240307",
    }
    transport = MockAsyncTransport(pages=[p1, p2])
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    models = await provider.list_models()
    assert len(models) == 2
    assert models[0].id == "claude-3-5-sonnet-20241022"
    assert models[1].id == "claude-3-haiku-20240307"

    assert len(transport.calls) == 2
    assert str(transport.calls[0].url) == "https://api.anthropic.com/v1/models"
    assert str(transport.calls[1].url) == "https://api.anthropic.com/v1/models?after_id=claude-3-5-sonnet-20241022"


@pytest.mark.anyio
async def test_model_pagination_stop_on_has_more_false() -> None:
    """Verify list_models stops after one page when has_more is False."""
    p1 = {
        "data": [{"id": "claude-2.1"}],
        "has_more": False,
        "last_id": "claude-2.1",
    }
    transport = MockAsyncTransport(pages=[p1])
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    models = await provider.list_models()
    assert len(models) == 1
    assert models[0].id == "claude-2.1"
    assert len(transport.calls) == 1


@pytest.mark.anyio
async def test_model_pagination_hard_stop_at_5_pages() -> None:
    """Verify list_models enforces the 5-page ceiling even if has_more remains True."""
    infinite_page = {
        "data": [{"id": "claude-model-x"}],
        "has_more": True,
        "last_id": "cursor-x",
    }
    transport = MockAsyncTransport(json_body=infinite_page)
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    models = await provider.list_models()
    assert len(models) == 5
    assert len(transport.calls) == 5


@pytest.mark.anyio
async def test_headers_and_version_override() -> None:
    """Verify x-api-key, anthropic-version, and custom version parameter."""
    transport = MockAsyncTransport(
        json_body={"content": [{"type": "text", "text": "Hi"}], "stop_reason": "end_turn"}
    )
    # Default version
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)
    await provider.complete(
        CompletionRequest(model=CLAUDE_MODEL, messages=[LLMMessage(role="user", content="Hi")])
    )
    headers = transport.calls[0].headers
    assert headers.get("x-api-key") == DISTINCT_KEY
    assert headers.get("anthropic-version") == "2023-06-01"

    # Custom version override
    transport2 = MockAsyncTransport(
        json_body={"content": [{"type": "text", "text": "Hi"}], "stop_reason": "end_turn"}
    )
    provider2 = AnthropicProvider(
        key_getter=lambda: DISTINCT_KEY,
        version="2024-05-01",
        transport=transport2,
    )
    await provider2.complete(
        CompletionRequest(model=CLAUDE_MODEL, messages=[LLMMessage(role="user", content="Hi")])
    )
    assert transport2.calls[0].headers.get("anthropic-version") == "2024-05-01"


@pytest.mark.anyio
async def test_body_mapping_and_role_merging() -> None:
    """Verify consecutive same-role turns merge into single turns with newlines."""
    transport = MockAsyncTransport(
        json_body={"content": [{"type": "text", "text": "Merged reply"}], "stop_reason": "end_turn"}
    )
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    req = CompletionRequest(
        model="claude-3-5-sonnet-20241022",
        messages=[
            LLMMessage(role="user", content="First question"),
            LLMMessage(role="user", content="Second question"),
            LLMMessage(role="assistant", content="First answer"),
            LLMMessage(role="assistant", content="Second answer"),
            LLMMessage(role="user", content="Third question"),
        ],
        temperature=0.3,
        max_tokens=1500,
    )

    await provider.complete(req)

    body = json.loads(transport.calls[0].content.decode("utf-8"))
    assert body["model"] == "claude-3-5-sonnet-20241022"
    assert body["temperature"] == 0.3
    assert body["max_tokens"] == 1500

    msgs = body["messages"]
    assert len(msgs) == 3
    assert msgs[0] == {"role": "user", "content": "First question\nSecond question"}
    assert msgs[1] == {"role": "assistant", "content": "First answer\nSecond answer"}
    assert msgs[2] == {"role": "user", "content": "Third question"}


@pytest.mark.anyio
async def test_system_concatenation_and_omission() -> None:
    """Verify system messages are concatenated into 'system' and omitted when absent."""
    transport = MockAsyncTransport(
        json_body={"content": [{"type": "text", "text": "Ok"}], "stop_reason": "end_turn"}
    )
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    # 1. Multiple system messages
    req_sys = CompletionRequest(
        model="claude-3-5-sonnet-20241022",
        messages=[
            LLMMessage(role="system", content="Instruction A"),
            LLMMessage(role="system", content="Instruction B"),
            LLMMessage(role="user", content="Prompt"),
        ],
    )
    await provider.complete(req_sys)
    body1 = json.loads(transport.calls[0].content.decode("utf-8"))
    assert body1["system"] == "Instruction A\nInstruction B"

    # 2. No system messages
    transport.calls.clear()
    req_nosys = CompletionRequest(
        model="claude-3-5-sonnet-20241022",
        messages=[LLMMessage(role="user", content="Prompt only")],
    )
    await provider.complete(req_nosys)
    body2 = json.loads(transport.calls[0].content.decode("utf-8"))
    assert "system" not in body2


@pytest.mark.anyio
async def test_json_hint_appended_once() -> None:
    """Verify JSON hint is appended to system text or created if no system message exists."""
    hint = "Respond with a single valid JSON value and nothing else."
    transport = MockAsyncTransport(
        json_body={"content": [{"type": "text", "text": '{"key": "val"}'}], "stop_reason": "end_turn"}
    )
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    # With existing system message
    req1 = CompletionRequest(
        model="claude-3-5-sonnet-20241022",
        messages=[
            LLMMessage(role="system", content="Base instruction."),
            LLMMessage(role="user", content="Do task"),
        ],
        json_schema={"type": "object"},
    )
    await provider.complete(req1)
    body1 = json.loads(transport.calls[0].content.decode("utf-8"))
    assert body1["system"] == f"Base instruction.\n{hint}"

    # Without existing system message
    transport.calls.clear()
    req2 = CompletionRequest(
        model="claude-3-5-sonnet-20241022",
        messages=[LLMMessage(role="user", content="Do task")],
        json_schema={"type": "object"},
    )
    await provider.complete(req2)
    body2 = json.loads(transport.calls[0].content.decode("utf-8"))
    assert body2["system"] == hint


@pytest.mark.anyio
async def test_non_text_blocks_ignored_and_text_concatenated() -> None:
    """Verify non-text blocks (thinking, tool_use) are ignored and text blocks concatenated."""
    mock_payload = {
        "id": "msg_01XYZ",
        "stop_reason": "end_turn",
        "content": [
            {"type": "thinking", "thinking": "Internal reasoning"},
            {"type": "text", "text": "Hello! "},
            {"type": "tool_use", "id": "call_1", "name": "calc"},
            {"type": "text", "text": "How can I help you?"},
        ],
        "usage": {"input_tokens": 15, "output_tokens": 12},
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    res = await provider.complete(
        CompletionRequest(model=CLAUDE_MODEL, messages=[LLMMessage(role="user", content="Hi")])
    )

    assert res.text == "Hello! How can I help you?"
    assert res.finish_reason == "end_turn"
    assert res.raw_id == "msg_01XYZ"
    assert res.usage.tokens_in == 15
    assert res.usage.tokens_out == 12


@pytest.mark.anyio
async def test_empty_text_error() -> None:
    """Verify responses with empty or non-text blocks raise LLMBadRequest('empty completion')."""
    req = CompletionRequest(model=CLAUDE_MODEL, messages=[LLMMessage(role="user", content="Hi")])

    # 1. Empty content list
    t1 = MockAsyncTransport(json_body={"content": []})
    p1 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t1)
    with pytest.raises(LLMBadRequest, match="empty completion"):
        await p1.complete(req)

    # 2. Only non-text blocks
    t2 = MockAsyncTransport(json_body={"content": [{"type": "tool_use", "id": "t"}]})
    p2 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t2)
    with pytest.raises(LLMBadRequest, match="empty completion"):
        await p2.complete(req)

    # 3. Whitespace-only text block
    t3 = MockAsyncTransport(json_body={"content": [{"type": "text", "text": "   "}]})
    p3 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t3)
    with pytest.raises(LLMBadRequest, match="empty completion"):
        await p3.complete(req)


@pytest.mark.anyio
async def test_usage_mapping_and_defaults() -> None:
    """Verify input_tokens and output_tokens map to Usage, defaulting to 0 when missing."""
    req = CompletionRequest(model=CLAUDE_MODEL, messages=[LLMMessage(role="user", content="Hi")])

    # Present usage
    t1 = MockAsyncTransport(
        json_body={
            "content": [{"type": "text", "text": "A"}],
            "usage": {"input_tokens": 42, "output_tokens": 19},
        }
    )
    p1 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t1)
    res1 = await p1.complete(req)
    assert res1.usage.tokens_in == 42
    assert res1.usage.tokens_out == 19

    # Missing usage
    t2 = MockAsyncTransport(json_body={"content": [{"type": "text", "text": "A"}]})
    p2 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t2)
    res2 = await p2.complete(req)
    assert res2.usage.tokens_in == 0
    assert res2.usage.tokens_out == 0


@pytest.mark.anyio
async def test_assistant_first_conversation_rejected() -> None:
    """Verify conversation starting with an assistant turn raises ValidationFailure."""
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY)

    req = CompletionRequest(
        model="claude-3-5-sonnet-20241022",
        messages=[
            LLMMessage(role="assistant", content="Assistant speaks first"),
            LLMMessage(role="user", content="User replies"),
        ],
    )
    with pytest.raises(ValidationFailure, match="must start with a user turn"):
        await provider.complete(req)


@pytest.mark.anyio
async def test_error_mapping_429_and_401() -> None:
    """Verify HTTP status 429 maps to LLMRateLimited and 401 to LLMAuthError."""
    req = CompletionRequest(model=CLAUDE_MODEL, messages=[LLMMessage(role="user", content="Hi")])

    # 429 with Retry-After
    t429 = MockAsyncTransport(
        status_code=429,
        headers={"retry-after": "30", "content-type": "application/json"},
        json_body={"error": {"message": "Rate limit exceeded"}},
    )
    p429 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t429)
    with pytest.raises(LLMRateLimited) as exc429:
        await p429.complete(req)
    assert exc429.value.retry_after_s == 30.0

    # 401 Unauthorized
    t401 = MockAsyncTransport(status_code=401, json_body={"error": {"message": "Invalid API key"}})
    p401 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t401)
    with pytest.raises(LLMAuthError):
        await p401.complete(req)

    # 500 Down
    t500 = MockAsyncTransport(status_code=500, json_body={"error": {"message": "Server error"}})
    p500 = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=t500)
    with pytest.raises(LLMProviderDown):
        await p500.complete(req)


def test_key_never_in_repr() -> None:
    """Verify API key is excluded from repr output."""
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY)
    rep = repr(provider)
    assert DISTINCT_KEY not in rep
    assert "AnthropicProvider" in rep
    assert provider.name == "anthropic"


@pytest.mark.anyio
async def test_key_redacted_in_errors() -> None:
    """Verify API key echoing in an upstream error is redacted."""
    leaking_payload = {
        "error": {
            "message": f"Authentication failed for key {DISTINCT_KEY}",
        }
    }
    transport = MockAsyncTransport(status_code=401, json_body=leaking_payload)
    provider = AnthropicProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    with pytest.raises(GladronError) as exc_info:
        await provider.complete(
            CompletionRequest(
                model=CLAUDE_MODEL,
                messages=[LLMMessage(role="user", content="hi")],
            )
        )

    err_str = str(exc_info.value)
    err_rep = repr(exc_info.value)
    assert DISTINCT_KEY not in err_str
    assert DISTINCT_KEY not in err_rep
    assert "[REDACTED]" in err_str or "REDACTED" in err_str
