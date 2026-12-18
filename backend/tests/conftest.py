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
    local_app_data = tmp_path / "localappdata"
    local_app_data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))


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


@pytest.fixture(autouse=True)
def _offline_antigravity_cli_guard(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevent unmocked Antigravity CLI subprocess calls during offline pytest runs."""
    if bool(request.config.getoption("--run-external", default=False)):
        return

    from app.core.safe_exec import safe_run
    from app.llm.providers.antigravity_cli import AntigravityCliProvider
    from app.llm.types import CompletionRequest, CompletionResponse, LLMProviderDown

    orig_list = AntigravityCliProvider.list_models
    orig_complete = AntigravityCliProvider.complete

    async def _guarded_list_models(self: AntigravityCliProvider) -> list[ModelInfo]:
        if self._runner is safe_run:
            return []
        return await orig_list(self)

    async def _guarded_complete(
        self: AntigravityCliProvider, req: CompletionRequest
    ) -> CompletionResponse:
        if self.resolve_binary() is None:
            return await orig_complete(self, req)
        if self._runner is safe_run:
            raise LLMProviderDown("Offline test guard: mock runner for AntigravityCliProvider")
        return await orig_complete(self, req)

    monkeypatch.setattr(AntigravityCliProvider, "list_models", _guarded_list_models)
    monkeypatch.setattr(AntigravityCliProvider, "complete", _guarded_complete)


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
