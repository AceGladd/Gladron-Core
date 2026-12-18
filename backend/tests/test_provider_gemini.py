"""Unit and integration tests for Google Gemini provider adapter."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Final

import httpx
import pytest

from app.core.errors import GladronError
from app.llm.providers.gemini import GeminiProvider
from app.llm.types import (
    CompletionRequest,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMRateLimited,
)

DISTINCT_KEY: Final[str] = "secret-distinctive-test-key-gemini-999"


class MockAsyncTransport(httpx.AsyncBaseTransport):
    """Async transport simulator capturing calls and providing canned HTTP responses."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        json_body: object = None,
        text_body: str | None = None,
    ) -> None:
        self.calls: list[httpx.Request] = []
        self.status_code = status_code
        self.headers = dict(headers) if headers else {"content-type": "application/json"}
        self.json_body = json_body if json_body is not None else {}
        self.text_body = text_body

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.text_body is not None:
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
async def test_model_list_filtering_and_id_extraction() -> None:
    """Verify list_models filters by generateContent, strips 'models/', and extracts context window."""
    mock_payload = {
        "models": [
            {
                "name": "models/gemini-2.5-flash",
                "inputTokenLimit": 1048576,
                "outputTokenLimit": 65536,
                "supportedGenerationMethods": ["generateContent", "countTokens"],
            },
            {
                "name": "models/text-embedding-004",
                "inputTokenLimit": 2048,
                "supportedGenerationMethods": ["embedContent"],
            },
            {
                "name": "models/gemini-1.5-pro",
                "inputTokenLimit": 2097152,
                "supportedGenerationMethods": ["generateContent"],
            },
            {
                "name": "models/malformed-no-methods",
            },
            "not-a-dict",
            None,
        ]
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    models = await provider.list_models()

    assert len(models) == 2
    assert models[0].id == "gemini-2.5-flash"
    assert models[0].provider == "gemini"
    assert models[0].context_window == 1048576

    assert models[1].id == "gemini-1.5-pro"
    assert models[1].provider == "gemini"
    assert models[1].context_window == 2097152

    assert len(transport.calls) == 1
    assert transport.calls[0].method == "GET"
    assert str(transport.calls[0].url) == "https://generativelanguage.googleapis.com/v1beta/models"


@pytest.mark.anyio
async def test_request_body_mapping_roles_and_system() -> None:
    """Verify system messages map to systemInstruction, assistant to model, and consecutive roles merge."""
    mock_payload = {
        "candidates": [
            {
                "content": {"parts": [{"text": "Gemini response text."}]},
                "finishReason": "STOP",
            }
        ]
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    req = CompletionRequest(
        model="gemini-2.5-flash",
        messages=[
            LLMMessage(role="system", content="System instruction part 1."),
            LLMMessage(role="system", content="System instruction part 2."),
            LLMMessage(role="user", content="User message 1a."),
            LLMMessage(role="user", content="User message 1b."),
            LLMMessage(role="assistant", content="Assistant reply 1a."),
            LLMMessage(role="assistant", content="Assistant reply 1b."),
            LLMMessage(role="user", content="User follow up."),
        ],
        temperature=0.4,
        max_tokens=2048,
    )

    res = await provider.complete(req)
    assert res.text == "Gemini response text."

    assert len(transport.calls) == 1
    body = json.loads(transport.calls[0].content.decode("utf-8"))

    # System instruction concatenated
    assert body["systemInstruction"] == {
        "parts": [{"text": "System instruction part 1.\nSystem instruction part 2."}]
    }

    # Contents: 3 turns (user merged, model merged, user follow-up)
    contents = body["contents"]
    assert len(contents) == 3
    assert contents[0] == {
        "role": "user",
        "parts": [{"text": "User message 1a.\nUser message 1b."}],
    }
    assert contents[1] == {
        "role": "model",
        "parts": [{"text": "Assistant reply 1a.\nAssistant reply 1b."}],
    }
    assert contents[2] == {
        "role": "user",
        "parts": [{"text": "User follow up."}],
    }


@pytest.mark.anyio
async def test_omits_system_instruction_when_no_system_messages() -> None:
    """Verify systemInstruction key is omitted when request contains no system messages."""
    mock_payload = {
        "candidates": [
            {
                "content": {"parts": [{"text": "Response."}]},
                "finishReason": "STOP",
            }
        ]
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    req = CompletionRequest(
        model="gemini-2.5-flash",
        messages=[LLMMessage(role="user", content="Hello without system message")],
    )

    await provider.complete(req)

    body = json.loads(transport.calls[0].content.decode("utf-8"))
    assert "systemInstruction" not in body
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "Hello without system message"}]}
    ]


@pytest.mark.anyio
async def test_json_mime_type_set_without_sending_schema() -> None:
    """Verify responseMimeType='application/json' is set without sending the raw schema."""
    mock_payload = {
        "candidates": [
            {
                "content": {"parts": [{"text": '{"result": 123}'}]},
                "finishReason": "STOP",
            }
        ]
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    # 1. With json_schema
    req_json = CompletionRequest(
        model="gemini-2.5-flash",
        messages=[LLMMessage(role="user", content="Output json")],
        json_schema={"type": "object", "properties": {"result": {"type": "integer"}}},
    )
    await provider.complete(req_json)
    body1 = json.loads(transport.calls[0].content.decode("utf-8"))
    gen_config1 = body1["generationConfig"]
    assert gen_config1["responseMimeType"] == "application/json"
    assert "responseSchema" not in gen_config1
    assert "schema" not in gen_config1

    # 2. Without json_schema
    transport.calls.clear()
    req_plain = CompletionRequest(
        model="gemini-2.5-flash",
        messages=[LLMMessage(role="user", content="Plain text")],
        json_schema=None,
    )
    await provider.complete(req_plain)
    body2 = json.loads(transport.calls[0].content.decode("utf-8"))
    gen_config2 = body2["generationConfig"]
    assert "responseMimeType" not in gen_config2


@pytest.mark.anyio
async def test_header_based_auth_and_exact_generate_content_path() -> None:
    """Verify auth uses x-goog-api-key header (no key in URL query) and path ends in :generateContent."""
    mock_payload = {
        "candidates": [
            {
                "content": {"parts": [{"text": "Auth checked."}]},
                "finishReason": "STOP",
            }
        ]
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    req = CompletionRequest(
        model="gemini-2.5-flash",
        messages=[LLMMessage(role="user", content="Test auth")],
    )

    await provider.complete(req)

    req_http = transport.calls[0]
    # Header-based auth
    assert req_http.headers.get("x-goog-api-key") == DISTINCT_KEY
    # No key parameter in query string or URL
    assert "key=" not in req_http.url.query.decode("utf-8")
    assert DISTINCT_KEY not in str(req_http.url)
    # Path uses :generateContent
    assert str(req_http.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"


@pytest.mark.anyio
async def test_invalid_model_id_rejected_before_any_request() -> None:
    """Verify invalid model IDs are rejected via LLMBadRequest before dispatching HTTP calls."""
    transport = MockAsyncTransport()
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    invalid_ids = [
        "../escape/path",
        "invalid$model",
        "model with spaces",
        "a" * 101,  # exceeds 100 char limit
        "model/with/slashes",
    ]

    for bad_id in invalid_ids:
        # Note: CompletionRequest validates model string, so we construct valid request object
        req = CompletionRequest(
            model=bad_id,
            messages=[LLMMessage(role="user", content="test")],
        )
        with pytest.raises(LLMBadRequest, match="Invalid model ID"):
            await provider.complete(req)

    # Zero HTTP requests should have been made
    assert len(transport.calls) == 0


@pytest.mark.anyio
async def test_multi_part_text_concatenation() -> None:
    """Verify all text parts in the first candidate are concatenated in order."""
    mock_payload = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "Hello, "},
                        {"text": "this is a "},
                        {"text": "multi-part response."},
                    ]
                },
                "finishReason": "STOP",
            }
        ]
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    res = await provider.complete(
        CompletionRequest(model="gemini-2.5-flash", messages=[LLMMessage(role="user", content="hi")])
    )
    assert res.text == "Hello, this is a multi-part response."


@pytest.mark.anyio
async def test_blocked_response_error_handling() -> None:
    """Verify blocked completions (e.g. SAFETY, RECITATION) and empty responses raise LLMBadRequest."""
    req = CompletionRequest(model="gemini-2.5-flash", messages=[LLMMessage(role="user", content="hi")])

    # 1. SAFETY finish reason
    t_safety = MockAsyncTransport(
        json_body={"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]}
    )
    p_safety = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t_safety)
    with pytest.raises(LLMBadRequest, match="blocked or empty completion: SAFETY"):
        await p_safety.complete(req)

    # 2. RECITATION finish reason
    t_recit = MockAsyncTransport(
        json_body={"candidates": [{"finishReason": "RECITATION", "content": {"parts": []}}]}
    )
    p_recit = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t_recit)
    with pytest.raises(LLMBadRequest, match="blocked or empty completion: RECITATION"):
        await p_recit.complete(req)

    # 3. Empty candidates with promptFeedback blockReason
    t_pf = MockAsyncTransport(
        json_body={"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}}
    )
    p_pf = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t_pf)
    with pytest.raises(LLMBadRequest, match="blocked or empty completion: SAFETY"):
        await p_pf.complete(req)

    # 4. Empty candidates without feedback
    t_empty = MockAsyncTransport(json_body={"candidates": []})
    p_empty = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t_empty)
    with pytest.raises(LLMBadRequest, match="blocked or empty completion: NO_CANDIDATES"):
        await p_empty.complete(req)

    # 5. Empty text parts
    t_empty_text = MockAsyncTransport(
        json_body={"candidates": [{"content": {"parts": [{"text": "   "}]}, "finishReason": "STOP"}]}
    )
    p_empty_text = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t_empty_text)
    with pytest.raises(LLMBadRequest, match="blocked or empty completion: STOP"):
        await p_empty_text.complete(req)


@pytest.mark.anyio
async def test_usage_mapping_and_missing_usage_zeros() -> None:
    """Verify promptTokenCount and candidatesTokenCount map to Usage; defaults to zeros when missing."""
    req = CompletionRequest(model="gemini-2.5-flash", messages=[LLMMessage(role="user", content="hi")])

    # 1. Present usageMetadata
    payload_usage = {
        "candidates": [{"content": {"parts": [{"text": "Answer"}]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": 85,
            "candidatesTokenCount": 24,
            "totalTokenCount": 109,
        },
    }
    t1 = MockAsyncTransport(json_body=payload_usage)
    p1 = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t1)
    res1 = await p1.complete(req)
    assert res1.usage.tokens_in == 85
    assert res1.usage.tokens_out == 24

    # 2. Missing usageMetadata
    payload_no_usage = {
        "candidates": [{"content": {"parts": [{"text": "Answer"}]}, "finishReason": "STOP"}]
    }
    t2 = MockAsyncTransport(json_body=payload_no_usage)
    p2 = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t2)
    res2 = await p2.complete(req)
    assert res2.usage.tokens_in == 0
    assert res2.usage.tokens_out == 0


@pytest.mark.anyio
async def test_error_mapping_429_with_retry_after() -> None:
    """Verify HTTP 429 parses Retry-After and maps to LLMRateLimited with retry_after_s."""
    req = CompletionRequest(model="gemini-2.5-flash", messages=[LLMMessage(role="user", content="hi")])
    transport = MockAsyncTransport(
        status_code=429,
        headers={"retry-after": "45", "content-type": "application/json"},
        json_body={"error": {"message": "Resource has been exhausted (e.g. check quota)."}},
    )
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    with pytest.raises(LLMRateLimited) as exc_info:
        await provider.complete(req)

    assert exc_info.value.retry_after_s == 45.0


@pytest.mark.anyio
async def test_error_mapping_auth_and_server_errors() -> None:
    """Verify 401/403 and 500 error mappings."""
    req = CompletionRequest(model="gemini-2.5-flash", messages=[LLMMessage(role="user", content="hi")])

    # 401
    t401 = MockAsyncTransport(status_code=401, json_body={"error": {"message": "API key invalid"}})
    p401 = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t401)
    with pytest.raises(LLMAuthError):
        await p401.complete(req)

    # 500
    t500 = MockAsyncTransport(status_code=500, json_body={"error": {"message": "Backend failure"}})
    p500 = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=t500)
    with pytest.raises(LLMProviderDown):
        await p500.complete(req)


def test_key_never_appears_in_repr_or_errors() -> None:
    """Verify API key is excluded from repr output."""
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY)
    rep = repr(provider)
    assert DISTINCT_KEY not in rep
    assert "GeminiProvider" in rep
    assert provider.name == "gemini"


@pytest.mark.anyio
async def test_key_redacted_in_exception_messages() -> None:
    """Verify API key leaking into upstream error bodies is sanitized."""
    leaking_response = {
        "error": {
            "message": f"Credential error with key {DISTINCT_KEY} on service",
        }
    }
    transport = MockAsyncTransport(status_code=400, json_body=leaking_response)
    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=transport)

    with pytest.raises(GladronError) as exc_info:
        await provider.complete(
            CompletionRequest(
                model="gemini-2.5-flash",
                messages=[LLMMessage(role="user", content="test")],
            )
        )

    err_str = str(exc_info.value)
    err_rep = repr(exc_info.value)
    assert DISTINCT_KEY not in err_str
    assert DISTINCT_KEY not in err_rep
    assert "[REDACTED]" in err_str or "REDACTED" in err_str


@pytest.mark.anyio
async def test_complete_falls_back_when_legacy_model_no_longer_available() -> None:
    """When Google returns 404 'no longer available' for a legacy ID, discover and retry."""
    calls: list[str] = []

    class _FallbackTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            calls.append(f"{request.method} {request.url.path}")
            if request.method == "GET" and request.url.path.endswith("/models"):
                models_body = {
                    "models": [
                        {
                            "name": "models/gemini-2.5-pro",
                            "supportedGenerationMethods": ["generateContent"],
                            "inputTokenLimit": 1048576,
                        },
                        {
                            "name": "models/gemini-flash-latest",
                            "supportedGenerationMethods": ["generateContent"],
                            "inputTokenLimit": 1048576,
                        },
                    ]
                }
                return httpx.Response(status_code=200, json=models_body, request=request)
            if "gemini-2.5-pro" in request.url.path:
                body = {
                    "error": {
                        "message": "This model models/gemini-2.5-pro is no longer available to new users.",
                    }
                }
                return httpx.Response(status_code=404, json=body, request=request)
            ok_body = {
                "candidates": [
                    {
                        "content": {"parts": [{"text": "OK"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1},
            }
            return httpx.Response(status_code=200, json=ok_body, request=request)

    provider = GeminiProvider(key_getter=lambda: DISTINCT_KEY, transport=_FallbackTransport())
    res = await provider.complete(
        CompletionRequest(
            model="gemini-2.5-pro",
            messages=[LLMMessage(role="user", content="Reply with OK")],
            max_tokens=5,
        )
    )
    assert res.text == "OK"
    assert len(calls) == 3
    assert "gemini-2.5-pro:generateContent" in calls[0]
    assert calls[1].startswith("GET ") and calls[1].endswith("/models")
    assert "gemini-flash-latest:generateContent" in calls[2]
