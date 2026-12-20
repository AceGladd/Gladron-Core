"""Tests for lean v2 composition root, runtime lifespan, and loopback guards."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.__main__ import assert_loopback
from app.api.static import UI_CSP
from app.bootstrap import (
    Runtime,
    RuntimeOverrides,
    build_runtime,
    create_production_app,
    runtime_lifespan,
)
from app.core.config import Settings, ensure_data_dirs
from app.core.errors import ConfigError
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    ProviderClient,
    Usage,
)


class FakeProvider(ProviderClient):
    """Deterministic in-memory provider client for tests."""

    def __init__(self, name: str = "fake") -> None:
        self.name = name

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                id="fake-model",
                provider=self.name,
                context_window=8192,
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
            )
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="fake response",
            usage=Usage(tokens_in=10, tokens_out=10),
            model=request.model,
            provider=self.name,
        )


def _make_overrides(token: str = "") -> RuntimeOverrides:
    effective_token = token or ("t" * 32)
    return RuntimeOverrides(
        provider_clients={"test-provider": FakeProvider()},
        adapters={},
        token=effective_token,
    )


def test_build_runtime_constructs_lean_v2_runtime_without_network(tmp_path: Path) -> None:
    dirs = ensure_data_dirs(tmp_path / "data")
    rt = build_runtime(
        Settings(allowed_project_roots=[str(tmp_path)]),
        dirs,
        overrides=_make_overrides(),
    )
    assert isinstance(rt, Runtime)
    assert rt.token_auth.token == "t" * 32
    assert rt.services is not None
    assert rt.session_factory is not None
    assert callable(rt.doctor_runner)

    paths = set(rt.app.openapi()["paths"].keys())
    assert "/api/health" in paths
    assert "/api/projects" in paths
    assert "/api/projects/{pid}/events" in paths
    assert "/api/llm/catalog" in paths
    assert "/api/doctor" in paths
    # Retired v1 routes must NOT be mounted
    assert not any(p.startswith("/api/projects/{pid}/chats") for p in paths)
    assert not any(p.startswith("/api/workers") for p in paths)
    assert not any(p.startswith("/api/projects/{pid}/command") for p in paths)


def test_build_runtime_reads_session_token_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_tok = "env-session-token-with-sufficient-length-123"
    monkeypatch.setenv("GLADRON_SESSION_TOKEN", env_tok)
    dirs = ensure_data_dirs(tmp_path / "data")
    rt = build_runtime(
        Settings(allowed_project_roots=[str(tmp_path)]),
        dirs,
        overrides=RuntimeOverrides(provider_clients={"test-provider": FakeProvider()}, adapters={}),
    )
    assert rt.token_auth.token == env_tok


def test_assert_loopback_rejects_non_loopback_hosts() -> None:
    assert_loopback("127.0.0.1")
    assert_loopback("localhost")
    with pytest.raises(ConfigError):
        assert_loopback(".".join(("0", "0", "0", "0")))


def test_production_app_lifespan_and_static_csp(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><body>Gladron v2</body></html>", encoding="utf-8")
    dirs = ensure_data_dirs(tmp_path / "data")
    overrides = RuntimeOverrides(
        provider_clients={"test-provider": FakeProvider()},
        adapters={},
        token="test-secret-token-32-chars-long!",
        frontend_dist=dist,
    )
    rt, app = create_production_app(Settings(allowed_project_roots=[str(tmp_path)]), dirs, overrides)
    with TestClient(app, base_url="http://127.0.0.1:8420") as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        idx = client.get("/")
        assert idx.status_code == 200
        assert idx.headers["content-security-policy"] == UI_CSP

    async def _exercise_lifespan() -> None:
        async with runtime_lifespan(rt):
            return

    asyncio.run(_exercise_lifespan())
