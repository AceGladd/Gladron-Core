"""Unit tests for OpenAI-compatible provider adapter and endpoint validation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Final

import httpx
import pytest

from app.core.errors import GladronError, ValidationFailure
from app.llm.providers.openai_compat import (
    PRESETS,
    OpenAICompatProvider,
    validate_endpoint,
)
from app.llm.types import (
    CompletionRequest,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMRateLimited,
    LLMTimeout,
    PrivacyBlocked,
)

DISTINCT_KEY: Final[str] = "secret-distinctive-test-key-openai-compat"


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


# ---------------------------------------------------------------------------
# Endpoint validation tests
# ---------------------------------------------------------------------------


def test_validate_endpoint_matrix() -> None:
    """Verify endpoint validation rules across schemes, loopback, remote, and SSRF targets."""
    # 1. https ok
    assert (
        validate_endpoint("https://api.openai.com/v1", confirmed_remote=True)
        == "https://api.openai.com/v1"
    )

    # 2. http://localhost:11434/v1 ok (canonical loopback does not require remote confirmation)
    assert (
        validate_endpoint("http://localhost:11434/v1", confirmed_remote=False)
        == "http://localhost:11434/v1"
    )
    assert (
        validate_endpoint("http://127.0.0.1:8000", confirmed_remote=False)
        == "http://127.0.0.1:8000"
    )
    assert (
        validate_endpoint("http://[::1]:8000", confirmed_remote=False)
        == "http://[::1]:8000"
    )

    # 3. http://example.com rejected (plain http only for loopback)
    with pytest.raises(ValidationFailure, match="plain http only for loopback"):
        validate_endpoint("http://example.com", confirmed_remote=False)
    with pytest.raises(ValidationFailure, match="plain http only for loopback"):
        validate_endpoint("http://example.com", confirmed_remote=True)

    # 4. https://example.com needs confirmation
    with pytest.raises(PrivacyBlocked, match="remote endpoint requires explicit confirmation"):
        validate_endpoint("https://example.com", confirmed_remote=False)
    assert (
        validate_endpoint("https://example.com", confirmed_remote=True)
        == "https://example.com"
    )

    # 5. metadata / link-local / non-canonical loopback IPs always rejected
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://169.254.169.254", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("https://169.254.169.254", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://0.0.0.0:11434", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("https://0.0.0.0", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("https://metadata.google.internal", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("https://[fd00:ec2::254]", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://127.0.0.2", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://0x7f.1", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://127.1", confirmed_remote=True)
    with pytest.raises(ValidationFailure):
        validate_endpoint("http://[::01]", confirmed_remote=True)

    # 6. credentials rejected
    with pytest.raises(ValidationFailure, match="credentials"):
        validate_endpoint("https://user:pass@api.openai.com/v1", confirmed_remote=True)
    with pytest.raises(ValidationFailure, match="credentials"):
        validate_endpoint("https://user@api.openai.com/v1", confirmed_remote=True)
    with pytest.raises(ValidationFailure, match="credentials"):
        validate_endpoint("http://:pass@localhost:11434/v1", confirmed_remote=False)

    # 7. query string and fragment rejected
    with pytest.raises(ValidationFailure, match="query"):
        validate_endpoint("https://api.openai.com/v1?model=gpt-4", confirmed_remote=True)
    with pytest.raises(ValidationFailure, match="fragment"):
        validate_endpoint("https://api.openai.com/v1#anchor", confirmed_remote=True)

    # 8. trailing slash trimmed
    assert (
        validate_endpoint("https://api.openai.com/v1/", confirmed_remote=True)
        == "https://api.openai.com/v1"
    )
    assert (
        validate_endpoint("http://localhost:11434/v1///", confirmed_remote=False)
        == "http://localhost:11434/v1"
    )

    # 9. forbidden port 8420 rejected on loopback
    with pytest.raises(ValidationFailure, match="forbidden"):
        validate_endpoint("http://localhost:8420", confirmed_remote=False)
    with pytest.raises(ValidationFailure, match="forbidden"):
        validate_endpoint("http://127.0.0.1:8420/v1", confirmed_remote=False)
    with pytest.raises(ValidationFailure, match="forbidden"):
        validate_endpoint("http://[::1]:8420", confirmed_remote=False)

    # 10. custom forbidden ports
    with pytest.raises(ValidationFailure, match="forbidden"):
        validate_endpoint("http://localhost:9000", confirmed_remote=False, forbidden_ports=(9000,))

    # 11. invalid scheme or empty url
    with pytest.raises(ValidationFailure, match="non-empty string"):
        validate_endpoint("", confirmed_remote=False)
    with pytest.raises(ValidationFailure, match="Scheme must be http or https"):
        validate_endpoint("ftp://localhost:11434", confirmed_remote=False)


def test_presets_pass_validation() -> None:
    """Verify that all default PRESETS conform to endpoint validation rules."""
    assert (
        validate_endpoint(PRESETS["openai"], confirmed_remote=True)
        == "https://api.openai.com/v1"
    )
    assert (
        validate_endpoint(PRESETS["groq"], confirmed_remote=True)
        == "https://api.groq.com/openai/v1"
    )
    assert (
        validate_endpoint(PRESETS["ollama"], confirmed_remote=False)
        == "http://localhost:11434/v1"
    )
    assert (
        validate_endpoint(PRESETS["lmstudio"], confirmed_remote=False)
        == "http://localhost:1234/v1"
    )


# ---------------------------------------------------------------------------
# Provider client tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_list_models_including_malformed_entries() -> None:
    """Verify GET /models extracts valid model identifiers and discards malformed entries."""
    mock_payload = {
        "object": "list",
        "data": [
            {"id": "gpt-4o", "object": "model"},
            {"id": "gpt-4o-mini", "object": "model"},
            {"name": "missing-id"},
            "invalid-string-entry",
            None,
            {"id": "   "},
            {"id": "groq-llama-3"},
        ],
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = OpenAICompatProvider(
        name="test-cloud",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: DISTINCT_KEY,
        confirmed_remote=True,
        transport=transport,
    )

    models = await provider.list_models()
    assert len(models) == 3
    assert models[0].id == "gpt-4o"
    assert models[0].provider == "test-cloud"
    assert models[1].id == "gpt-4o-mini"
    assert models[2].id == "groq-llama-3"

    assert len(transport.calls) == 1
    assert transport.calls[0].method == "GET"
    assert str(transport.calls[0].url) == "https://api.openai.com/v1/models"


@pytest.mark.anyio
async def test_chat_success_with_usage_and_exact_url() -> None:
    """Verify successful chat completion with token accounting and exact request path."""
    mock_payload = {
        "id": "chatcmpl-mock-999",
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Processed successfully."},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 55,
            "completion_tokens": 12,
            "total_tokens": 67,
        },
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = OpenAICompatProvider(
        name="openai",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: DISTINCT_KEY,
        confirmed_remote=True,
        transport=transport,
    )

    req = CompletionRequest(
        model="gpt-4o",
        messages=[LLMMessage(role="user", content="Hello test")],
        temperature=0.7,
        max_tokens=300,
    )

    res = await provider.complete(req)

    assert res.text == "Processed successfully."
    assert res.usage.tokens_in == 55
    assert res.usage.tokens_out == 12
    assert res.model == "gpt-4o"
    assert res.provider == "openai"
    assert res.finish_reason == "stop"
    assert res.raw_id == "chatcmpl-mock-999"

    assert len(transport.calls) == 1
    req_http = transport.calls[0]
    assert req_http.method == "POST"
    # Exact request URL check
    assert str(req_http.url) == "https://api.openai.com/v1/chat/completions"

    sent_body = json.loads(req_http.content.decode("utf-8"))
    assert sent_body["model"] == "gpt-4o"
    assert sent_body["temperature"] == 0.7
    assert sent_body["max_tokens"] == 300
    assert sent_body["messages"] == [{"role": "user", "content": "Hello test"}]


@pytest.mark.anyio
async def test_json_mode_synthetic_system_prompt() -> None:
    """When json_schema is given without existing system prompt, prepend synthetic instruction."""
    mock_payload = {
        "id": "chatcmpl-json-1",
        "choices": [
            {
                "message": {"role": "assistant", "content": '{"result": "ok"}'},
                "finish_reason": "stop",
            }
        ],
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = OpenAICompatProvider(
        name="ollama",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        transport=transport,
    )

    req = CompletionRequest(
        model="llama3",
        messages=[LLMMessage(role="user", content="Extract summary")],
        json_schema={"type": "object", "properties": {"result": {"type": "string"}}},
    )

    res = await provider.complete(req)
    assert res.text == '{"result": "ok"}'
    # Usage defaults to zeros when missing from payload
    assert res.usage.tokens_in == 0
    assert res.usage.tokens_out == 0

    sent_body = json.loads(transport.calls[0].content.decode("utf-8"))
    assert sent_body["response_format"] == {"type": "json_object"}
    msgs = sent_body["messages"]
    assert len(msgs) == 2
    assert msgs[0] == {"role": "system", "content": "Respond with valid JSON only."}
    assert msgs[1] == {"role": "user", "content": "Extract summary"}


@pytest.mark.anyio
async def test_json_mode_existing_system_prompt() -> None:
    """When json_schema is given with existing system prompt, append JSON hint to it."""
    mock_payload = {
        "id": "chatcmpl-json-2",
        "choices": [
            {
                "message": {"role": "assistant", "content": '{"status": 200}'},
                "finish_reason": "stop",
            }
        ],
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = OpenAICompatProvider(
        name="ollama",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        transport=transport,
    )

    req = CompletionRequest(
        model="llama3",
        messages=[
            LLMMessage(role="system", content="You are a strict parser."),
            LLMMessage(role="user", content="Process data"),
        ],
        json_schema={"type": "object"},
    )

    await provider.complete(req)

    sent_body = json.loads(transport.calls[0].content.decode("utf-8"))
    assert sent_body["response_format"] == {"type": "json_object"}
    msgs = sent_body["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert "You are a strict parser." in msgs[0]["content"]
    assert "Respond with valid JSON only." in msgs[0]["content"]
    assert msgs[1] == {"role": "user", "content": "Process data"}


@pytest.mark.anyio
async def test_non_json_mode_does_not_modify_messages() -> None:
    """Without json_schema, response_format is omitted and messages are unchanged."""
    mock_payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "plain answer"},
                "finish_reason": "stop",
            }
        ]
    }
    transport = MockAsyncTransport(json_body=mock_payload)
    provider = OpenAICompatProvider(
        name="ollama",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        transport=transport,
    )

    req = CompletionRequest(
        model="llama3",
        messages=[LLMMessage(role="user", content="Normal query")],
        json_schema=None,
    )

    await provider.complete(req)

    sent_body = json.loads(transport.calls[0].content.decode("utf-8"))
    assert "response_format" not in sent_body
    assert sent_body["messages"] == [{"role": "user", "content": "Normal query"}]


@pytest.mark.anyio
async def test_configurable_max_tokens_parameter_name() -> None:
    """Verify max_tokens vs max_completion_tokens payload key switch."""
    mock_payload = {
        "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]
    }

    # 1. Standard max_tokens
    transport1 = MockAsyncTransport(json_body=mock_payload)
    prov1 = OpenAICompatProvider(
        name="p1",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        max_tokens_param="max_tokens",
        transport=transport1,
    )
    await prov1.complete(
        CompletionRequest(
            model="m",
            messages=[LLMMessage(role="user", content="hi")],
            max_tokens=450,
        )
    )
    body1 = json.loads(transport1.calls[0].content.decode("utf-8"))
    assert body1["max_tokens"] == 450
    assert "max_completion_tokens" not in body1

    # 2. Configured max_completion_tokens (e.g. for o1/o3 reasoning models)
    transport2 = MockAsyncTransport(json_body=mock_payload)
    prov2 = OpenAICompatProvider(
        name="p2",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        max_tokens_param="max_completion_tokens",
        transport=transport2,
    )
    await prov2.complete(
        CompletionRequest(
            model="m",
            messages=[LLMMessage(role="user", content="hi")],
            max_tokens=780,
        )
    )
    body2 = json.loads(transport2.calls[0].content.decode("utf-8"))
    assert body2["max_completion_tokens"] == 780
    assert "max_tokens" not in body2


@pytest.mark.anyio
async def test_keyless_ollama_sends_no_authorization_header() -> None:
    """Verify keyless instances (e.g. Ollama/LM Studio) send no Authorization header."""
    mock_payload = {
        "choices": [{"message": {"role": "assistant", "content": "local"}, "finish_reason": "stop"}]
    }

    # Keyless Ollama
    transport_keyless = MockAsyncTransport(json_body=mock_payload)
    ollama_provider = OpenAICompatProvider(
        name="ollama",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        transport=transport_keyless,
    )
    await ollama_provider.complete(
        CompletionRequest(model="llama3", messages=[LLMMessage(role="user", content="local query")])
    )
    headers = transport_keyless.calls[0].headers
    assert "authorization" not in headers

    # Cloud provider with key
    transport_cloud = MockAsyncTransport(json_body=mock_payload)
    cloud_provider = OpenAICompatProvider(
        name="openai",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: DISTINCT_KEY,
        keyless=False,
        confirmed_remote=True,
        transport=transport_cloud,
    )
    await cloud_provider.complete(
        CompletionRequest(model="gpt-4o", messages=[LLMMessage(role="user", content="cloud query")])
    )
    cloud_headers = transport_cloud.calls[0].headers
    assert cloud_headers.get("authorization") == f"Bearer {DISTINCT_KEY}"


@pytest.mark.anyio
async def test_error_mapping_flows_through() -> None:
    """Verify that HTTP status codes map to typed GladronError subclasses."""
    req = CompletionRequest(model="m", messages=[LLMMessage(role="user", content="err")])

    # 401 Unauthorized -> LLMAuthError
    t401 = MockAsyncTransport(status_code=401, json_body={"error": {"message": "Invalid API key"}})
    p401 = OpenAICompatProvider(
        name="p",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: "key",
        confirmed_remote=True,
        transport=t401,
    )
    with pytest.raises(LLMAuthError):
        await p401.complete(req)

    # 429 Rate limited -> LLMRateLimited
    t429 = MockAsyncTransport(status_code=429, json_body={"error": {"message": "Quota exceeded"}})
    p429 = OpenAICompatProvider(
        name="p",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: "key",
        confirmed_remote=True,
        transport=t429,
    )
    with pytest.raises(LLMRateLimited):
        await p429.complete(req)

    # 500 Down -> LLMProviderDown
    t500 = MockAsyncTransport(status_code=500, json_body={"error": "server malfunction"})
    p500 = OpenAICompatProvider(
        name="p",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: "key",
        confirmed_remote=True,
        transport=t500,
    )
    with pytest.raises(LLMProviderDown):
        await p500.complete(req)

    # 400 Bad request -> LLMBadRequest
    t400 = MockAsyncTransport(status_code=400, json_body={"error": "invalid model"})
    p400 = OpenAICompatProvider(
        name="p",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: "key",
        confirmed_remote=True,
        transport=t400,
    )
    with pytest.raises(LLMBadRequest):
        await p400.complete(req)

    # 408 Timeout -> LLMTimeout
    t408 = MockAsyncTransport(status_code=408, json_body={"error": "gateway timeout"})
    p408 = OpenAICompatProvider(
        name="p",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: "key",
        confirmed_remote=True,
        transport=t408,
    )
    with pytest.raises(LLMTimeout):
        await p408.complete(req)


@pytest.mark.anyio
async def test_empty_completion_error() -> None:
    """Verify that null, empty, or whitespace-only choices raise LLMBadRequest('empty completion')."""
    req = CompletionRequest(model="m", messages=[LLMMessage(role="user", content="hi")])

    for empty_val in ("", None, "   "):
        transport = MockAsyncTransport(
            json_body={"choices": [{"message": {"role": "assistant", "content": empty_val}}]}
        )
        provider = OpenAICompatProvider(
            name="ollama",
            base_url="http://localhost:11434/v1",
            key_getter=lambda: None,
            keyless=True,
            transport=transport,
        )
        with pytest.raises(LLMBadRequest, match="empty completion"):
            await provider.complete(req)

    # Empty choices array
    transport_empty_choices = MockAsyncTransport(json_body={"choices": []})
    provider2 = OpenAICompatProvider(
        name="ollama",
        base_url="http://localhost:11434/v1",
        key_getter=lambda: None,
        keyless=True,
        transport=transport_empty_choices,
    )
    with pytest.raises(LLMBadRequest, match="missing choices"):
        await provider2.complete(req)


@pytest.mark.anyio
async def test_no_redirect_following() -> None:
    """Verify HTTP redirect responses (301/302) are rejected with LLMBadRequest."""
    transport = MockAsyncTransport(
        status_code=301,
        headers={"location": "https://evil.example.com/steal"},
        text_body="Moved Permanently",
    )
    provider = OpenAICompatProvider(
        name="openai",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: DISTINCT_KEY,
        confirmed_remote=True,
        transport=transport,
    )
    with pytest.raises(LLMBadRequest, match="redirect"):
        await provider.complete(
            CompletionRequest(model="m", messages=[LLMMessage(role="user", content="hi")])
        )


def test_key_never_appears_in_repr_or_errors() -> None:
    """Verify that the API key does not leak into repr or error outputs."""
    provider = OpenAICompatProvider(
        name="openai",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: DISTINCT_KEY,
        confirmed_remote=True,
    )

    rep = repr(provider)
    assert DISTINCT_KEY not in rep
    assert "OpenAICompatProvider" in rep
    assert "https://api.openai.com/v1" in rep


@pytest.mark.anyio
async def test_key_redaction_in_error_message() -> None:
    """Verify that if the upstream API echoes the key in an error, it gets redacted."""
    leaking_response = {
        "error": {
            "message": f"Authentication failed for credential {DISTINCT_KEY} on project",
            "type": "invalid_request_error",
        }
    }
    transport = MockAsyncTransport(status_code=401, json_body=leaking_response)
    provider = OpenAICompatProvider(
        name="openai",
        base_url="https://api.openai.com/v1",
        key_getter=lambda: DISTINCT_KEY,
        confirmed_remote=True,
        transport=transport,
    )

    with pytest.raises(GladronError) as exc_info:
        await provider.complete(
            CompletionRequest(model="gpt-4", messages=[LLMMessage(role="user", content="test")])
        )

    err_str = str(exc_info.value)
    err_rep = repr(exc_info.value)
    assert DISTINCT_KEY not in err_str
    assert DISTINCT_KEY not in err_rep
    assert "[REDACTED]" in err_str or "REDACTED" in err_str
