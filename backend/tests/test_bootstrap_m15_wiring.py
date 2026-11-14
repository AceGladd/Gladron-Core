"""Tests for M15.4a bootstrap wiring: FlightRecorder, router/middleware, hourly sync, and shared registry."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import RuntimeOverrides, create_production_app
from app.core.config import Settings, ensure_data_dirs
from app.core.flight_log import FlightRecorder
from app.core.workspace import WorkspaceRoots
from app.llm.registry import ModelRegistry
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    ProviderClient,
    Usage,
)

TEST_TOKEN = "test-bootstrap-m15-wiring-token-123456"
BASE_URL = "http://127.0.0.1:8420"


class FakeProvider(ProviderClient):
    """Deterministic test provider avoiding real network calls."""

    def __init__(self, name: str = "openai") -> None:
        self.name = name

    async def list_models(self) -> list[ModelInfo]:
        """Return empty list; catalog comes from seed/custom entries."""
        return []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Return deterministic completion response."""
        return CompletionResponse(
            text="ok",
            usage=Usage(tokens_in=1, tokens_out=1),
            model=request.model,
            provider=self.name,
        )


def test_bootstrap_wires_flight_recorder_middleware_lifespan_and_shared_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify M15.4a wiring across app.state, HTTP middleware, catalog sharing, and shutdown reports."""
    refresh_event = threading.Event()
    refresh_calls: list[tuple[ModelRegistry, bool]] = []

    async def fake_refresh(
        self: ModelRegistry,
        *,
        force: bool = False,
    ) -> dict[str, str]:
        refresh_calls.append((self, force))
        refresh_event.set()
        return {"openai": "mocked"}

    monkeypatch.setattr(ModelRegistry, "refresh", fake_refresh)

    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = RuntimeOverrides(
        provider_clients={"openai": FakeProvider()},
        token=TEST_TOKEN,
    )
    runtime, app = create_production_app(Settings(), dirs, overrides=overrides)

    assert runtime.app is app
    assert isinstance(app.state.flight_recorder, FlightRecorder)
    assert isinstance(app.state.model_registry, ModelRegistry)
    assert isinstance(app.state.workspace_roots, WorkspaceRoots)

    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}

    with TestClient(app, base_url=BASE_URL) as client:
        assert refresh_event.wait(timeout=3.0), (
            "Startup lifespan did not trigger initial ModelRegistry.refresh"
        )
        assert any(
            reg is app.state.model_registry and force is False
            for reg, force in refresh_calls
        )

        health_res = client.get("/api/health")
        assert health_res.status_code == 200

        flight_res = client.get("/api/logs/flight", headers=headers)
        assert flight_res.status_code == 200
        flight_payload = flight_res.json()
        assert "session_id" in flight_payload
        assert "entries" in flight_payload
        assert "counts_by_level" in flight_payload
        assert isinstance(flight_payload["entries"], list)

        entries = app.state.flight_recorder.list_entries(limit=500)
        categories = {entry.category for entry in entries}
        assert "lifespan.startup" in categories
        assert "llm.catalog.hourly_sync" in categories

        health_logged = [
            entry
            for entry in entries
            if entry.source == "backend"
            and entry.category == "http.request"
            and entry.detail.get("path") == "/api/health"
        ]
        assert len(health_logged) >= 1

        flight_self_logged = [
            entry
            for entry in entries
            if entry.category == "http.request"
            and entry.detail.get("path") == "/api/logs/flight"
        ]
        assert flight_self_logged == []

        custom_model = ModelInfo(
            id="claude-m15-wiring-custom",
            provider="anthropic",
            context_window=65536,
            input_price_per_mtok=1.25,
            output_price_per_mtok=5.0,
            tags=["coding"],
        )
        app.state.model_registry.register_custom_model(custom_model)

        catalog_res = client.get("/api/workers/catalog", headers=headers)
        assert catalog_res.status_code == 200
        catalog_payload = catalog_res.json()
        tools = {
            tool["tool_id"]: tool
            for tool in catalog_payload["tools"]
        }
        assert "claude_code" in tools
        claude_models = [
            model["id"]
            for model in tools["claude_code"]["available_models"]
        ]
        assert "claude-m15-wiring-custom" in claude_models

    md_report = dirs.logs / "last-session-report.md"
    json_report = dirs.logs / "last-session-report.json"
    assert md_report.is_file()
    assert json_report.is_file()

    md_text = md_report.read_text(encoding="utf-8")
    assert app.state.flight_recorder.session_id in md_text

    json_text = json_report.read_text(encoding="utf-8")
    parsed_report = json.loads(json_text)
    assert isinstance(parsed_report, dict)
    assert app.state.flight_recorder.session_id in json_text
