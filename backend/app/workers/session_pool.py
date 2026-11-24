"""Warm module-scoped worker session pool with deterministic hard-reset boundaries (V7-P4)."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel

__all__ = [
    "DEFAULT_CONTEXT_RESET_TOKENS",
    "DEFAULT_IDLE_TTL_S",
    "DEFAULT_MAX_POOL_SIZE",
    "DEFAULT_MAX_SESSION_TURNS",
    "CompactResetPacket",
    "WarmSessionPool",
    "WarmSessionRecord",
]

DEFAULT_CONTEXT_RESET_TOKENS: Final[int] = 48_000
DEFAULT_MAX_SESSION_TURNS: Final[int] = 8
DEFAULT_IDLE_TTL_S: Final[float] = 240.0  # Strictly < 4.5 min to align with provider KV cache TTL
DEFAULT_MAX_POOL_SIZE: Final[int] = 2


class WarmSessionRecord(FrozenModel):
    """Active warm session metadata scoped strictly to one (project_id, module_or_chat_key)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    project_id: str
    scope_key: str
    tool_id: str
    model_id: str = ""
    mode: str = "auto"
    repo_root: str = ""
    command: tuple[str, ...] = ()
    turns_used: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_used_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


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
        idle_ttl_s: float = DEFAULT_IDLE_TTL_S,
        max_pool_size: int = DEFAULT_MAX_POOL_SIZE,
    ) -> None:
        self._threshold = max(1_000, context_reset_threshold)
        self._max_turns = max(1, max_session_turns)
        self._idle_ttl_s = max(1.0, idle_ttl_s)
        self._max_pool_size = max(1, max_pool_size)
        self._lock = threading.Lock()
        self._sessions: dict[tuple[str, str], WarmSessionRecord] = {}
        self._last_scope_by_project: dict[str, str] = {}

    def _is_expired(self, rec: WarmSessionRecord, now: datetime) -> bool:
        return (now - rec.last_used_at).total_seconds() > self._idle_ttl_s

    def evict_idle(self, *, now: datetime | None = None) -> int:
        """Evict all warm sessions idle longer than `idle_ttl_s` (<4.5m cache TTL)."""
        ref = now if now is not None else datetime.now(UTC)
        with self._lock:
            expired = [k for k, v in self._sessions.items() if self._is_expired(v, ref)]
            for k in expired:
                self._sessions.pop(k, None)
            return len(expired)

    def shutdown_all(self) -> int:
        """Cleanly evict all pooled sessions on app exit or project switch."""
        with self._lock:
            count = len(self._sessions)
            self._sessions.clear()
            self._last_scope_by_project.clear()
            return count

    def acquire(
        self,
        project_id: str,
        *,
        model_id: str,
        mode: str = "accept-edits",
        repo_root: Path | None = None,
        binary: str = "agy",
        now: datetime | None = None,
    ) -> tuple[WarmSessionRecord, bool]:
        """Acquire or spawn a warm persistent stream-json session with TTL & LRU pool cap."""
        ref = now if now is not None else datetime.now(UTC)
        eff_mode = "accept-edits" if mode in ("accept-edits", "auto") else "plan"
        scope_key = f"{model_id}:{eff_mode}"
        cmd: list[str] = [
            binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mode",
            eff_mode,
        ]
        if model_id.strip():
            cmd.extend(["--model", model_id.strip()])
        if repo_root is not None:
            cmd.extend(["--add-dir", str(repo_root)])

        with self._lock:
            expired_keys = [k for k, v in self._sessions.items() if self._is_expired(v, ref)]
            for k in expired_keys:
                self._sessions.pop(k, None)

            existing = self._sessions.get((project_id, scope_key))
            if existing is not None and (
                existing.total_tokens <= self._threshold
                and existing.turns_used < self._max_turns
            ):
                touched = existing.model_copy(update={"last_used_at": ref})
                self._sessions[(project_id, scope_key)] = touched
                return touched, True

            # Enforce max_pool_size via oldest last_used_at eviction
            while len(self._sessions) >= self._max_pool_size:
                oldest_key = min(
                    self._sessions,
                    key=lambda k: self._sessions[k].last_used_at,
                )
                self._sessions.pop(oldest_key, None)

            new_rec = WarmSessionRecord(
                session_id=f"warm-{uuid.uuid4().hex[:12]}",
                project_id=project_id,
                scope_key=scope_key,
                tool_id="antigravity_cli",
                model_id=model_id,
                mode=eff_mode,
                repo_root=str(repo_root) if repo_root is not None else "",
                command=tuple(cmd),
                turns_used=0,
                total_tokens=0,
                created_at=ref,
                last_used_at=ref,
            )
            self._sessions[(project_id, scope_key)] = new_rec
            return new_rec, False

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
