"""POSIX-style repository path globbing and regex translation with Windows semantics."""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable
from typing import Final

from app.core.errors import ValidationFailure

__all__ = [
    "glob_to_regex",
    "matches_any",
    "normalize_repo_path",
]

_DIR_TRAVERSAL_PART: Final[str] = ".."


def normalize_repo_path(path: str) -> str:
    """Normalize a repository path to POSIX form, stripping leading './' and rejecting '..'."""
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm == ".":
        norm = ""

    parts = norm.split("/")
    if any(part == _DIR_TRAVERSAL_PART for part in parts):
        raise ValidationFailure(f"Forbidden path traversal '..' in repo path: {path!r}")

    filtered = [p for p in parts if p != "."]
    joined = "/".join(filtered)
    if norm.endswith("/") and not joined.endswith("/") and joined:
        joined += "/"
    return joined


@functools.lru_cache(maxsize=1024)
def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a POSIX repository glob pattern to a compiled case-insensitive regex.

    Semantics:
    - '**' matches across directory boundaries ('/').
    - '*' matches non-slash characters within a path segment.
    - '?' matches exactly one non-slash character.
    - Case-insensitive (Windows filesystem semantics).
    - Trailing '/' matches the named directory and everything below it.
    """
    p = pattern.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]

    trailing_dir = False
    if p.endswith("/"):
        trailing_dir = True
        p = p.rstrip("/")

    if not p:
        if trailing_dir:
            return re.compile(r"^.*$", re.IGNORECASE)
        return re.compile(r"^$", re.IGNORECASE)

    prefix = ""
    if p.startswith("**/"):
        prefix = r"(?:.*/)?"
        p = p[3:]

    suffix = ""
    if p.endswith("/**"):
        suffix = r"(?:/.*)?"
        p = p[:-3]
    elif trailing_dir:
        suffix = r"(?:/.*)?"

    regex_parts: list[str] = [prefix]
    i = 0
    n = len(p)
    while i < n:
        if p[i : i + 4] == "/**/":
            regex_parts.append(r"/(?:.*/)?")
            i += 4
        elif p[i : i + 2] == "**":
            regex_parts.append(r".*")
            i += 2
        elif p[i] == "*":
            regex_parts.append(r"[^/]*")
            i += 1
        elif p[i] == "?":
            regex_parts.append(r"[^/]")
            i += 1
        else:
            regex_parts.append(re.escape(p[i]))
            i += 1

    regex_parts.append(suffix)
    expr = f"^{''.join(regex_parts)}$"
    return re.compile(expr, re.IGNORECASE)


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    """Return True if normalized path matches any pattern in patterns."""
    norm_path = normalize_repo_path(path)
    return any(glob_to_regex(pat).match(norm_path) is not None for pat in patterns)
