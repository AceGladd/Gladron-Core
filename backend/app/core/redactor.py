"""Pattern and secret redaction utilities."""

from __future__ import annotations

import math
import re
import threading
from collections import Counter
from dataclasses import dataclass
from typing import Final

REDACTED: Final[str] = "[REDACTED]"

PATTERNS: Final[dict[str, re.Pattern[str]]] = {
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b", re.ASCII),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b", re.ASCII),
    "openai_style_key": re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b", re.ASCII),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b", re.ASCII),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b", re.ASCII),
    "jwt": re.compile(
        r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b",
        re.ASCII,
    ),
    "private_key_block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", re.ASCII),
    "bearer_token": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=\-]{16,}", re.ASCII),
    "assignment_secret": re.compile(
        r"\b(?:api[_-]?key|secret|token|passwd|password)\b\s*[:=]\s*['\"]?[A-Za-z0-9_\-/+=]{12,}",
        re.ASCII | re.IGNORECASE,
    ),
}

_SPLIT_CHARS: Final[re.Pattern[str]] = re.compile(r"[\s\"'(),;=:<>\[\]{}]+", re.ASCII)
_ALLOWED_TOKEN_CHARS: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9+/_\-=]+$", re.ASCII)


@dataclass(frozen=True, slots=True)
class PatternHit:
    name: str
    start: int
    end: int


class Redactor:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()

    def register(self, secret: str) -> None:
        if len(secret) < 8:
            raise ValueError("Secret must be at least 8 characters long")
        with self._lock:
            self._secrets.add(secret)

    def unregister(self, secret: str) -> None:
        with self._lock:
            self._secrets.discard(secret)

    def redact(self, text: str) -> str:
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)

        for secret in secrets:
            text = text.replace(secret, REDACTED)

        for pattern in PATTERNS.values():
            text = pattern.sub(REDACTED, text)

        return text

    def redact_obj(self, value: object) -> object:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {
                (self.redact(k) if isinstance(k, str) else k): self.redact_obj(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self.redact_obj(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_obj(item) for item in value)
        return value

    def find_patterns(self, text: str) -> list[PatternHit]:
        hits: list[PatternHit] = []
        for name, pattern in PATTERNS.items():
            hits.extend(
                PatternHit(name=name, start=match.start(), end=match.end())
                for match in pattern.finditer(text)
            )
        hits.sort(key=lambda hit: (hit.start, hit.end))
        return hits


_redactor_lock: Final[threading.Lock] = threading.Lock()
_redactor_instance: Redactor | None = None


def get_redactor() -> Redactor:
    global _redactor_instance
    if _redactor_instance is None:
        with _redactor_lock:
            if _redactor_instance is None:
                _redactor_instance = Redactor()
    return _redactor_instance


def shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    total = len(value)
    return -sum((count / total) * math.log2(count / total) for count in counts.values())


def high_entropy_tokens(
    text: str, *, min_len: int = 24, threshold: float = 4.5
) -> list[str]:
    raw_tokens = _SPLIT_CHARS.split(text)
    seen: set[str] = set()
    result: list[str] = []
    for token in raw_tokens:
        if len(token) < min_len:
            continue
        if not _ALLOWED_TOKEN_CHARS.match(token):
            continue
        if shannon_entropy(token) < threshold:
            continue
        if token not in seen:
            seen.add(token)
            result.append(token)
    return result
