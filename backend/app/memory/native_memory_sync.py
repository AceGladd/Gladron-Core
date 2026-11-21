"""Byte-stable native CLI memory file synchronization (CLAUDE.md / GEMINI.md / AGENTS.md)."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from pydantic import ConfigDict

from app.core.ids import sha256_hex
from app.core.types import FrozenModel

__all__ = [
    "ZONE_A_BEGIN",
    "ZONE_A_END",
    "NativeSyncResult",
    "native_memory_filename_for",
    "sync_native_cli_memory",
]

ZONE_A_BEGIN: Final[str] = "<!-- GLADRON:ZONE_A:BEGIN -->"
ZONE_A_END: Final[str] = "<!-- GLADRON:ZONE_A:END -->"

_TOOL_TO_NATIVE_FILE: Final[dict[str, str]] = {
    "claude_code": "CLAUDE.md",
    "gemini_cli": "GEMINI.md",
    "codex": "AGENTS.md",
    "opencode": "AGENTS.md",
    "antigravity": "AGENTS.md",
    "agy_headless": "AGENTS.md",
    "antigravity_cli": "AGENTS.md",
    "aider": "AGENTS.md",
}


class NativeSyncResult(FrozenModel):
    """Outcome of syncing Gladron's byte-frozen Zone A into a CLI's native memory file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    filename: str
    path: str
    changed: bool
    content_sha256: str


def native_memory_filename_for(tool_id: str | None) -> str:
    """Return the native project instruction filename read by the given CLI tool."""
    cleaned = (tool_id or "").strip().lower()
    return _TOOL_TO_NATIVE_FILE.get(cleaned, "AGENTS.md")


def sync_native_cli_memory(
    repo_root: Path,
    *,
    tool_id: str | None,
    zone_a_text: str,
) -> NativeSyncResult:
    """Atomically sync Zone A between managed markers without altering user prose or mtime if unchanged."""
    filename = native_memory_filename_for(tool_id)
    target = repo_root / filename
    norm_zone_a = zone_a_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    managed_block = f"{ZONE_A_BEGIN}\n{norm_zone_a}\n{ZONE_A_END}"

    existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
    existing_norm = existing.replace("\r\n", "\n").replace("\r", "\n")

    if ZONE_A_BEGIN in existing_norm and ZONE_A_END in existing_norm:
        start_idx = existing_norm.index(ZONE_A_BEGIN)
        end_idx = existing_norm.index(ZONE_A_END) + len(ZONE_A_END)
        next_text = existing_norm[:start_idx] + managed_block + existing_norm[end_idx:]
    elif existing_norm.strip():
        next_text = existing_norm.rstrip() + "\n\n" + managed_block + "\n"
    else:
        next_text = managed_block + "\n"

    if not next_text.endswith("\n"):
        next_text += "\n"

    next_sha = sha256_hex(next_text)
    if existing_norm == next_text and target.is_file():
        return NativeSyncResult(
            filename=filename,
            path=str(target),
            changed=False,
            content_sha256=next_sha,
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(next_text, encoding="utf-8", newline="\n")
    return NativeSyncResult(
        filename=filename,
        path=str(target),
        changed=True,
        content_sha256=next_sha,
    )
