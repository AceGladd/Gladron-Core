"""Pytest configuration and shared fixtures for backend tests."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from app.llm.registry import ModelRegistry
    from app.llm.types import ModelInfo


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "gladron-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))


@pytest.fixture(autouse=True)
def _offline_model_registry_guard(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevent unmocked OpenRouter catalog network sockets during offline test runs."""
    if bool(request.config.getoption("--run-external", default=False)):
        return

    from app.llm.registry import ModelRegistry

    original = ModelRegistry._fetch_openrouter_public

    async def _guarded_fetch_openrouter_public(
        self: ModelRegistry,
        now: float,
        fetched_at: dict[str, float],
        *,
        force: bool,
    ) -> dict[str, list[ModelInfo]]:
        if self._http_transport is None:
            return {}
        return await original(self, now, fetched_at, force=force)

    monkeypatch.setattr(
        ModelRegistry,
        "_fetch_openrouter_public",
        _guarded_fetch_openrouter_public,
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-external",
        action="store_true",
        default=False,
        help="Run tests that require real external tools or network",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip_windows = pytest.mark.skip(reason="Windows only")
    skip_external = pytest.mark.skip(reason="needs --run-external")
    run_external = bool(config.getoption("--run-external", default=False))

    for item in items:
        if sys.platform != "win32" and "windows_only" in item.keywords:
            item.add_marker(skip_windows)
        if not run_external and "external" in item.keywords:
            item.add_marker(skip_external)
