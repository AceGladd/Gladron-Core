"""Authentication and rate limiting primitives (master spec section 3 and 6.3)."""

from __future__ import annotations

import collections
import hmac
import secrets
import threading
import time
from collections.abc import Callable
from typing import Final

from app.core.errors import AuthError, ConfigError
from app.core.ids import sha256_hex

MIN_TOKEN_LENGTH: Final[int] = 32


class TokenAuth:
    """Bearer token authentication validator."""

    def __init__(self, token: str | None = None) -> None:
        if token is None:
            self._token = secrets.token_urlsafe(32)
        else:
            if len(token) < MIN_TOKEN_LENGTH:
                raise ConfigError(
                    f"auth token must be at least {MIN_TOKEN_LENGTH} characters"
                )
            self._token = token

    @property
    def token(self) -> str:
        return self._token

    def verify(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(
            self._token.encode("utf-8"), candidate.encode("utf-8")
        )

    def verify_header(self, authorization: str | None) -> bool:
        if not authorization:
            return False
        parts = authorization.split(" ")
        if len(parts) != 2:
            return False
        scheme, candidate = parts
        if scheme.lower() != "bearer":
            return False
        return self.verify(candidate)


class TicketStore:
    """In-memory single-use ticket store for WebSocket authentication."""

    def __init__(
        self,
        *,
        ttl_s: float = 30.0,
        max_tickets: int = 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_s <= 0:
            raise ConfigError("ttl_s must be positive")
        if max_tickets < 1:
            raise ConfigError("max_tickets must be at least 1")
        self._ttl_s = float(ttl_s)
        self._max_tickets = int(max_tickets)
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, float] = {}

    def _purge_expired(self, now: float) -> None:
        expired_keys = [k for k, exp in self._tickets.items() if now >= exp]
        for k in expired_keys:
            del self._tickets[k]

    def issue(self) -> str:
        with self._lock:
            now = self._clock()
            self._purge_expired(now)
            if len(self._tickets) >= self._max_tickets:
                raise AuthError("too many outstanding tickets")
            ticket = secrets.token_urlsafe(24)
            h = sha256_hex(ticket)
            self._tickets[h] = now + self._ttl_s
            return ticket

    def consume(self, ticket: str | None) -> bool:
        if not ticket:
            return False
        with self._lock:
            now = self._clock()
            h = sha256_hex(ticket)
            expires_at = self._tickets.get(h)
            if expires_at is None:
                return False
            del self._tickets[h]
            return now < expires_at


class RateLimiter:
    """Thread-safe token-bucket rate limiter with LRU eviction."""

    def __init__(
        self,
        *,
        rate_per_s: float,
        burst: int,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        if rate_per_s <= 0:
            raise ConfigError("rate_per_s must be positive")
        if burst < 1:
            raise ConfigError("burst must be at least 1")
        if max_keys < 1:
            raise ConfigError("max_keys must be at least 1")
        self._rate_per_s = float(rate_per_s)
        self._burst = float(burst)
        self._clock = clock
        self._max_keys = int(max_keys)
        self._lock = threading.Lock()
        self._buckets: collections.OrderedDict[str, tuple[float, float]] = (
            collections.OrderedDict()
        )

    def allow(self, key: str, cost: float = 1.0) -> bool:
        with self._lock:
            now = self._clock()
            if key in self._buckets:
                tokens, last_update = self._buckets[key]
                elapsed = max(0.0, now - last_update)
                tokens = min(self._burst, tokens + elapsed * self._rate_per_s)
            else:
                tokens = self._burst

            if tokens < cost:
                self._buckets[key] = (tokens, now)
                self._buckets.move_to_end(key)
                while len(self._buckets) > self._max_keys:
                    self._buckets.popitem(last=False)
                return False

            tokens -= cost
            self._buckets[key] = (tokens, now)
            self._buckets.move_to_end(key)
            while len(self._buckets) > self._max_keys:
                self._buckets.popitem(last=False)
            return True

    def retry_after_s(self, key: str, cost: float = 1.0) -> float:
        with self._lock:
            now = self._clock()
            if key in self._buckets:
                tokens, last_update = self._buckets[key]
                elapsed = max(0.0, now - last_update)
                current_tokens = min(self._burst, tokens + elapsed * self._rate_per_s)
            else:
                current_tokens = self._burst

            if current_tokens >= cost:
                return 0.0
            needed = cost - current_tokens
            return needed / self._rate_per_s
