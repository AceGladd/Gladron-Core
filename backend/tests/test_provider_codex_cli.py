"""Tests for ChatGPT Pro Codex CLI provider and enabled_providers persistence."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.system import build_system_router
from app.core.auth import TokenAuth
from app.core.config import DEFAULT_ENABLED_PROVIDERS, Settings
from app.core.safe_exec import ExecResult
from app.llm.factory import PROVIDER_BRANDS
from app.llm.providers.codex_cli import (
    CODEX_DEFAULT_MODELS,
    CodexCliProvider,
    build_codex_command,
    has_codex_session_auth,
    read_codex_configured_model,
)
from app.llm.registry import ModelRegistry
from app.llm.types import CompletionRequest, LLMAuthError, LLMMessage
from app.workers.cli_catalog import list_cli_catalog


def test_build_codex_command_readonly_and_full_auto(tmp_path: Path) -> None:
    out_file = tmp_path / "last.txt"
    cmd_ro = build_codex_command(
        binary="codex",
        output_file=out_file,
        model="gpt-5.3-codex",
        cwd=tmp_path,
        mode="readonly",
    )
    assert cmd_ro[:4] == ["codex", "exec", "--skip-git-repo-check", "--output-last-message"]
    assert "--model" in cmd_ro
    assert "gpt-5.3-codex" in cmd_ro
    assert "--sandbox" in cmd_ro
    assert "read-only" in cmd_ro
    assert cmd_ro[-1] == "-"

    cmd_auto = build_codex_command(
        binary="codex",
        output_file=out_file,
        model=None,
        cwd=None,
        mode="full-auto",
    )
    assert "--full-auto" in cmd_auto
    assert "--sandbox" not in cmd_auto
    assert cmd_auto[-1] == "-"


def test_has_codex_session_auth_and_configured_model(tmp_path: Path) -> None:
    assert has_codex_session_auth(tmp_path) is False
    assert read_codex_configured_model(tmp_path) is None

    (tmp_path / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": "tok_123"}}),
        encoding="utf-8",
    )
    (tmp_path / "config.toml").write_text('model = "gpt-5.3-codex"\n', encoding="utf-8")

    assert has_codex_session_auth(tmp_path) is True
    assert read_codex_configured_model(tmp_path) == "gpt-5.3-codex"


@pytest.mark.asyncio
async def test_codex_provider_list_models_and_complete(tmp_path: Path) -> None:
    provider = CodexCliProvider(binary="codex", default_cwd=tmp_path)
    models = await provider.list_models()
    assert len(models) >= len(CODEX_DEFAULT_MODELS)
    assert any(m.id == "gpt-5.3-codex" and m.provider == "codex_cli" for m in models)

    def _fake_safe_run(args: list[str], **kwargs: object) -> ExecResult:
        out_idx = args.index("--output-last-message") + 1
        Path(args[out_idx]).write_text("hello from codex pro", encoding="utf-8")
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.12,
        )

    with (
        patch("app.llm.providers.codex_cli.resolve_codex_binary", return_value="codex"),
        patch("app.llm.providers.codex_cli.safe_run", side_effect=_fake_safe_run),
    ):
        resp = await provider.complete(
            CompletionRequest(
                model="gpt-5.3-codex",
                messages=[LLMMessage(role="user", content="Say hi")],
            )
        )
    assert resp.text == "hello from codex pro"
    assert resp.provider == "codex_cli"
    assert resp.usage.tokens_in > 0


@pytest.mark.asyncio
async def test_codex_provider_auth_error_on_unauthenticated_exit(tmp_path: Path) -> None:
    provider = CodexCliProvider(binary="codex", default_cwd=tmp_path)
    fail_res = ExecResult(
        args=("codex", "exec"),
        returncode=1,
        stdout="",
        stderr="Not logged in. Please run `codex login`.",
        timed_out=False,
        truncated=False,
        duration_s=0.05,
    )
    with (
        patch("app.llm.providers.codex_cli.resolve_codex_binary", return_value="codex"),
        patch("app.llm.providers.codex_cli.safe_run", return_value=fail_res),
        pytest.raises(LLMAuthError),
    ):
        await provider.complete(
            CompletionRequest(
                model="gpt-5.3-codex",
                messages=[LLMMessage(role="user", content="Ping")],
            )
        )


def test_codex_registered_in_brands_and_cli_catalog(tmp_path: Path) -> None:
    brand_ids = {b.id for b in PROVIDER_BRANDS}
    assert "codex_cli" in brand_ids
    codex_brand = next(b for b in PROVIDER_BRANDS if b.id == "codex_cli")
    assert codex_brand.keyless is True
    assert codex_brand.local is False

    registry = ModelRegistry(cache_path=tmp_path / "models_cache.json", providers={})
    entries = list_cli_catalog(registry)
    codex_entry = next(e for e in entries if e.tool_id == "codex")
    assert codex_entry.auth_mode == "session_quota"
    assert codex_entry.requires_api_key is False
    assert codex_entry.default_model == "gpt-5.3-codex"
    assert any(m.provider == "codex_cli" for m in codex_entry.available_models)


def test_system_preferences_persists_enabled_providers(tmp_path: Path) -> None:
    state = [Settings()]
    assert tuple(state[0].enabled_providers) == DEFAULT_ENABLED_PROVIDERS

    def _save(updates: dict[str, object]) -> Settings:
        state[0] = state[0].model_copy(update=updates)
        return state[0]

    auth = TokenAuth()
    app = FastAPI()
    app.include_router(
        build_system_router(
            token_auth=auth,
            repo_root=tmp_path,
            settings_store=lambda: state[0],
            save_preferences=_save,
        )
    )
    client = TestClient(app, base_url=f"http://127.0.0.1:{state[0].api_port}")
    headers = {"Authorization": f"Bearer {auth.token}"}

    r0 = client.get("/api/system/preferences", headers=headers)
    assert r0.status_code == 200
    assert r0.json()["enabled_providers"] == ["antigravity_cli", "gemini"]

    r1 = client.put(
        "/api/system/preferences",
        headers=headers,
        json={"enabled_providers": ["antigravity_cli", "gemini", "codex_cli"]},
    )
    assert r1.status_code == 200
    assert r1.json()["enabled_providers"] == ["antigravity_cli", "gemini", "codex_cli"]

    r2 = client.put(
        "/api/system/preferences",
        headers=headers,
        json={"enabled_providers": ["antigravity_cli", "gemini"]},
    )
    assert r2.status_code == 200
    assert r2.json()["enabled_providers"] == ["antigravity_cli", "gemini"]
