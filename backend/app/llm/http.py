"""Resilient, secure HTTP client for external LLM provider APIs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from app.core.redactor import Redactor, get_redactor
from app.llm.types import (
    LLMAuthError,
    LLMBadRequest,
    LLMProviderDown,
    LLMRateLimited,
    LLMTimeout,
)


class ProviderHttp:
    """HTTP client specialized for LLM APIs with key redaction, retry parsing, and error mapping."""

    def __init__(
        self,
        *,
        base_url: str,
        key_getter: Callable[[], str | None],
        auth_header: str = "Authorization",
        auth_prefix: str = "Bearer ",
        extra_headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.key_getter = key_getter
        self.auth_header = auth_header
        self.auth_prefix = auth_prefix
        self.extra_headers = dict(extra_headers) if extra_headers else {}
        self.transport = transport
        self.redactor = redactor or get_redactor()

    def __repr__(self) -> str:
        return f"ProviderHttp(base_url={self.base_url!r}, auth_header={self.auth_header!r})"

    def _redact(self, text: str) -> str:
        """Redact sensitive patterns and ensure current API key never leaks."""
        redacted = self.redactor.redact(text)
        try:
            key = self.key_getter()
            if key and key in redacted:
                redacted = redacted.replace(key, "[REDACTED]")
        except Exception as exc:
            _err = exc
        return redacted

    def _extract_retry_after(self, resp: httpx.Response) -> float | None:
        """Parse Retry-After header (seconds or HTTP-date) or inspect response JSON."""
        # 1. Check HTTP header
        header_val = resp.headers.get("retry-after")
        if header_val:
            val_clean = header_val.strip()
            try:
                return max(0.0, float(val_clean))
            except ValueError:
                _not_float = True
            try:
                dt = parsedate_to_datetime(val_clean)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                now_dt = datetime.now(UTC)
                return max(0.0, (dt - now_dt).total_seconds())
            except Exception as exc:
                _date_err = exc

        # 2. Check JSON payload
        try:
            body = resp.json()
            if isinstance(body, dict):
                val = body.get("retry_after")
                if val is None and isinstance(body.get("error"), dict):
                    val = body["error"].get("retry_after")
                if val is not None and isinstance(val, (int, float)):
                    return max(0.0, float(val))
        except Exception as exc:
            _json_err = exc

        return None

    def _extract_error_excerpt(self, resp: httpx.Response) -> str:
        """Extract a clean, concise excerpt of the provider's error response."""
        try:
            body = resp.json()
            if isinstance(body, dict):
                if "error" in body:
                    err = body["error"]
                    if isinstance(err, dict) and "message" in err:
                        return str(err["message"])[:300]
                    if isinstance(err, str):
                        return err[:300]
                if "message" in body and isinstance(body["message"], str):
                    return body["message"][:300]
                if "detail" in body:
                    return str(body["detail"])[:300]
        except Exception as exc:
            _json_err = exc
        return resp.text.strip()[:300]

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, object] | None = None,
        timeout_s: float = 60.0,
    ) -> Mapping[str, object]:
        """Execute JSON request against provider endpoint with strict security constraints."""
        # 1. URL path validation
        parsed = urlsplit(path)
        if not path.startswith("/") or parsed.scheme or parsed.netloc:
            raise LLMBadRequest(f"Path must start with '/' and not contain scheme or netloc: {path!r}")

        full_url = f"{self.base_url}{path}"

        # 2. Auth header resolution
        headers = dict(self.extra_headers)
        if self.auth_header != "":
            key = self.key_getter()
            if not key:
                raise LLMAuthError("no API key configured")
            headers[self.auth_header] = f"{self.auth_prefix}{key}"

        if json_body is not None:
            headers["Content-Type"] = "application/json"

        # 3. HTTP execution
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                follow_redirects=False,
            ) as client:
                resp = await client.request(
                    method=method,
                    url=full_url,
                    headers=headers,
                    json=json_body if json_body is not None else None,
                    timeout=timeout_s,
                )
        except httpx.TimeoutException as exc:
            msg = self._redact(f"Request timed out: {exc}")
            raise LLMTimeout(msg) from exc
        except httpx.TransportError as exc:
            msg = self._redact(f"Transport error: {exc}")
            raise LLMProviderDown(msg) from exc

        # 4. Status code mapping
        if 300 <= resp.status_code < 400 or resp.is_redirect:
            raise LLMBadRequest("unexpected redirect")

        if resp.status_code in (401, 403):
            excerpt = self._extract_error_excerpt(resp)
            msg = self._redact(f"HTTP {resp.status_code}: {excerpt}")
            raise LLMAuthError(msg)

        if resp.status_code == 408:
            excerpt = self._extract_error_excerpt(resp)
            msg = self._redact(f"HTTP 408: {excerpt}")
            raise LLMTimeout(msg)

        if resp.status_code == 429:
            retry_after_s = self._extract_retry_after(resp)
            excerpt = self._extract_error_excerpt(resp)
            msg = self._redact(f"HTTP 429: {excerpt}")
            raise LLMRateLimited(msg, retry_after_s=retry_after_s)

        if 500 <= resp.status_code < 600:
            excerpt = self._extract_error_excerpt(resp)
            msg = self._redact(f"HTTP {resp.status_code}: {excerpt}")
            raise LLMProviderDown(msg)

        if 400 <= resp.status_code < 500:
            excerpt = self._extract_error_excerpt(resp)
            msg = self._redact(f"HTTP {resp.status_code}: {excerpt}")
            raise LLMBadRequest(msg)

        # 5. Parse 2xx JSON body
        try:
            data = resp.json()
        except Exception as exc:
            msg = self._redact(f"Invalid JSON response: {exc}")
            raise LLMBadRequest(msg) from exc

        if not isinstance(data, Mapping):
            msg = self._redact(f"Expected JSON object response, got {type(data).__name__}")
            raise LLMBadRequest(msg)

        return data
