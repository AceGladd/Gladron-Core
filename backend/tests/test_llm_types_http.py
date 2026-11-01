"""Unit and integration tests for LLM types, models, error hierarchy, and resilient HTTP client."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Final

import httpx
import pytest
from pydantic import ValidationError

from app.core.errors import GladronError
from app.llm.http import ProviderHttp
from app.llm.types import (
    PURPOSES,
    BudgetExceeded,
    CompletionRequest,
    CompletionResponse,
    LLMAuthError,
    LLMBadRequest,
    LLMMessage,
    LLMProviderDown,
    LLMRateLimited,
    LLMTimeout,
    ModelInfo,
    PrivacyBlocked,
    ProviderClient,
    Usage,
)

DISTINCT_KEY: Final[str] = "secret-distinctive-test-key-9876543210"


class MockAsyncTransport(httpx.AsyncBaseTransport):
    """Configurable mock transport tracking calls and returning canned responses or exceptions."""

    def __init__(
        self,
        handler: MockAsyncTransport | None = None,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        json_body: object = None,
        text_body: str | None = None,
        exception: Exception | None = None,
    ) -> None:
        self.calls: list[httpx.Request] = []
        self.status_code = status_code
        self.headers = dict(headers) if headers else {"content-type": "application/json"}
        self.json_body = json_body if json_body is not None else {}
        self.text_body = text_body
        self.exception = exception

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.exception is not None:
            raise self.exception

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
# 1. Model and Type Validations
# ---------------------------------------------------------------------------


def test_llm_message_validation() -> None:
    """Verify LLMMessage validates role and rejects empty/whitespace content."""
    # Valid messages
    msg1 = LLMMessage(role="system", content="You are a helpful assistant")
    assert msg1.role == "system"
    assert msg1.content == "You are a helpful assistant"

    msg2 = LLMMessage(role="user", content="Hello world")
    assert msg2.role == "user"

    msg3 = LLMMessage(role="assistant", content="Hi there")
    assert msg3.role == "assistant"

    # Empty content rejected
    with pytest.raises(ValidationError):
        LLMMessage(role="user", content="")

    # Whitespace-only content rejected
    with pytest.raises(ValidationError):
        LLMMessage(role="user", content="   \n\t  ")


def test_completion_request_temperature_and_token_bounds() -> None:
    """Verify CompletionRequest bounds temperature (0..2) and max_tokens (1..200000)."""
    valid_msg = [LLMMessage(role="user", content="Test")]

    # Defaults
    req = CompletionRequest(model="gpt-4o", messages=valid_msg)
    assert req.temperature == 0.2
    assert req.max_tokens == 1000
    assert req.timeout_s == 60.0

    # Valid boundaries
    req_min = CompletionRequest(model="m", messages=valid_msg, temperature=0.0, max_tokens=1)
    assert req_min.temperature == 0.0
    assert req_min.max_tokens == 1

    req_max = CompletionRequest(model="m", messages=valid_msg, temperature=2.0, max_tokens=200000)
    assert req_max.temperature == 2.0
    assert req_max.max_tokens == 200000

    # Temperature lower bound (< 0.0)
    with pytest.raises(ValidationError):
        CompletionRequest(model="m", messages=valid_msg, temperature=-0.01)

    # Temperature upper bound (> 2.0)
    with pytest.raises(ValidationError):
        CompletionRequest(model="m", messages=valid_msg, temperature=2.01)

    # Max tokens lower bound (< 1)
    with pytest.raises(ValidationError):
        CompletionRequest(model="m", messages=valid_msg, max_tokens=0)

    # Max tokens upper bound (> 200000)
    with pytest.raises(ValidationError):
        CompletionRequest(model="m", messages=valid_msg, max_tokens=200001)


def test_types_and_error_hierarchy() -> None:
    """Verify purposes list, models, and GladronError exception codes."""
    assert len(PURPOSES) == 9
    assert "chat" in PURPOSES
    assert "preflight" in PURPOSES
    assert "summarize" in PURPOSES

    model_info = ModelInfo(
        id="claude-3-5-sonnet",
        provider="anthropic",
        context_window=200000,
        input_price_per_mtok=3.0,
        output_price_per_mtok=15.0,
        tags=["fast", "coding"],
    )
    assert model_info.provider == "anthropic"
    assert model_info.tags == ["fast", "coding"]

    usage = Usage(tokens_in=100, tokens_out=50)
    resp = CompletionResponse(
        text="Sample answer",
        usage=usage,
        model="claude-3-5-sonnet",
        provider="anthropic",
        finish_reason="stop",
        raw_id="msg_123",
    )
    assert resp.usage.tokens_in == 100
    assert resp.finish_reason == "stop"

    # Error codes and inheritance
    err_rate = LLMRateLimited("rate limited", retry_after_s=15.5)
    assert isinstance(err_rate, GladronError)
    assert err_rate.code == "LLM_RATE_LIMITED"
    assert err_rate.retry_after_s == 15.5

    assert LLMAuthError("auth").code == "LLM_AUTH"
    assert LLMTimeout("timeout").code == "LLM_TIMEOUT"
    assert LLMProviderDown("down").code == "LLM_PROVIDER_DOWN"
    assert LLMBadRequest("bad").code == "LLM_BAD_REQUEST"
    assert BudgetExceeded("budget").code == "LLM_BUDGET_EXCEEDED"
    assert PrivacyBlocked("privacy").code == "LLM_PRIVACY_BLOCKED"


def test_provider_client_protocol_conformance() -> None:
    """Verify ProviderClient protocol type compatibility."""

    class DummyClient:
        name: str = "dummy"

        async def list_models(self) -> list[ModelInfo]:
            return [ModelInfo(id="dummy-1", provider="dummy")]

        async def complete(self, request: CompletionRequest) -> CompletionResponse:
            return CompletionResponse(
                text="ok",
                usage=Usage(),
                model=request.model,
                provider="dummy",
            )

    client: ProviderClient = DummyClient()
    assert client.name == "dummy"


# ---------------------------------------------------------------------------
# 2. HTTP Client Status Code and Exception Mappings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_mapping_auth_error_401_and_403() -> None:
    """Verify 401 and 403 HTTP status codes map to LLMAuthError."""
    t401 = MockAsyncTransport(status_code=401, json_body={"error": {"message": "Invalid API key"}})
    p401 = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t401)
    with pytest.raises(LLMAuthError, match="HTTP 401"):
        await p401.request_json("GET", "/models")

    t403 = MockAsyncTransport(status_code=403, json_body={"detail": "Forbidden access"})
    p403 = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t403)
    with pytest.raises(LLMAuthError, match="HTTP 403"):
        await p403.request_json("GET", "/models")


@pytest.mark.asyncio
async def test_status_mapping_timeout_408_and_exceptions() -> None:
    """Verify 408 status and httpx timeout exceptions map to LLMTimeout."""
    t408 = MockAsyncTransport(status_code=408, json_body={"message": "Request timed out"})
    p408 = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t408)
    with pytest.raises(LLMTimeout, match="HTTP 408"):
        await p408.request_json("POST", "/chat")

    t_read = MockAsyncTransport(exception=httpx.ReadTimeout("read timed out"))
    p_read = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t_read)
    with pytest.raises(LLMTimeout, match="Request timed out"):
        await p_read.request_json("POST", "/chat")


@pytest.mark.asyncio
async def test_status_mapping_provider_down_5xx_and_transport_error() -> None:
    """Verify 5xx server errors and httpx transport failures map to LLMProviderDown."""
    for code in (500, 502, 503, 504):
        t5xx = MockAsyncTransport(status_code=code, json_body={"error": "Internal server error"})
        p5xx = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t5xx)
        with pytest.raises(LLMProviderDown, match=f"HTTP {code}"):
            await p5xx.request_json("POST", "/chat")

    t_conn = MockAsyncTransport(exception=httpx.ConnectError("connection refused"))
    p_conn = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t_conn)
    with pytest.raises(LLMProviderDown, match="Transport error"):
        await p_conn.request_json("POST", "/chat")


@pytest.mark.asyncio
async def test_status_mapping_bad_request_other_4xx_and_malformed_json() -> None:
    """Verify 400, 404, 422, and non-JSON 200 responses map to LLMBadRequest."""
    for code in (400, 404, 422):
        t4xx = MockAsyncTransport(status_code=code, json_body={"error": {"message": f"Bad request {code}"}})
        p4xx = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t4xx)
        with pytest.raises(LLMBadRequest, match=f"HTTP {code}: Bad request {code}"):
            await p4xx.request_json("POST", "/chat")

    # Non-JSON 200 body
    t_non_json = MockAsyncTransport(status_code=200, text_body="<html><body>Not JSON</body></html>")
    p_non_json = ProviderHttp(
        base_url="https://api.example.com",
        key_getter=lambda: "key",
        transport=t_non_json,
    )
    with pytest.raises(LLMBadRequest, match="Invalid JSON"):
        await p_non_json.request_json("GET", "/models")

    # JSON array instead of JSON object
    t_array = MockAsyncTransport(status_code=200, json_body=[1, 2, 3])
    p_array = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t_array)
    with pytest.raises(LLMBadRequest, match="Expected JSON object"):
        await p_array.request_json("GET", "/models")


@pytest.mark.asyncio
async def test_redirect_rejected() -> None:
    """Verify 3xx responses are rejected as unexpected redirects without following."""
    for code in (301, 302, 307, 308):
        t_redir = MockAsyncTransport(status_code=code, headers={"location": "/redirected"})
        p_redir = ProviderHttp(
            base_url="https://api.example.com",
            key_getter=lambda: "key",
            transport=t_redir,
        )
        with pytest.raises(LLMBadRequest, match="unexpected redirect"):
            await p_redir.request_json("GET", "/models")


# ---------------------------------------------------------------------------
# 3. Rate Limiting and Retry-After Formats
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limited_retry_after_seconds_and_date() -> None:
    """Verify 429 parses Retry-After in seconds format, HTTP-date format, or from response body."""
    # 1. Seconds header
    t_sec = MockAsyncTransport(status_code=429, headers={"retry-after": "45.5"})
    p_sec = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t_sec)
    with pytest.raises(LLMRateLimited) as exc_sec:
        await p_sec.request_json("POST", "/chat")
    assert exc_sec.value.retry_after_s == 45.5

    # 2. HTTP-date header in the future (~60 seconds)
    future_dt = datetime.now(UTC) + timedelta(seconds=60)
    date_str = future_dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
    t_date = MockAsyncTransport(status_code=429, headers={"retry-after": date_str})
    p_date = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t_date)
    with pytest.raises(LLMRateLimited) as exc_date:
        await p_date.request_json("POST", "/chat")
    assert exc_date.value.retry_after_s is not None
    assert 55.0 <= exc_date.value.retry_after_s <= 65.0

    # 3. Body fallback
    t_body = MockAsyncTransport(
        status_code=429,
        json_body={"error": {"message": "Rate limit exceeded", "retry_after": 25.0}},
    )
    p_body = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=t_body)
    with pytest.raises(LLMRateLimited) as exc_body:
        await p_body.request_json("POST", "/chat")
    assert exc_body.value.retry_after_s == 25.0


# ---------------------------------------------------------------------------
# 4. Security, Path Rules, Keys, and Redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_path_validation_rejects_absolute_and_invalid_urls() -> None:
    """Verify path must start with '/' and cannot contain schemes, netlocs, or double slashes."""
    transport = MockAsyncTransport(json_body={"ok": True})
    provider = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "key", transport=transport)

    # Missing leading slash
    with pytest.raises(LLMBadRequest, match="Path must start with '/' and not contain scheme or netloc"):
        await provider.request_json("GET", "models")

    # Absolute URL
    with pytest.raises(LLMBadRequest, match="Path must start with '/' and not contain scheme or netloc"):
        await provider.request_json("GET", "https://evil.com/models")

    # Host-relative protocol-relative URL
    with pytest.raises(LLMBadRequest, match="Path must start with '/' and not contain scheme or netloc"):
        await provider.request_json("GET", "//evil.com/models")

    # Valid relative path with query string
    res = await provider.request_json("GET", "/models?after_id=mod_123")
    assert res == {"ok": True}
    assert transport.calls[0].url.path == "/models"
    assert transport.calls[0].url.query == b"after_id=mod_123"


@pytest.mark.asyncio
async def test_key_getter_evaluated_at_call_time() -> None:
    """Verify API key is dynamically fetched on every request call."""
    current_key = "key-initial"
    transport = MockAsyncTransport(json_body={"ok": True})
    provider = ProviderHttp(
        base_url="https://api.example.com",
        key_getter=lambda: current_key,
        transport=transport,
    )

    await provider.request_json("GET", "/models")
    assert transport.calls[0].headers["Authorization"] == "Bearer key-initial"

    current_key = "key-updated"
    await provider.request_json("GET", "/models")
    assert transport.calls[1].headers["Authorization"] == "Bearer key-updated"


@pytest.mark.asyncio
async def test_missing_key_fails_before_request_sent() -> None:
    """Verify missing API key raises LLMAuthError without invoking the HTTP transport."""
    transport = MockAsyncTransport(json_body={"ok": True})
    provider = ProviderHttp(
        base_url="https://api.example.com",
        key_getter=lambda: None,
        transport=transport,
    )

    with pytest.raises(LLMAuthError, match="no API key configured"):
        await provider.request_json("GET", "/models")

    # Transport must not have been reached
    assert len(transport.calls) == 0


@pytest.mark.asyncio
async def test_keyless_mode_and_extra_headers() -> None:
    """Verify auth_header='' sends no auth header and extra_headers are included."""
    transport = MockAsyncTransport(json_body={"ok": True})
    provider = ProviderHttp(
        base_url="https://api.example.com",
        key_getter=lambda: None,
        auth_header="",
        extra_headers={"X-Custom-Org": "org_42", "X-Request-Source": "gladron"},
        transport=transport,
    )

    await provider.request_json("POST", "/chat", json_body={"msg": "hi"})
    req = transport.calls[0]
    assert "Authorization" not in req.headers
    assert req.headers["X-Custom-Org"] == "org_42"
    assert req.headers["X-Request-Source"] == "gladron"
    assert req.headers["Content-Type"] == "application/json"


@pytest.mark.asyncio
async def test_key_redaction_in_errors_and_repr() -> None:
    """Verify API key is never leaked in exception messages, details, or repr."""
    # Response echoes the secret key
    echoed_body = {"error": f"Unauthorized access with token {DISTINCT_KEY}"}
    transport = MockAsyncTransport(status_code=401, json_body=echoed_body)
    provider = ProviderHttp(
        base_url="https://api.example.com",
        key_getter=lambda: DISTINCT_KEY,
        transport=transport,
    )

    # Key must not appear in provider repr
    assert DISTINCT_KEY not in repr(provider)

    with pytest.raises(LLMAuthError) as exc_info:
        await provider.request_json("GET", "/models")

    err = exc_info.value
    assert DISTINCT_KEY not in str(err)
    assert DISTINCT_KEY not in repr(err)
    assert DISTINCT_KEY not in str(err.details)
    assert "[REDACTED]" in str(err)


@pytest.mark.asyncio
async def test_error_excerpt_redaction_of_planted_aws_key() -> None:
    """Verify AWS access key patterns in provider error excerpts are scrubbed."""
    planted_aws_key = "AKIAIOSFODNN7EXAMPLE"
    error_body = {"error": {"message": f"Deployment failed: invalid AWS credentials for {planted_aws_key}"}}
    transport = MockAsyncTransport(status_code=400, json_body=error_body)
    provider = ProviderHttp(
        base_url="https://api.example.com",
        key_getter=lambda: "valid_key",
        transport=transport,
    )

    with pytest.raises(LLMBadRequest) as exc_info:
        await provider.request_json("POST", "/chat")

    err_msg = str(exc_info.value)
    assert planted_aws_key not in err_msg
    assert "[REDACTED]" in err_msg
    assert "Deployment failed: invalid AWS credentials for [REDACTED]" in err_msg


@pytest.mark.asyncio
async def test_error_excerpt_format_variations() -> None:
    """Verify different provider error JSON formats (string error, message, detail, and fallback)."""
    # 1. Error is a plain string
    t_str = MockAsyncTransport(status_code=400, json_body={"error": "Simple string error"})
    p_str = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "k", transport=t_str)
    with pytest.raises(LLMBadRequest, match="HTTP 400: Simple string error"):
        await p_str.request_json("POST", "/chat")

    # 2. Top-level message
    t_msg = MockAsyncTransport(status_code=400, json_body={"message": "Top level message"})
    p_msg = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "k", transport=t_msg)
    with pytest.raises(LLMBadRequest, match="HTTP 400: Top level message"):
        await p_msg.request_json("POST", "/chat")

    # 3. Top-level detail
    t_det = MockAsyncTransport(status_code=400, json_body={"detail": "Top level detail"})
    p_det = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "k", transport=t_det)
    with pytest.raises(LLMBadRequest, match="HTTP 400: Top level detail"):
        await p_det.request_json("POST", "/chat")

    # 4. Fallback to raw text for unrecognized JSON structure
    t_raw = MockAsyncTransport(status_code=400, json_body={"unexpected_field": 123})
    p_raw = ProviderHttp(base_url="https://api.example.com", key_getter=lambda: "k", transport=t_raw)
    with pytest.raises(LLMBadRequest, match=r"unexpected_field"):
        await p_raw.request_json("POST", "/chat")
