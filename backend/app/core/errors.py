"""Typed exception hierarchy. Every error carries a stable machine-readable code."""

from __future__ import annotations

from collections.abc import Mapping


class GladronError(Exception):
    """Base class for all Gladron errors."""

    code: str = "GLADRON_ERROR"

    def __init__(self, message: str, *, details: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.message: str = message
        self.details: dict[str, object] = dict(details) if details else {}


class ConfigError(GladronError):
    code = "CONFIG_ERROR"


class SecurityError(GladronError):
    code = "SECURITY_ERROR"


class VaultUnavailableError(SecurityError):
    code = "VAULT_UNAVAILABLE"


class SecretNotFoundError(SecurityError):
    code = "SECRET_NOT_FOUND"


class PathEscapeError(SecurityError):
    code = "PATH_ESCAPE"


class AuthError(SecurityError):
    code = "AUTH_ERROR"


class PolicyViolation(GladronError):
    code = "POLICY_VIOLATION"


class ExecError(GladronError):
    code = "EXEC_ERROR"


class ExecTimeoutError(ExecError):
    code = "EXEC_TIMEOUT"


class IllegalTransition(GladronError):
    code = "ILLEGAL_TRANSITION"


class StaleStateError(GladronError):
    code = "STALE_STATE"


class EventChainError(GladronError):
    code = "EVENT_CHAIN_ERROR"


class NotFoundError(GladronError):
    code = "NOT_FOUND"


class ValidationFailure(GladronError):
    code = "VALIDATION_FAILURE"
