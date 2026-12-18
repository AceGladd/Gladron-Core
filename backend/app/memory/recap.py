"""Deterministic 0-LLM Brain Daily Recap generator (AvenoxBeyin V3.19-V3.22)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from pydantic import ConfigDict, Field

from app.core.ids import to_iso_z
from app.core.types import FrozenModel
from app.memory.brain_hygiene import check_brain_hygiene_notices
from app.memory.brain_store import BrainStore
from app.memory.checkpoint import SessionWriteRecord, list_session_writes
from app.memory.lesson_store import LessonStore, LessonUsageSummary
from app.memory.passage_retriever import is_private_or_untrusted_note

__all__ = [
    "BrainRecapReport",
    "generate_brain_recap",
]


class BrainRecapReport(FrozenModel):
    """Read-only deterministic recap of recent Brain activity, open threads, and hygiene."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at: str = Field(default_factory=lambda: to_iso_z(datetime.now(UTC)))
    days: int = Field(default=1, ge=1, le=30)
    recent_sessions: list[str] = Field(default_factory=list)
    open_threads: list[str] = Field(default_factory=list)
    session_writes: list[SessionWriteRecord] = Field(default_factory=list)
    confirmed_lessons: int = Field(default=0, ge=0)
    candidate_lessons: int = Field(default=0, ge=0)
    usage: LessonUsageSummary = Field(default_factory=LessonUsageSummary)
    hygiene_notices: list[str] = Field(default_factory=list)
    incomplete_checks: list[str] = Field(default_factory=list)


def generate_brain_recap(
    brain: BrainStore,
    repo_root: Path,
    *,
    lesson_store: LessonStore | None = None,
    days: int = 1,
) -> BrainRecapReport:
    """Compile a strictly read-only, privacy-filtered recap without modifying any Brain files."""
    clamped_days = max(1, min(30, int(days)))
    recent_sessions: list[str] = []
    open_threads: list[str] = []
    incomplete_checks: list[str] = []

    last_session_path = brain.root / "Last-Session.md"
    if last_session_path.is_file():
        try:
            raw = last_session_path.read_text(encoding="utf-8-sig")
            if not is_private_or_untrusted_note(raw):
                for ln in raw.splitlines():
                    stripped = ln.strip()
                    if stripped.startswith(("### Session ", "- Summary:", "- [")):
                        recent_sessions.append(stripped)
        except (OSError, UnicodeDecodeError):
            incomplete_checks.append("Last-Session.md could not be read.")

    threads_path = brain.root / "Threads.md"
    if threads_path.is_file():
        try:
            raw = threads_path.read_text(encoding="utf-8-sig")
            if not is_private_or_untrusted_note(raw):
                in_closed = False
                for ln in raw.splitlines():
                    stripped = ln.strip()
                    if stripped.lower().startswith("## closed"):
                        in_closed = True
                        continue
                    if stripped.startswith("## "):
                        in_closed = False
                        continue
                    if not in_closed and stripped.startswith("- "):
                        open_threads.append(stripped[2:].strip())
        except (OSError, UnicodeDecodeError):
            incomplete_checks.append("Threads.md could not be read.")

    writes = list_session_writes(brain, days=clamped_days)
    hygiene_notices = check_brain_hygiene_notices(brain)

    confirmed_cnt = 0
    candidate_cnt = 0
    usage = LessonUsageSummary()
    store = lesson_store
    if store is None:
        try:
            store = LessonStore(brain.root, repo_root)
        except Exception:
            incomplete_checks.append("LessonStore could not be opened.")
            store = None
    if store is not None:
        try:
            all_lessons = store.list_lessons()
            confirmed_cnt = sum(1 for r in all_lessons if r.status == "confirmed")
            candidate_cnt = sum(1 for r in all_lessons if r.status == "candidate")
            usage = store.usage_summary(window_days=max(clamped_days, 30))
        except Exception:
            incomplete_checks.append("LessonStore summary could not be computed.")

    return BrainRecapReport(
        days=clamped_days,
        recent_sessions=recent_sessions[-12:],
        open_threads=open_threads[-20:],
        session_writes=writes[-30:],
        confirmed_lessons=confirmed_cnt,
        candidate_lessons=candidate_cnt,
        usage=usage,
        hygiene_notices=hygiene_notices,
        incomplete_checks=incomplete_checks,
    )
