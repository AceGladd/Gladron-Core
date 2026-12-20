"""Concrete v2 wiring adapters for CodeMap freshness and desktop notifications."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from app.codemap.freshness import MapManager, MapResult
from app.core.config import Settings
from app.core.event_log import EventLog
from app.core.ports import MapPort, NotifyPort, StudioServices
from app.notify.base import Notification, Notifier

__all__ = [
    "RealMapPort",
    "RealNotifyPort",
    "build_studio_services",
]


class RealMapPort(MapPort):
    """Adapter delegating code map freshness checks to MapManager."""

    def __init__(
        self,
        map_manager: MapManager,
        *,
        repo_for: Callable[[str], Path],
    ) -> None:
        self._map_manager = map_manager
        self._repo_for = repo_for

    async def ensure_fresh(self, project_id: str, *, base_head: str) -> MapResult:
        repo = self._repo_for(project_id)
        return await self._map_manager.ensure_fresh(
            project_id,
            repo=repo,
            checkout=repo,
            base_head=base_head,
        )


class RealNotifyPort(NotifyPort):
    """Adapter wrapping a concrete Notifier implementation."""

    def __init__(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def notify(self, notification: Notification) -> None:
        self._notifier.notify(notification)


def build_studio_services(
    *,
    event_log: EventLog,
    settings_for: Callable[[str], Settings],
    map_manager: MapManager,
    repo_for: Callable[[str], Path],
    notifier: Notifier,
) -> StudioServices:
    """Build the slim v2 StudioServices container for kept subsystems."""
    return StudioServices(
        event_log=event_log,
        settings_for=settings_for,
        maps=RealMapPort(map_manager, repo_for=repo_for),
        notify=RealNotifyPort(notifier),
    )
