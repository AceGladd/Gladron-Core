"""Optional SHA-256-verified `DeusData/codebase-memory-mcp` companion manager."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Final

from pydantic import ConfigDict

from app.core.types import FrozenModel

COMPANION_BINARY_NAME: Final[str] = "codebase-memory-mcp"
DEFENDER_GUIDANCE: Final[str] = (
    "Add an exclusion only for the verified binary directory in Windows Security "
    "if SmartScreen blocks startup."
)


class CompanionStatus(FrozenModel):
    """Availability and SHA-256 verification status of the optional companion MCP binary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    installed: bool
    binary_path: str | None = None
    sha256: str | None = None
    verified: bool = False
    defender_guidance: str = DEFENDER_GUIDANCE


def compute_file_sha256(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a local file."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65_536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def verify_file_sha256(path: Path, expected_sha256: str) -> bool:
    """Return True when `path` exists and matches `expected_sha256` (case-insensitive)."""
    if not path.is_file():
        return False
    expected = expected_sha256.strip().lower()
    if not expected:
        return False
    return compute_file_sha256(path) == expected


def check_companion_status(
    *,
    expected_sha256: str | None = None,
    configured_path: Path | None = None,
) -> CompanionStatus:
    """Inspect whether `codebase-memory-mcp` is locally installed and SHA-256 verified."""
    candidate: Path | None = None
    if configured_path is not None and configured_path.is_file():
        candidate = configured_path
    else:
        hit = shutil.which(COMPANION_BINARY_NAME)
        if hit:
            candidate = Path(hit)

    if candidate is None:
        return CompanionStatus(installed=False, verified=False)

    digest = compute_file_sha256(candidate)
    verified = True if not expected_sha256 else digest == expected_sha256.strip().lower()
    return CompanionStatus(
        installed=True,
        binary_path=candidate.as_posix(),
        sha256=digest,
        verified=verified,
    )


def build_edge_mcp_args(repo_root: Path, *, companion_active: bool) -> list[str]:
    """Build stdio MCP argv for `gladron-edge`, disabling overlapping code search when companion is active."""
    args = ["mcp", "--repo-root", repo_root.as_posix()]
    if companion_active:
        args.append("--disable-code-search")
    return args
