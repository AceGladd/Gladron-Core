"""Unified idempotent session checkpoint with CRLF preservation and readback durability (V8-P2)."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.errors import GladronError
from app.core.ids import sha256_hex, to_iso_z
from app.core.types import FrozenModel
from app.memory.brain_store import BrainStore
from app.memory.lesson_store import LessonStore

__all__ = [
    "CheckpointDurabilityError",
    "CheckpointResult",
    "run_session_checkpoint",
]

_MAX_THREAD_ENTRIES: Final[int] = 40
_CARD_RE: Final[re.Pattern[str]] = re.compile(
    r"<!--\s*gladron:session-card\s+owner=([^\s]+)\s+rev=(\d+)\s+digest=([a-f0-9]+)\s*-->"
    r".*?"
    r"<!--\s*/gladron:session-card\s*-->",
    re.DOTALL,
)


class CheckpointDurabilityError(GladronError):
    """Raised when atomic write readback SHA-256 verification fails."""

    code = "CHECKPOINT_DURABILITY_ERROR"


class CheckpointResult(FrozenModel):
    """Result of an idempotent session checkpoint operation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    digest: str
    revision: int = Field(ge=1)
    idempotent_noop: bool = False
    last_session_sha256: str = ""
    threads_archived: int = Field(default=0, ge=0)
    lessons_staged: int = Field(default=0, ge=0)


def _atomic_write_verified(path: Path, content: str, *, preserve_crlf: bool) -> str:
    """Atomically write text preserving newline style and assert SHA-256 readback matches."""
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    encoded_text = normalized.replace("\n", "\r\n") if preserve_crlf else normalized
    expected_bytes = encoded_text.encode("utf-8")
    expected_sha = hashlib.sha256(expected_bytes).hexdigest()

    tmp = path.parent / f".{path.name}.tmp.{uuid.uuid4().hex}"
    tmp.write_bytes(expected_bytes)
    tmp.replace(path)

    actual_bytes = path.read_bytes()
    actual_sha = hashlib.sha256(actual_bytes).hexdigest()
    if actual_sha != expected_sha:
        raise CheckpointDurabilityError(
            f"Readback SHA-256 mismatch for {path.name}: expected {expected_sha[:12]}, got {actual_sha[:12]}"
        )
    return actual_sha


def _detect_crlf(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        raw = path.read_bytes()
        return b"\r\n" in raw
    except OSError:
        return False


def run_session_checkpoint(
    *,
    brain: BrainStore,
    session_id: str,
    summary: str,
    open_threads: Sequence[str] = (),
    candidate_lessons: Sequence[tuple[str, str]] = (),
    lesson_store: LessonStore | None = None,
    owner: str = "gladron",
    max_thread_entries: int = _MAX_THREAD_ENTRIES,
) -> CheckpointResult:
    """Atomically update Last-Session.md, Threads.md (verbatim archive), and candidate lessons.

    Idempotent: repeating the exact same checkpoint digest is a no-op with zero duplicate cards.
    """
    brain.scaffold()
    clean_summary = " ".join(summary.strip().split())
    clean_threads = [" ".join(t.strip().split()) for t in open_threads if t.strip()]
    digest_input = f"{session_id}|{clean_summary}|{'|'.join(clean_threads)}"
    digest = sha256_hex(digest_input)[:16]

    last_session_path = brain.root / "Last-Session.md"
    use_crlf = _detect_crlf(last_session_path)
    existing_raw = (
        last_session_path.read_text(encoding="utf-8", errors="replace")
        if last_session_path.is_file()
        else "# Last Session\n"
    )
    existing_norm = existing_raw.replace("\r\n", "\n").replace("\r", "\n")

    prev_rev = 0
    existing_matches = list(_CARD_RE.finditer(existing_norm))
    for m in existing_matches:
        prev_rev = max(prev_rev, int(m.group(2)))
        if m.group(3) == digest:
            # Exact same digest already committed -> idempotent no-op!
            cur_sha = hashlib.sha256(last_session_path.read_bytes()).hexdigest()
            return CheckpointResult(
                digest=digest,
                revision=int(m.group(2)),
                idempotent_noop=True,
                last_session_sha256=cur_sha,
                threads_archived=0,
                lessons_staged=0,
            )

    next_rev = prev_rev + 1
    card_block = (
        f"<!-- gladron:session-card owner={owner} rev={next_rev} digest={digest} -->\n"
        f"### Session `{session_id}` (rev {next_rev})\n"
        f"- Summary: {clean_summary}\n"
        + ("".join(f"- Open thread: {t}\n" for t in clean_threads) if clean_threads else "")
        + "<!-- /gladron:session-card -->"
    )

    if existing_matches:
        updated_norm = _CARD_RE.sub(card_block, existing_norm, count=1)
    else:
        updated_norm = existing_norm.rstrip() + "\n\n" + card_block + "\n"

    last_sha = _atomic_write_verified(
        last_session_path,
        updated_norm.rstrip() + "\n",
        preserve_crlf=use_crlf,
    )

    # Update Threads.md and archive overflow verbatim to archive/ (never delete user text)
    threads_archived = 0
    if clean_threads:
        threads_path = brain.root / "Threads.md"
        t_crlf = _detect_crlf(threads_path)
        t_raw = (
            threads_path.read_text(encoding="utf-8", errors="replace")
            if threads_path.is_file()
            else "# Threads\n"
        )
        t_norm = t_raw.replace("\r\n", "\n").replace("\r", "\n")
        header_lines: list[str] = []
        bullet_lines: list[str] = []
        for ln in t_norm.splitlines():
            if ln.strip().startswith("- "):
                bullet_lines.append(ln.rstrip())
            elif not bullet_lines:
                header_lines.append(ln.rstrip())
        existing_lower = {b.lower() for b in bullet_lines}
        for th in clean_threads:
            line = f"- [{session_id}] {th}"
            if line.lower() not in existing_lower:
                bullet_lines.append(line)
                existing_lower.add(line.lower())

        if len(bullet_lines) > max_thread_entries:
            overflow = bullet_lines[:-max_thread_entries]
            bullet_lines = bullet_lines[-max_thread_entries:]
            threads_archived = len(overflow)
            stamp = to_iso_z(datetime.now(UTC)).replace(":", "-")
            archive_path = brain.root / "archive" / f"threads-{stamp}.md"
            _atomic_write_verified(
                archive_path,
                "# Archived Threads\n\n" + "\n".join(overflow) + "\n",
                preserve_crlf=t_crlf,
            )

        t_header = "\n".join(header_lines).strip() or "# Threads"
        _atomic_write_verified(
            threads_path,
            t_header + "\n\n" + "\n".join(bullet_lines) + "\n",
            preserve_crlf=t_crlf,
        )

    lessons_staged = 0
    if lesson_store is not None and candidate_lessons:
        for slug, text in candidate_lessons:
            lesson_store.stage_candidate(slug=slug, text=text, session_id=session_id)
            lessons_staged += 1

    return CheckpointResult(
        digest=digest,
        revision=next_rev,
        idempotent_noop=False,
        last_session_sha256=last_sha,
        threads_archived=threads_archived,
        lessons_staged=lessons_staged,
    )
