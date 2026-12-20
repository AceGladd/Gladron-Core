"""User actor representation and validation for the memory subsystem.

Rule: a UserActor is constructed ONLY inside backend/app/api/*.py after the
bearer-token dependency has passed, and in tests.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Final, Literal

from app.core.errors import AuthError, ValidationFailure

VALID_CHANNELS: Final[frozenset[str]] = frozenset({"api", "cli", "tray"})


def _has_control_char(s: str) -> bool:
    """Return True if s contains any ASCII or Unicode control character."""
    return any(ord(c) < 32 or ord(c) == 127 or unicodedata.category(c).startswith("C") for c in s)


@dataclass(frozen=True, slots=True)
class UserActor:
    """Authenticated user actor representation."""

    name: str
    channel: Literal["api", "cli", "tray"]

    def __post_init__(self) -> None:
        """Validate name length, absence of control characters, and channel."""
        if not isinstance(self.name, str) or not (1 <= len(self.name) <= 100):
            raise ValidationFailure(f"actor name must be between 1 and 100 characters: {self.name!r}")
        if _has_control_char(self.name):
            raise ValidationFailure("actor name must not contain control characters")
        if self.channel not in VALID_CHANNELS:
            raise ValidationFailure(f"invalid actor channel {self.channel!r}")


def require_user(actor: object) -> UserActor:
    """Return actor when it is a UserActor, otherwise raise AuthError."""
    if isinstance(actor, UserActor):
        return actor
    raise AuthError("this action requires an authenticated user")


def analyzer_actor(name: str = "deep-analyzer") -> UserActor:
    """Return a scoped actor for background repository analysis writes."""
    return UserActor(name=name, channel="api")
