"""Safe path resolution and validation within allowed root boundaries."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from app.core.errors import NotFoundError, PathEscapeError

RESERVED_NAMES: Final[frozenset[str]] = frozenset({
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def is_reserved_windows_name(name: str) -> bool:
    cleaned = name.rstrip(". ")
    base = cleaned.split(".", 1)[0]
    return base.upper() in RESERVED_NAMES


def resolve_within(
    path: str | Path,
    allowed_roots: Sequence[Path],
    *,
    must_exist: bool = False,
) -> Path:
    raw = str(path)

    # 1. allowed_roots empty -> PathEscapeError("no allowed roots")
    if not allowed_roots:
        raise PathEscapeError("no allowed roots", details={"path": raw})

    # 2. Convert to str; empty/whitespace-only, containing \x00, -> PathEscapeError
    if not raw or not raw.strip() or "\x00" in raw:
        raise PathEscapeError(
            "Path cannot be empty, whitespace-only, or contain null bytes",
            details={"path": raw},
        )

    # 3. Raw string starting with \\ or // (UNC, device paths, extended-length \\?\) -> PathEscapeError
    if raw.startswith(("\\\\", "//")):
        raise PathEscapeError(
            "UNC and device paths are forbidden",
            details={"path": raw},
        )

    # 4. Any : in raw string is rejected UNLESS valid Windows drive-root prefix
    if ":" in raw:
        is_valid_drive_root = (
            len(raw) >= 3
            and raw[0].isalpha()
            and raw[1] == ":"
            and raw[2] in ("/", "\\")
            and ":" not in raw[2:]
        )
        if not is_valid_drive_root:
            raise PathEscapeError(
                "Path contains invalid colon or alternate data stream",
                details={"path": raw},
            )

    # 5. Split into components; check reserved names or trailing dot/space
    raw_to_split = raw
    if (
        len(raw) >= 3
        and raw[0].isalpha()
        and raw[1] == ":"
        and raw[2] in ("/", "\\")
    ):
        raw_to_split = raw[3:]

    components = [c for c in re.split(r"[\\/]+", raw_to_split) if c]
    for comp in components:
        if is_reserved_windows_name(comp):
            raise PathEscapeError(
                f"Path component is a reserved Windows device name: {comp}",
                details={"path": raw},
            )
        if comp not in (".", "..") and (comp.endswith(" ") or comp.endswith(".")):
            raise PathEscapeError(
                f"Path component has trailing dot or space: {comp}",
                details={"path": raw},
            )

    # 6. Relative path interpreted relative to allowed_roots[0]; absolute path as is
    p = Path(raw)
    if not p.is_absolute():
        p = allowed_roots[0] / p

    # 7. Resolve with Path.resolve(strict=False). Resolve each root the same way.
    resolved_path = p.resolve(strict=False)
    resolved_roots = [r.resolve(strict=False) for r in allowed_roots]

    # 8. Compare with os.path.normcase on both and os.path.commonpath
    norm_path = os.path.normcase(str(resolved_path))
    is_inside = False
    for r in resolved_roots:
        norm_root = os.path.normcase(str(r))
        try:
            common = os.path.commonpath([norm_path, norm_root])
            if common == norm_root:
                is_inside = True
                break
        except ValueError:
            # Different drives on Windows
            continue

    # 9. Not inside any root -> PathEscapeError with details={"path": <original string>} only
    if not is_inside:
        raise PathEscapeError(
            f"Resolved path is outside allowed roots: {raw}",
            details={"path": raw},
        )

    # 10. must_exist=True and path does not exist -> NotFoundError
    if must_exist and not resolved_path.exists():
        raise NotFoundError(
            f"Path does not exist: {raw}",
            details={"path": raw},
        )

    # 11. Return resolved Path
    return resolved_path
