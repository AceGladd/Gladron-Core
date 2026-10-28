"""Pytest configuration and shared fixtures for backend tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "gladron-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))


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
