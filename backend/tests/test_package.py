"""Package sanity and environment tests."""

from __future__ import annotations

import os

import app


def test_package_version() -> None:
    assert app.__version__ == "0.0.0"


def test_isolated_data_dir() -> None:
    data_dir = os.environ.get("GLADRON_DATA_DIR", "")
    assert data_dir.endswith("gladron-data")
