"""Unit tests for lean v2 wiring adapters (StudioServices, RealMapPort, RealNotifyPort)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.codemap.freshness import MapResult
from app.core.config import Settings
from app.core.ports import StudioServices
from app.core.wiring import RealMapPort, RealNotifyPort, build_studio_services
from app.notify.base import build_notification


@pytest.mark.asyncio
async def test_real_map_port_and_studio_services(tmp_path: Path) -> None:
    map_manager = MagicMock()
    expected = MapResult(
        ok=True,
        provider="builtin_ast",
        degraded=False,
        commit="abc123",
        out_dir=tmp_path,
        summary=None,
        message="ok",
    )
    map_manager.ensure_fresh = AsyncMock(return_value=expected)

    event_log = MagicMock()
    notifier = MagicMock()
    settings = Settings()

    services = build_studio_services(
        event_log=event_log,
        settings_for=lambda _pid: settings,
        map_manager=map_manager,
        repo_for=lambda _pid: tmp_path,
        notifier=notifier,
    )
    assert isinstance(services, StudioServices)
    assert isinstance(services.maps, RealMapPort)
    assert isinstance(services.notify, RealNotifyPort)
    assert services.event_log is event_log
    assert services.settings_for("p1") is settings

    result = await services.maps.ensure_fresh("p1", base_head="abc123")
    assert result == expected
    map_manager.ensure_fresh.assert_awaited_once_with(
        "p1",
        repo=tmp_path,
        checkout=tmp_path,
        base_head="abc123",
    )

    note = build_notification("plan_ready", "p1", count=2)
    services.notify.notify(note)
    notifier.notify.assert_called_once_with(note)
