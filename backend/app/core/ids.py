"""ID, time and hashing helpers shared by every module."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime


def new_id() -> str:
    """Return a new 32-character lowercase hex identifier."""
    return uuid.uuid4().hex


def utcnow() -> datetime:
    """Return the current timezone-aware UTC time."""
    return datetime.now(UTC)


def to_iso_z(value: datetime) -> str:
    """Format a datetime as ISO-8601 UTC with a trailing Z (naive values are treated as UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sha256_hex(data: str | bytes) -> str:
    """Return the SHA-256 hex digest of text (UTF-8) or bytes."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()
