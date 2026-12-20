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
def _offline_cli_provider_guard(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevent unmocked local CLI subprocess calls during offline pytest runs."""
    if bool(request.config.getoption("--run-external", default=False)):
        return

    import app.llm.cli_backends as cli_backends_mod
    import app.llm.providers.codex_cli as codex_mod
    from app.core.safe_exec import safe_run
    from app.llm.cli_backends import ClaudeCliProvider
    from app.llm.providers.codex_cli import CodexCliProvider
    from app.llm.types import CompletionRequest, CompletionResponse, LLMProviderDown

    orig_codex_complete = CodexCliProvider.complete
    orig_claude_complete = ClaudeCliProvider.complete

    async def _guarded_codex_complete(
        self: CodexCliProvider, req: CompletionRequest
    ) -> CompletionResponse:
        if getattr(codex_mod, "safe_run", None) is safe_run:
            raise LLMProviderDown("Offline test guard: mock safe_run for CodexCliProvider")
        return await orig_codex_complete(self, req)

    async def _guarded_claude_complete(
        self: ClaudeCliProvider, req: CompletionRequest
    ) -> CompletionResponse:
        if getattr(cli_backends_mod, "safe_run", None) is safe_run:
            raise LLMProviderDown("Offline test guard: mock safe_run for ClaudeCliProvider")
        return await orig_claude_complete(self, req)

    monkeypatch.setattr(CodexCliProvider, "complete", _guarded_codex_complete)
    monkeypatch.setattr(ClaudeCliProvider, "complete", _guarded_claude_complete)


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
