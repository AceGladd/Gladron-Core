"""Security middleware and HTTP error mapping (master spec section 3 and 6.3)."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from typing import Final

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.auth import RateLimiter, TokenAuth
from app.core.errors import (
    AuthError,
    ConfigError,
    GladronError,
    IllegalTransition,
    NotFoundError,
    PathEscapeError,
    PolicyViolation,
    SecretNotFoundError,
    SecurityError,
    StaleStateError,
    ValidationFailure,
)

ERROR_STATUS: Final[dict[type[GladronError], int]] = {
    AuthError: 401,
    PathEscapeError: 400,
    ValidationFailure: 400,
    NotFoundError: 404,
    SecretNotFoundError: 404,
    StaleStateError: 409,
    IllegalTransition: 409,
    PolicyViolation: 403,
    SecurityError: 403,
    ConfigError: 500,
    GladronError: 500,
}

STATE_CHANGING_METHODS: Final[frozenset[str]] = frozenset(
    {"POST", "PUT", "PATCH", "DELETE"}
)

SECURITY_HEADERS: Final[tuple[tuple[bytes, bytes], ...]] = (
    (
        b"content-security-policy",
        b"default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (b"x-frame-options", b"DENY"),
)


def status_for(exc: GladronError) -> int:
    """Return the HTTP status code mapped to the most specific error class in MRO."""
    for cls in type(exc).__mro__:
        if cls in ERROR_STATUS:
            return ERROR_STATUS[cls]
    return 500


def error_body(code: str, message: str) -> bytes:
    """Serialize error envelope to UTF-8 JSON bytes."""
    payload = {"error": {"code": code, "message": message}}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


async def send_json_error(
    send: Send,
    status: int,
    code: str,
    message: str,
    extra_headers: Sequence[tuple[bytes, bytes]] = (),
) -> None:
    """Send an HTTP JSON error response according to Gladron envelope specification."""
    body = error_body(code, message)
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    headers.extend(extra_headers)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        }
    )
    await send(
        {
            "type": "http.response.body",
            "body": body,
            "more_body": False,
        }
    )


class HostGuardMiddleware:
    """Enforce allowed HTTP and WebSocket Host header values."""

    def __init__(self, app: ASGIApp, *, allowed_hosts: frozenset[str]) -> None:
        self.app = app
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        host: str | None = None
        for name, value in scope.get("headers", ()):
            if name.lower() == b"host":
                host = value.decode("latin1").lower()
                break

        if host is None or host not in self.allowed_hosts:
            if scope_type == "http":
                await send_json_error(
                    send,
                    400,
                    "BAD_HOST",
                    f"host '{host or ''}' is not allowed",
                )
            else:
                await send({"type": "websocket.close", "code": 1008})
            return

        await self.app(scope, receive, send)


class OriginGuardMiddleware:
    """Enforce allowed Origin header values on state-changing HTTP requests and WebSockets."""

    def __init__(self, app: ASGIApp, *, allowed_origins: frozenset[str]) -> None:
        self.app = app
        self.allowed_origins = allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        origin: str | None = None
        for name, value in scope.get("headers", ()):
            if name.lower() == b"origin":
                origin = value.decode("latin1")
                break

        if scope_type == "http":
            method = scope.get("method", "").upper()
            if (
                method in STATE_CHANGING_METHODS
                and origin is not None
                and origin not in self.allowed_origins
            ):
                await send_json_error(
                    send,
                    403,
                    "BAD_ORIGIN",
                    f"origin '{origin}' is not allowed",
                )
                return
        elif scope_type == "websocket":
            if origin is not None and origin not in self.allowed_origins:
                await send({"type": "websocket.close", "code": 1008})
                return

        await self.app(scope, receive, send)


class _BodyTooLarge(BaseException):
    """Private exception raised when incoming request stream exceeds max_bytes."""


class BodySizeLimitMiddleware:
    """Enforce request body size limits before and during request body streaming."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        content_length: int | None = None
        for name, value in scope.get("headers", ()):
            if name.lower() == b"content-length":
                try:
                    content_length = int(value.decode("ascii"))
                except ValueError:
                    content_length = None
                break

        if content_length is not None and content_length > self.max_bytes:
            await send_json_error(
                send,
                413,
                "BODY_TOO_LARGE",
                f"content length {content_length} exceeds limit of {self.max_bytes} bytes",
            )
            return

        bytes_received = 0
        response_started = False

        async def wrapped_receive() -> Message:
            nonlocal bytes_received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body", b"")
                bytes_received += len(body)
                if bytes_received > self.max_bytes:
                    raise _BodyTooLarge()
            return message

        async def wrapped_send(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, wrapped_receive, wrapped_send)
        except _BodyTooLarge:
            if not response_started:
                await send_json_error(
                    send,
                    413,
                    "BODY_TOO_LARGE",
                    f"request body exceeds limit of {self.max_bytes} bytes",
                )
            else:
                raise


class SecurityHeadersMiddleware:
    """Inject required baseline security headers on every HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def wrapped_send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                existing_headers = {
                    name.lower() for name, _ in message.get("headers", ())
                }
                new_headers = list(message.get("headers", ()))
                for h_name, h_val in SECURITY_HEADERS:
                    if h_name not in existing_headers:
                        new_headers.append((h_name, h_val))
                msg_copy = dict(message)
                msg_copy["headers"] = new_headers
                await send(msg_copy)
            else:
                await send(message)

        await self.app(scope, receive, wrapped_send)


class RateLimitMiddleware:
    """Rate limit HTTP requests per client IP with exempt path support."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        limiter: RateLimiter,
        exempt_paths: frozenset[str] = frozenset(),
    ) -> None:
        self.app = app
        self.limiter = limiter
        self.exempt_paths = exempt_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in self.exempt_paths:
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        key = client[0] if client and len(client) > 0 and client[0] else "unknown"

        if not self.limiter.allow(key):
            retry_after = math.ceil(self.limiter.retry_after_s(key))
            if retry_after <= 0:
                retry_after = 1
            await send_json_error(
                send,
                429,
                "RATE_LIMITED",
                "rate limit exceeded; please retry later",
                extra_headers=[(b"retry-after", str(retry_after).encode("ascii"))],
            )
            return

        await self.app(scope, receive, send)


def make_auth_dependency(token_auth: TokenAuth) -> Callable[[Request], None]:
    """Create a FastAPI dependency that verifies the Authorization Bearer header."""

    def auth_dependency(request: Request) -> None:
        authorization = request.headers.get("authorization")
        if not token_auth.verify_header(authorization):
            raise AuthError("missing or invalid token")

    return auth_dependency


def default_allowed_hosts(port: int) -> frozenset[str]:
    """Return default set of allowed host header values for the given port."""
    return frozenset(
        {
            "127.0.0.1",
            "localhost",
            f"127.0.0.1:{port}",
            f"localhost:{port}",
        }
    )


def default_allowed_origins(port: int, dev_port: int = 5173) -> frozenset[str]:
    """Return default set of allowed HTTP origin values for backend and frontend dev ports."""
    return frozenset(
        {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://127.0.0.1:{dev_port}",
            f"http://localhost:{dev_port}",
        }
    )
