"""Shared fixtures and layout for security attack test suites (M13.2)."""

from __future__ import annotations

import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.routing import Mount, WebSocketRoute
from starlette.testclient import TestClient

from app.bootstrap import (
    Runtime,
    create_production_app,
)
from app.core.config import DataDirs, Settings, ensure_data_dirs, load_settings


def all_routes(app_or_router: Any, prefix: str = "") -> list[tuple[str, str]]:
    """Recursively enumerate all HTTP and WebSocket routes on an application or router.

    Handles standard Starlette Route/WebSocketRoute, FastAPI APIRoute,
    and FastAPI _IncludedRouter wrappers.
    """
    results: list[tuple[str, str]] = []
    routes = getattr(app_or_router, "routes", [])

    for r in routes:
        r_type = type(r).__name__
        if r_type == "_IncludedRouter":
            sub_prefix = prefix + getattr(r.include_context, "prefix", "")
            results.extend(all_routes(r.original_router, sub_prefix))
        elif isinstance(r, Mount):
            sub_prefix = prefix + r.path
            results.extend(all_routes(r.app, sub_prefix))
        elif isinstance(r, WebSocketRoute) or r_type == "WebSocketRoute":
            full_path = prefix + getattr(r, "path", "")
            results.append(("WS", full_path))
        elif hasattr(r, "methods") and hasattr(r, "path"):
            full_path = prefix + getattr(r, "path", "")
            methods = sorted(getattr(r, "methods", []) or [])
            results.extend((m, full_path) for m in methods if m != "HEAD")
        elif hasattr(r, "path"):
            full_path = prefix + getattr(r, "path", "")
            results.append(("GET", full_path))

    return sorted(set(results))


@pytest.fixture
def security_temp_dir() -> Generator[Path, None, None]:
    """Provide a fresh temporary directory path with cleanup."""
    with tempfile.TemporaryDirectory() as td:
        yield Path(td)


@pytest.fixture
def security_dirs(security_temp_dir: Path) -> DataDirs:
    """Provide isolated data directories inside a fresh temporary directory."""
    data_dir = security_temp_dir / "gladron-data"
    return ensure_data_dirs(data_dir)


@pytest.fixture
def security_settings(security_dirs: DataDirs) -> Settings:
    """Provide loaded settings pointing to isolated test data directories."""
    return load_settings(security_dirs.settings_path)


@pytest.fixture
def security_runtime_and_app(
    security_settings: Settings,
    security_dirs: DataDirs,
) -> Generator[tuple[Runtime, FastAPI], None, None]:
    """Build the production runtime and attached FastAPI application with engine disposal."""
    runtime, app = create_production_app(security_settings, security_dirs)
    yield runtime, app
    # Clean up database connection to prevent Windows file locking issues
    if hasattr(runtime.services, "session_factory") and hasattr(
        runtime.services.session_factory, "kw"
    ):
        engine = runtime.services.session_factory.kw.get("bind")
        if engine is not None and hasattr(engine, "dispose"):
            engine.dispose()


@pytest.fixture
def app(security_runtime_and_app: tuple[Runtime, FastAPI]) -> FastAPI:
    """Return the FastAPI application instance."""
    return security_runtime_and_app[1]


@pytest.fixture
def runtime(security_runtime_and_app: tuple[Runtime, FastAPI]) -> Runtime:
    """Return the assembled production Runtime instance."""
    return security_runtime_and_app[0]


@pytest.fixture
def token(runtime: Runtime) -> str:
    """Return the authentic bearer token configured for the runtime."""
    return runtime.token_auth.token


@pytest.fixture
def anon_client(app: FastAPI) -> Generator[TestClient, None, None]:
    """Provide an unauthenticated TestClient targeting the application."""
    with TestClient(app, base_url="http://127.0.0.1:8420") as client:
        yield client


@pytest.fixture
def authed_client(app: FastAPI, token: str) -> Generator[TestClient, None, None]:
    """Provide an authenticated TestClient pre-configured with the bearer token."""
    with TestClient(
        app,
        base_url="http://127.0.0.1:8420",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


def pytest_configure(config: pytest.Config) -> None:
    """Disable cov-fail-under enforcement when running isolated security suites."""
    if hasattr(config.option, "cov_fail_under"):
        config.option.cov_fail_under = None
    cov_plugin = config.pluginmanager.get_plugin("_cov")
    if cov_plugin is not None and hasattr(cov_plugin, "options"):
        cov_plugin.options.cov_fail_under = None

