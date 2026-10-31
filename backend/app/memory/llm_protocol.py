"""LLM client protocols, mock implementations, and execution timeout wrappers."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from app.core.errors import ConfigError, ExecTimeoutError

LLM_TIMEOUT_S: Final[float] = 60.0

__all__ = [
    "LLM_TIMEOUT_S",
    "DisabledLLM",
    "FakeLLM",
    "FakeLLMCall",
    "LLMClient",
    "complete_with_timeout",
]


class LLMClient(Protocol):
    """Protocol for asynchronous text completion clients."""

    async def complete(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        max_tokens: int = 1000,
    ) -> str:
        """Execute text completion request."""
        ...


@dataclass(frozen=True, slots=True)
class FakeLLMCall:
    """Recorded invocation of FakeLLM.complete."""

    purpose: str
    system: str
    user: str
    max_tokens: int


class FakeLLM:
    """Configurable mock LLM recording calls and returning sequenced responses."""

    def __init__(
        self,
        responses: Sequence[str | Exception] = (),
        *,
        default: str = "",
    ) -> None:
        self.calls: list[FakeLLMCall] = []
        self._responses: list[str | Exception] = list(responses)
        self._default = default
        self._idx = 0

    async def complete(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        max_tokens: int = 1000,
    ) -> str:
        """Record the call and return the next response or default."""
        self.calls.append(
            FakeLLMCall(
                purpose=purpose,
                system=system,
                user=user,
                max_tokens=max_tokens,
            )
        )
        if self._idx < len(self._responses):
            resp = self._responses[self._idx]
            self._idx += 1
            if isinstance(resp, Exception):
                raise resp
            return resp
        return self._default


class DisabledLLM:
    """LLM client stub indicating no model backend is configured."""

    async def complete(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        max_tokens: int = 1000,
    ) -> str:
        """Always raise ConfigError indicating missing LLM configuration."""
        msg = "no LLM configured"
        raise ConfigError(msg)


async def complete_with_timeout(
    client: LLMClient,
    *,
    timeout_s: float = LLM_TIMEOUT_S,
    purpose: str,
    system: str,
    user: str,
    max_tokens: int = 1000,
) -> str:
    """Execute LLM completion with timeout, mapping timeouts to ExecTimeoutError."""
    try:
        return await asyncio.wait_for(
            client.complete(
                purpose=purpose,
                system=system,
                user=user,
                max_tokens=max_tokens,
            ),
            timeout=timeout_s,
        )
    except TimeoutError as err:
        msg = "LLM call timed out"
        raise ExecTimeoutError(msg) from err
