"""Pattern and secret redaction utilities."""

from __future__ import annotations

import math
import re
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Final

REDACTED: Final[str] = "[REDACTED]"

_TR_CRED_PATTERN: Final[str] = r"(?:parola(?:s\u0131|si)?|(?:\u015fifre|sifre)m?)"
_EXTENDED_SECRET_NAMES: Final[str] = (
    r"(?!(?:pad|eos|bos|unk|sep|cls|mask)_?token\b)"
    r"(?:api[_ -]?key|access[_ -]?token|secret(?:[_ -]?access)?[_ -]?key|private[_ -]?key"
    r"|(?:client|encryption|signing|master)[_ -]?(?:key|secret)"
    r"|(?:account|shared[_ -]?access)[_ -]?key"
    r"|secret|token|passwd|password|"
    + _TR_CRED_PATTERN
    + r")"
)

_PLACEHOLDER_WORDS: Final[frozenset[str]] = frozenset(
    {
        "pass",
        "passwd",
        "password",
        "secret",
        "token",
        "apikey",
        "api_key",
        "api-key",
        "passphrase",
        "changeme",
        "change_me",
        "change-me",
        "changeit",
        "placeholder",
        "redacted",
        "[redacted]",
        "your_password",
        "your-password",
        "your_secret",
        "your-secret",
        "your_token",
        "your-token",
        "your_api_key",
        "your-api-key",
        "none",
        "null",
        "empty",
        "undefined",
    }
)
_PLACEHOLDER_TEMPLATE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^{}\s]+\}|\([^()\s]+\))"
    r"|#\{[^{}\s]+\}|\{\{[^{}\s]+\}\}|%[A-Za-z_][A-Za-z0-9_]*%"
    r"|<[^<>\s]+>)$"
)
_UPPER_ENV_VAR_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+=?$"
)
_TR_STATUS_SENTENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)^(?:" + _TR_CRED_PATTERN + r"):\s+(?-i:[a-z\u00e7\u011f\u0131\u00f6\u015f\u00fc]{3,})\.$"
)

PATTERNS: Final[dict[str, re.Pattern[str]]] = {
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b", re.ASCII),
    "aws_temp_key": re.compile(r"\bASIA[0-9A-Z]{16}\b", re.ASCII),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b", re.ASCII),
    "google_oauth_token": re.compile(
        r"(?<![A-Za-z0-9_-])(?:ya29\.[A-Za-z0-9_-]{10,}|GOCSPX-[A-Za-z0-9_-]{28})(?![A-Za-z0-9_-])",
        re.ASCII,
    ),
    "openai_style_key": re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b", re.ASCII),
    "stripe_key": re.compile(r"\b[sr]k_(?:live|test|prod)_[A-Za-z0-9]{16,255}\b", re.ASCII),
    "webhook_secret": re.compile(
        r"(?<![A-Za-z0-9_])whsec_[A-Za-z0-9+/]{24,100}={0,2}(?![A-Za-z0-9+/=])",
        re.ASCII,
    ),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b", re.ASCII),
    "github_fine_pat": re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b", re.ASCII),
    "gitlab_pat": re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])", re.ASCII),
    "huggingface_token": re.compile(r"\bhf_[A-Za-z0-9]{34}(?![A-Za-z0-9])", re.ASCII),
    "groq_key": re.compile(r"(?<![A-Za-z0-9_])gsk_[A-Za-z0-9]{52}(?![A-Za-z0-9_])", re.ASCII),
    "xai_key": re.compile(r"(?<![A-Za-z0-9_])xai-[A-Za-z0-9_]{80}(?![A-Za-z0-9_-])", re.ASCII),
    "replicate_token": re.compile(r"(?<![A-Za-z0-9_])r8_[A-Za-z0-9_-]{37}(?![A-Za-z0-9_-])", re.ASCII),
    "nvidia_key": re.compile(r"(?<![A-Za-z0-9_])nvapi-[A-Za-z0-9_-]{64}(?![A-Za-z0-9_-])", re.ASCII),
    "docker_pat": re.compile(r"(?<![A-Za-z0-9_])dckr_pat_[A-Za-z0-9_-]{27}(?![A-Za-z0-9_-])", re.ASCII),
    "supabase_token": re.compile(
        r"(?<![A-Za-z0-9_])(?:sbp_[a-z0-9]{40}(?![A-Za-z0-9_])|sb_secret_[A-Za-z0-9_-]{20,100}(?![A-Za-z0-9_-]))",
        re.ASCII,
    ),
    "npm_token": re.compile(r"\bnpm_[A-Za-z0-9]{36}(?![A-Za-z0-9])", re.ASCII),
    "sendgrid_key": re.compile(
        r"(?<![A-Za-z0-9_.-])SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])",
        re.ASCII,
    ),
    "perplexity_key": re.compile(r"(?<![A-Za-z0-9_])pplx-[A-Za-z0-9]{48}(?![A-Za-z0-9])", re.ASCII),
    "pypi_token": re.compile(
        r"(?<![A-Za-z0-9_])pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,1000}(?![A-Za-z0-9_-])",
        re.ASCII,
    ),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b", re.ASCII),
    "jwt": re.compile(
        r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b",
        re.ASCII,
    ),
    "private_key_block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", re.ASCII),
    "bearer_token": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=\-]{16,}", re.ASCII),
    "auth_apikey_header": re.compile(
        r"(?i)\bauthorization[ \t]*:[ \t]*(?:token|api-?key)[ \t]+[A-Za-z0-9._~+/=-]{8,}",
        re.ASCII,
    ),
    "azure_sas_sig": re.compile(r"""(?i)(?<=[?&])sig=[^&\s#<>"'\x60)]{16,}"""),
    "xml_secret": re.compile(
        r"(?i)<(?P<xmltag>(?:[a-z_][a-z0-9_.-]{0,32}:)?(?:api[_-]?key|password|passwd|passphrase|secret|token|"
        + _TR_CRED_PATTERN
        + r"))(?:[ \t][^<>\r\n]{0,128})?(?<!/)>[ \t]*(?P<val>[^<>\s]{8,})[ \t]*</(?P=xmltag)[ \t]*>"
    ),
    "curl_user_cred": re.compile(
        r"""(?i)(?<![a-z0-9_-])curl(?:\.exe)?(?:[ \t]+(?!(?:-u(?=[ \t])|--user(?=[ \t=])|&&|\|\||[;|&]))"""
        r"""(?:"[^"\r\n]{0,512}"|'[^'\r\n]{0,512}'|[^ \t\r\n;|&"'][^ \t\r\n;|&]{0,255})){0,24}"""
        r"""[ \t]+(?:-u[ \t]+|--user(?:[ \t]+|=))"""
        r"""(?P<cred>"[^"\r\n:]*:[^"\r\n]+"|'[^'\r\n:]*:[^'\r\n]+'|"""
        r"""(?!-)[^ \t\r\n"':;,\x60]*:[^ \t\r\n"';,\x60]+)"""
    ),
    "cli_flag_secret": re.compile(
        r"""(?i)(?<![a-z0-9_-])--(?!no-)(?:[a-z][a-z0-9]*-){0,2}"""
        r"""(?:api-?key|password|token|client-secret|secret)(?![a-z0-9_-])[ \t]+(?!-)"""
        r"""(?:"\S{8,}"|'\S{8,}'|`\S{8,}`|(?=\S*\d)[^"'\x60\s,;]{8,})"""
    ),
    "backtick_assignment_secret": re.compile(
        r"(?i)(?<![a-z0-9_])"
        + _EXTENDED_SECRET_NAMES
        + r"[ \t]*(?::=|=>|[:=])[ \t]*`(?P<btval>[^`\s]{8,})`"
    ),
    "assignment_secret": re.compile(
        r"(?i)(?<![a-z0-9_])"
        + _EXTENDED_SECRET_NAMES
        + r"[ \t]*(?::=|=>|[:=])[ \t]*['\"]?(?P<aval>[^\s'\"`,;]{12,})['\"]?"
    ),
}

_SPLIT_CHARS: Final[re.Pattern[str]] = re.compile(r"[\s\"'(),;=:<>\[\]{}]+", re.ASCII)
_ALLOWED_TOKEN_CHARS: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9+/_\-=]+$", re.ASCII)


@dataclass(frozen=True, slots=True)
class PatternHit:
    name: str
    start: int
    end: int


def _is_placeholder_value(raw: str) -> bool:
    val = raw.strip().strip("\"'`")
    if not val:
        return True
    lower = val.lower()
    if lower in _PLACEHOLDER_WORDS:
        return True
    if len(set(lower)) == 1 and lower[0] in "*\u2022x._-?":
        return True
    if _PLACEHOLDER_TEMPLATE_RE.match(val):
        return True
    return bool(_UPPER_ENV_VAR_RE.match(val))


def _strip_cf_with_map(text: str) -> tuple[str, list[int]]:
    """Strip Unicode Cf (zero-width/format) chars and return (cleaned, orig_indices)."""
    if text.isascii() or not any(unicodedata.category(c) == "Cf" for c in text):
        return text, []
    indices: list[int] = []
    chars: list[str] = []
    for idx, ch in enumerate(text):
        if unicodedata.category(ch) != "Cf":
            indices.append(idx)
            chars.append(ch)
    return "".join(chars), indices


def _match_redact_span(name: str, match: re.Match[str]) -> tuple[int, int] | None:
    """Return the (start, end) span to redact for a match, or None to keep as text."""
    full = match.group(0)
    if name == "xml_secret":
        val = match.group("val")
        if _is_placeholder_value(val):
            return None
        return match.span("val")
    if name == "curl_user_cred":
        cred = match.group("cred").strip("\"'")
        user_part, _, pass_part = cred.partition(":")
        _ = user_part
        if not pass_part or _is_placeholder_value(pass_part):
            return None
        return match.span("cred")
    if name == "azure_sas_sig":
        # Preserve `sig=` prefix, redact only the signature value
        return (match.start() + 4, match.end())
    if name == "backtick_assignment_secret":
        val = match.group("btval")
        if _is_placeholder_value(val):
            return None
        return match.span(0)
    if name == "assignment_secret":
        if _TR_STATUS_SENTENCE_RE.match(full.strip()):
            return None
        val = match.group("aval")
        if _is_placeholder_value(val):
            return None
        return match.span(0)
    return match.span(0)


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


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

    def _collect_pattern_spans(self, text: str) -> list[tuple[str, int, int]]:
        hits: list[tuple[str, int, int]] = []
        for name, pattern in PATTERNS.items():
            for match in pattern.finditer(text):
                span = _match_redact_span(name, match)
                if span is not None:
                    hits.append((name, span[0], span[1]))

        # V3.22 Cf zero-width evasion defense
        cleaned, idx_map = _strip_cf_with_map(text)
        if idx_map:
            for name, pattern in PATTERNS.items():
                for match in pattern.finditer(cleaned):
                    span = _match_redact_span(name, match)
                    if span is not None and span[0] < len(idx_map) and span[1] > 0:
                        orig_start = idx_map[span[0]]
                        orig_end = idx_map[min(span[1] - 1, len(idx_map) - 1)] + 1
                        hits.append((name, orig_start, orig_end))
        return hits

    def redact(self, text: str) -> str:
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)

        for secret in secrets:
            text = text.replace(secret, REDACTED)

        raw_spans = [(s, e) for _, s, e in self._collect_pattern_spans(text)]
        if not raw_spans:
            return text
        merged = _merge_spans(raw_spans)
        parts: list[str] = []
        cursor = 0
        for start, end in merged:
            parts.append(text[cursor:start])
            parts.append(REDACTED)
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)

    def has_high_confidence_secret(self, text: str) -> bool:
        """Return True if text matches any registered secret or built-in secret pattern."""
        with self._lock:
            for secret in self._secrets:
                if secret in text:
                    return True
        return bool(self._collect_pattern_spans(text))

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
        hits = [
            PatternHit(name=name, start=start, end=end)
            for name, start, end in self._collect_pattern_spans(text)
        ]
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
