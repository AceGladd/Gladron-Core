"""Unified idempotent session checkpoint with multi-session cards, CRLF, readback & write log (V3.22)."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field, ValidationError

from app.core.errors import GladronError, ValidationFailure
from app.core.ids import sha256_hex, to_iso_z
from app.core.types import FrozenModel
from app.memory.brain_hygiene import BRAIN_TOKEN_CAPS
from app.memory.brain_store import BrainStore
from app.memory.context_builder import estimate_tokens
from app.memory.lesson_store import LessonStore
from app.memory.passage_retriever import is_sensitive_path

__all__ = [
    "SESSION_WRITES_FILE",
    "CheckpointDurabilityError",
    "CheckpointResult",
    "SessionUndoItem",
    "SessionUndoPlan",
    "SessionWriteRecord",
    "list_session_writes",
    "plan_session_undo",
    "record_session_write",
    "run_session_checkpoint",
]

SESSION_WRITES_FILE: Final[str] = "session_writes.jsonl"
_SESSION_WRITES_RETENTION_DAYS: Final[int] = 30
_MAX_THREAD_ENTRIES: Final[int] = 40
_MAX_SESSION_CARDS: Final[int] = 6

# Matches both V3.15 legacy cards (owner, rev, digest) and V3.22 cards (owner, session, rev, digest).
_CARD_RE: Final[re.Pattern[str]] = re.compile(
    r"<!--\s*gladron:session-card\s+owner=([^\s]+)(?:\s+session=([^\s]+))?\s+rev=(\d+)\s+digest=([a-f0-9]+)\s*-->"
    r"(.*?)"
    r"<!--\s*/gladron:session-card\s*-->",
    re.DOTALL,
)
_FENCE_RE: Final[re.Pattern[str]] = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_OPEN_THREADS_HEADING_RE: Final[re.Pattern[str]] = re.compile(
    r"^##\s+(?:(?:Open|Active)\s+(?:issues|threads)|A\u00e7\u0131k\s+konular|Aktif\s+konular)\s*$",
    re.IGNORECASE,
)
_CLOSED_THREADS_HEADING_RE: Final[re.Pattern[str]] = re.compile(
    r"^##\s+(?:Closed\s+(?:issues|threads)|Kapanan\s+konular)\s*$",
    re.IGNORECASE,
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
    dry_run: bool = False
    hygiene_notice: str | None = None


class SessionWriteRecord(FrozenModel):
    """Single non-private Brain file write tracked for V3.20 session-writes & undo preview."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ts_utc: str
    session_id: str
    owner: str
    rel_path: str
    sha256_before: str
    sha256_after: str
    action: str = "checkpoint"


class SessionUndoItem(FrozenModel):
    """Read-only undo plan item for a single file touched in a session."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rel_path: str
    writes_in_session: int = Field(ge=1)
    earliest_sha256_before: str
    latest_sha256_after: str
    current_sha256: str
    modified_since_session: bool = False


class SessionUndoPlan(FrozenModel):
    """Strictly read-only V3.20 session undo preview (never mutates files)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str
    items: list[SessionUndoItem] = Field(default_factory=list)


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


def _file_sha_or_empty(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def record_session_write(
    brain: BrainStore,
    *,
    session_id: str,
    owner: str,
    rel_path: str,
    sha256_before: str,
    sha256_after: str,
    action: str = "checkpoint",
    runtime_dir: Path | None = None,
) -> None:
    """Append a non-private write entry to `session_writes.jsonl` with 30-day retention (V3.20)."""
    if is_sensitive_path(Path(rel_path)):
        return
    log_path = (runtime_dir if runtime_dir is not None else brain.root) / SESSION_WRITES_FILE
    now = datetime.now(UTC)
    cutoff = to_iso_z(now - timedelta(days=_SESSION_WRITES_RETENTION_DAYS))
    rec = SessionWriteRecord(
        ts_utc=to_iso_z(now),
        session_id=session_id,
        owner=owner,
        rel_path=rel_path,
        sha256_before=sha256_before,
        sha256_after=sha256_after,
        action=action,
    )
    kept_lines: list[str] = []
    if log_path.is_file():
        try:
            for raw in log_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict) and str(parsed.get("ts_utc", "")) >= cutoff:
                        kept_lines.append(line)
                except json.JSONDecodeError:
                    continue
        except OSError:
            kept_lines = []
    kept_lines.append(json.dumps(rec.model_dump(mode="json"), ensure_ascii=False))
    _atomic_write_verified(log_path, "\n".join(kept_lines[-1000:]) + "\n", preserve_crlf=False)


def list_session_writes(
    brain: BrainStore,
    *,
    session_id: str | None = None,
    days: int = _SESSION_WRITES_RETENTION_DAYS,
    runtime_dir: Path | None = None,
) -> list[SessionWriteRecord]:
    """List recorded non-private Brain writes within `days` (optionally filtered by `session_id`)."""
    log_path = (runtime_dir if runtime_dir is not None else brain.root) / SESSION_WRITES_FILE
    if not log_path.is_file():
        return []
    cutoff = to_iso_z(datetime.now(UTC) - timedelta(days=max(1, days)))
    records: list[SessionWriteRecord] = []
    try:
        lines = log_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
            rec = SessionWriteRecord.model_validate(parsed)
        except (json.JSONDecodeError, ValidationError):
            continue
        if rec.ts_utc < cutoff:
            continue
        if session_id is not None and rec.session_id != session_id:
            continue
        if is_sensitive_path(Path(rec.rel_path)):
            continue
        records.append(rec)
    return records


def plan_session_undo(brain: BrainStore, session_id: str) -> SessionUndoPlan:
    """Build a strictly read-only undo plan for files touched during `session_id` (V3.20)."""
    writes = list_session_writes(brain, session_id=session_id)
    grouped: dict[str, list[SessionWriteRecord]] = {}
    for w in writes:
        grouped.setdefault(w.rel_path, []).append(w)
    items: list[SessionUndoItem] = []
    for rel_path, recs in sorted(grouped.items()):
        cur_sha = _file_sha_or_empty(brain.root / rel_path)
        latest_after = recs[-1].sha256_after
        items.append(
            SessionUndoItem(
                rel_path=rel_path,
                writes_in_session=len(recs),
                earliest_sha256_before=recs[0].sha256_before,
                latest_sha256_after=latest_after,
                current_sha256=cur_sha,
                modified_since_session=bool(cur_sha and cur_sha != latest_after),
            )
        )
    return SessionUndoPlan(session_id=session_id, items=items)


def _update_threads_markdown(
    existing_norm: str,
    *,
    session_id: str,
    clean_threads: Sequence[str],
    max_thread_entries: int,
) -> tuple[str, list[str]]:
    """Insert new open threads into `## Open issues` / `## Open Threads` (above `## Closed Threads`)."""
    lines = existing_norm.splitlines()
    open_idx = -1
    closed_idx = -1
    fence: str | None = None
    for idx, ln in enumerate(lines):
        fm = _FENCE_RE.match(ln)
        if fence is not None:
            if (
                fm
                and fm.group(1)[0] == fence[0]
                and len(fm.group(1)) >= len(fence)
                and not ln[fm.end() :].strip()
            ):
                fence = None
            continue
        if fm:
            fence = fm.group(1)
            continue
        if open_idx == -1 and _OPEN_THREADS_HEADING_RE.match(ln.strip()):
            open_idx = idx
        elif closed_idx == -1 and _CLOSED_THREADS_HEADING_RE.match(ln.strip()):
            closed_idx = idx

    if open_idx != -1:
        end_idx = len(lines)
        for idx in range(open_idx + 1, len(lines)):
            if lines[idx].startswith("## "):
                end_idx = idx
                break
        prefix = lines[: open_idx + 1]
        section_lines = lines[open_idx + 1 : end_idx]
        suffix = lines[end_idx:]
    elif closed_idx != -1:
        prefix = [*lines[:closed_idx], "", "## Open issues"]
        section_lines = []
        suffix = lines[closed_idx:]
    else:
        header_lines: list[str] = []
        section_lines = []
        for ln in lines:
            if ln.strip().startswith("- "):
                section_lines.append(ln.rstrip())
            elif not section_lines:
                header_lines.append(ln.rstrip())
        prefix = header_lines if any(h.strip() for h in header_lines) else ["# Threads"]
        suffix = []

    bullets: list[str] = [ln.rstrip() for ln in section_lines if ln.strip().startswith("- ")]
    non_bullet_comments: list[str] = [
        ln.rstrip()
        for ln in section_lines
        if ln.strip() and not ln.strip().startswith("- ") and ln.strip().lower() != "none."
    ]
    existing_lower = {b.lower() for b in bullets}
    for th in clean_threads:
        line = f"- [{session_id}] {th}"
        if line.lower() not in existing_lower:
            bullets.append(line)
            existing_lower.add(line.lower())

    # V3.16/V3.19: count only real bullet entries (never HTML comments), archive overflow AFTER adding
    overflow: list[str] = []
    if len(bullets) > max_thread_entries:
        overflow = bullets[:-max_thread_entries]
        bullets = bullets[-max_thread_entries:]

    body_parts = [*non_bullet_comments, *bullets]
    rebuilt = [*prefix, "", *body_parts]
    if suffix:
        rebuilt.extend(["", *suffix])
    return "\n".join(rebuilt).rstrip() + "\n", overflow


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
    max_cards: int = _MAX_SESSION_CARDS,
    dry_run: bool = False,
    runtime_dir: Path | None = None,
    milestone: str = "",
    next_step: str = "",
) -> CheckpointResult:
    """Atomically update Last-Session.md, Threads.md (verbatim archive), Journal.md, and candidate lessons.

    V3.22/V3.28: Preserves concurrent session cards, targets `## Active/Open threads` above closed threads,
    rejects NUL bytes, supports `dry_run`, reports `hygiene_notice`, and logs `session_writes.jsonl`.
    """
    if (
        "\x00" in summary
        or "\x00" in session_id
        or "\x00" in milestone
        or "\x00" in next_step
        or any("\x00" in t for t in open_threads)
    ):
        raise ValidationFailure("NUL bytes are forbidden in checkpoint inputs")

    if not dry_run:
        brain.scaffold()
    clean_summary = " ".join(summary.strip().split())
    clean_milestone = " ".join(milestone.strip().split())
    clean_next_step = " ".join(next_step.strip().split())
    clean_threads = [" ".join(t.strip().split()) for t in open_threads if t.strip()]
    digest_input = (
        f"{session_id}|{clean_milestone}|{clean_summary}|"
        f"{clean_next_step}|{'|'.join(clean_threads)}"
    )
    digest = sha256_hex(digest_input)[:16]

    last_session_path = brain.root / "Last-Session.md"
    use_crlf = _detect_crlf(last_session_path)
    last_before_sha = _file_sha_or_empty(last_session_path)
    existing_raw = (
        last_session_path.read_text(encoding="utf-8-sig", errors="replace")
        if last_session_path.is_file()
        else "# Last Session\n"
    )
    existing_norm = existing_raw.replace("\r\n", "\n").replace("\r", "\n")

    prev_rev = 0
    existing_matches = list(_CARD_RE.finditer(existing_norm))
    same_session_match: re.Match[str] | None = None
    for m in existing_matches:
        c_owner = m.group(1)
        c_session = m.group(2)
        c_rev = int(m.group(3))
        c_digest = m.group(4)
        c_body = m.group(5)
        prev_rev = max(prev_rev, c_rev)
        if c_digest == digest:
            return CheckpointResult(
                digest=digest,
                revision=c_rev,
                idempotent_noop=True,
                last_session_sha256=last_before_sha,
                threads_archived=0,
                lessons_staged=0,
                dry_run=dry_run,
            )
        if c_owner == owner and (
            c_session == session_id or (c_session is None and f"`{session_id}`" in c_body)
        ):
            same_session_match = m

    next_rev = prev_rev + 1
    local_stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    safe_sess = re.sub(r"\s+", "_", session_id.strip()) or "default"
    card_block = (
        f"<!-- gladron:session-card owner={owner} session={safe_sess} rev={next_rev} digest={digest} -->\n"
        f"### Session `{session_id}` (rev {next_rev}, {local_stamp})\n"
        + (f"- Milestone: `{clean_milestone}`\n" if clean_milestone else "")
        + f"- Summary: {clean_summary}\n"
        + (f"- Next step: {clean_next_step}\n" if clean_next_step else "")
        + ("".join(f"- Open thread: {t}\n" for t in clean_threads) if clean_threads else "")
        + "<!-- /gladron:session-card -->"
    )

    if same_session_match is not None:
        updated_norm = (
            existing_norm[: same_session_match.start()]
            + card_block
            + existing_norm[same_session_match.end() :]
        )
    else:
        updated_norm = existing_norm.rstrip() + "\n\n" + card_block + "\n"

    # Compact excess old cards AFTER adding the new card, keeping newest `max_cards` intact
    all_cards = list(_CARD_RE.finditer(updated_norm))
    if len(all_cards) > max_cards:
        excess = all_cards[: len(all_cards) - max_cards]
        for old_m in reversed(excess):
            updated_norm = (
                updated_norm[: old_m.start()].rstrip() + "\n\n" + updated_norm[old_m.end() :].lstrip()
            )

    updated_final = updated_norm.rstrip() + "\n"
    hygiene_notices: list[str] = []
    last_cap = BRAIN_TOKEN_CAPS.get("Last-Session.md", 350)
    if estimate_tokens(updated_final) > last_cap:
        hygiene_notices.append(
            f"Last-Session.md exceeds cap ({estimate_tokens(updated_final)}/{last_cap} tokens)."
        )

    threads_archived = 0
    threads_path = brain.root / "Threads.md"
    t_crlf = _detect_crlf(threads_path)
    t_before_sha = _file_sha_or_empty(threads_path)
    threads_updated = ""
    overflow: list[str] = []
    if clean_threads:
        t_raw = (
            threads_path.read_text(encoding="utf-8-sig", errors="replace")
            if threads_path.is_file()
            else "# Threads\n"
        )
        t_norm = t_raw.replace("\r\n", "\n").replace("\r", "\n")
        threads_updated, overflow = _update_threads_markdown(
            t_norm,
            session_id=session_id,
            clean_threads=clean_threads,
            max_thread_entries=max_thread_entries,
        )
        threads_archived = len(overflow)

    if dry_run:
        return CheckpointResult(
            digest=digest,
            revision=next_rev,
            idempotent_noop=False,
            last_session_sha256=last_before_sha,
            threads_archived=threads_archived,
            lessons_staged=len(candidate_lessons) if lesson_store is not None else 0,
            dry_run=True,
            hygiene_notice="; ".join(hygiene_notices) if hygiene_notices else None,
        )

    last_sha = _atomic_write_verified(
        last_session_path,
        updated_final,
        preserve_crlf=use_crlf,
    )
    record_session_write(
        brain,
        session_id=session_id,
        owner=owner,
        rel_path="Last-Session.md",
        sha256_before=last_before_sha,
        sha256_after=last_sha,
        action="checkpoint",
        runtime_dir=runtime_dir,
    )

    if clean_threads and threads_updated:
        if overflow:
            stamp = to_iso_z(datetime.now(UTC)).replace(":", "-")
            archive_path = brain.root / "archive" / f"threads-{stamp}.md"
            _atomic_write_verified(
                archive_path,
                "# Archived Threads\n\n" + "\n".join(overflow) + "\n",
                preserve_crlf=t_crlf,
            )
        t_after_sha = _atomic_write_verified(
            threads_path,
            threads_updated,
            preserve_crlf=t_crlf,
        )
        record_session_write(
            brain,
            session_id=session_id,
            owner=owner,
            rel_path="Threads.md",
            sha256_before=t_before_sha,
            sha256_after=t_after_sha,
            action="checkpoint",
            runtime_dir=runtime_dir,
        )

    if clean_milestone:
        journal_path = brain.root / "Journal.md"
        j_crlf = _detect_crlf(journal_path)
        j_before_sha = _file_sha_or_empty(journal_path)
        j_raw = (
            journal_path.read_text(encoding="utf-8-sig", errors="replace")
            if journal_path.is_file()
            else "# Journal\n"
        )
        j_norm = j_raw.replace("\r\n", "\n").replace("\r", "\n").rstrip()
        date_stamp = datetime.now(UTC).strftime("%Y-%m-%d")
        entry = f"- [{date_stamp}] `{clean_milestone}`: {clean_summary}"
        if entry not in j_norm:
            j_after_sha = _atomic_write_verified(
                journal_path,
                f"{j_norm}\n{entry}\n",
                preserve_crlf=j_crlf,
            )
            record_session_write(
                brain,
                session_id=session_id,
                owner=owner,
                rel_path="Journal.md",
                sha256_before=j_before_sha,
                sha256_after=j_after_sha,
                action="checkpoint",
                runtime_dir=runtime_dir,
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
        dry_run=False,
        hygiene_notice="; ".join(hygiene_notices) if hygiene_notices else None,
    )
