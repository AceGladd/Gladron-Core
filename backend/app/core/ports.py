"""Slim v2 outbound port Protocols shared across kept Gladron subsystems."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.codemap.freshness import MapResult
from app.core.config import Settings
from app.core.event_log import EventLog
from app.notify.base import Notification

__all__ = [
    "BranchInfo",
    "MapPort",
    "NotifyPort",
    "StudioServices",
]


@dataclass(frozen=True, slots=True)
class BranchInfo:
    """Git branch and worktree metadata for a repository checkout."""

    branch: str
    worktree: Path
    checkpoint_tag: str
    base_sha: str


class MapPort(Protocol):
    """Port for code map freshness checks and refreshes."""

    async def ensure_fresh(self, project_id: str, *, base_head: str) -> MapResult: ...


class NotifyPort(Protocol):
    """Port for desktop notifications."""

    def notify(self, notification: Notification) -> None: ...


@dataclass(frozen=True, slots=True)
class StudioServices:
    """Slim v2 service container for non-orchestration studio operations."""

    event_log: EventLog
    settings_for: Callable[[str], Settings]
    maps: MapPort
    notify: NotifyPort
