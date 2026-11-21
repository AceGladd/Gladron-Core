"""Warm module-scoped worker session pool with deterministic hard-reset boundaries (V7-P4)."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime
from typing import Final

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel

__all__ = [
    "DEFAULT_CONTEXT_RESET_TOKENS",
    "DEFAULT_MAX_SESSION_TURNS",
    "CompactResetPacket",
    "WarmSessionPool",
    "WarmSessionRecord",
]

DEFAULT_CONTEXT_RESET_TOKENS: Final[int] = 48_000
DEFAULT_MAX_SESSION_TURNS: Final[int] = 8


class WarmSessionRecord(FrozenModel):
    """Active warm session metadata scoped strictly to one (project_id, module_or_chat_key)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    project_id: str
    scope_key: str
    tool_id: str
    turns_used: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CompactResetPacket(FrozenModel):
    """Compact handoff packet emitted when a warm session hard-resets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    previous_session_id: str
    reason: str
    current_diff_summary: str = ""
    failing_check: str = ""
    sliced_log: str = ""


class WarmSessionPool:
    """Tracks warm module sessions across retries and hard-resets at module/token/turn boundaries."""

    def __init__(
        self,
        *,
        context_reset_threshold: int = DEFAULT_CONTEXT_RESET_TOKENS,
        max_session_turns: int = DEFAULT_MAX_SESSION_TURNS,
    ) -> None:
        self._threshold = max(1_000, context_reset_threshold)
        self._max_turns = max(1, max_session_turns)
        self._lock = threading.Lock()
        self._sessions: dict[tuple[str, str], WarmSessionRecord] = {}
        self._last_scope_by_project: dict[str, str] = {}

    def get(self, project_id: str, scope_key: str) -> WarmSessionRecord | None:
        with self._lock:
            return self._sessions.get((project_id, scope_key))

    def get_or_start(
        self,
        project_id: str,
        scope_key: str,
        *,
        tool_id: str,
        session_id: str | None = None,
    ) -> tuple[WarmSessionRecord, bool]:
        """Return (record, is_reused). Hard-resets previous scope if project switched modules."""
        with self._lock:
            prev_scope = self._last_scope_by_project.get(project_id)
            if prev_scope is not None and prev_scope != scope_key:
                self._sessions.pop((project_id, prev_scope), None)
            self._last_scope_by_project[project_id] = scope_key

            existing = self._sessions.get((project_id, scope_key))
            if existing is not None and existing.tool_id == tool_id:
                if (
                    existing.total_tokens <= self._threshold
                    and existing.turns_used < self._max_turns
                ):
                    return existing, True
                # Exceeded threshold or turns -> hard-reset
                self._sessions.pop((project_id, scope_key), None)

            new_rec = WarmSessionRecord(
                session_id=session_id or f"warm-{uuid.uuid4().hex[:12]}",
                project_id=project_id,
                scope_key=scope_key,
                tool_id=tool_id,
                turns_used=0,
                total_tokens=0,
                created_at=datetime.now(UTC),
            )
            self._sessions[(project_id, scope_key)] = new_rec
            return new_rec, False

    def record_turn(
        self,
        project_id: str,
        scope_key: str,
        *,
        tokens_added: int,
    ) -> WarmSessionRecord | None:
        with self._lock:
            rec = self._sessions.get((project_id, scope_key))
            if rec is None:
                return None
            updated = rec.model_copy(
                update={
                    "turns_used": rec.turns_used + 1,
                    "total_tokens": rec.total_tokens + max(0, tokens_added),
                }
            )
            self._sessions[(project_id, scope_key)] = updated
            return updated

    def should_reset(self, project_id: str, scope_key: str) -> tuple[bool, str]:
        with self._lock:
            rec = self._sessions.get((project_id, scope_key))
            if rec is None:
                return False, "no_session"
            if rec.total_tokens > self._threshold:
                return True, f"token_threshold_exceeded({rec.total_tokens}>{self._threshold})"
            if rec.turns_used >= self._max_turns:
                return True, f"max_turns_reached({rec.turns_used}>={self._max_turns})"
            return False, "healthy"

    def hard_reset(
        self,
        project_id: str,
        scope_key: str,
        *,
        reason: str,
        current_diff_summary: str = "",
        failing_check: str = "",
        sliced_log: str = "",
    ) -> CompactResetPacket | None:
        with self._lock:
            rec = self._sessions.pop((project_id, scope_key), None)
            if rec is None:
                return None
            return CompactResetPacket(
                previous_session_id=rec.session_id,
                reason=reason,
                current_diff_summary=current_diff_summary[:1_200],
                failing_check=failing_check[:400],
                sliced_log=sliced_log[:2_000],
            )
