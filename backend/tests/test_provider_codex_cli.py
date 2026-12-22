"""Tests for ChatGPT Pro Codex CLI provider and enabled_providers persistence."""

from __future__ import annotations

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
    CodexCliProvider,
    _catalog_entries,
    build_codex_command,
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
        model="gpt-6.2-sol",
        cwd=tmp_path,
        mode="readonly",
    )
    assert cmd_ro[:7] == [
        "codex",
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "-o",
    ]
    assert "--model" in cmd_ro
    assert "gpt-6.2-sol" in cmd_ro
    assert cmd_ro[-1] == "--json"

    cmd_prompt = build_codex_command(
        binary="codex",
        output_file=out_file,
        prompt="hello",
        model=None,
        cwd=None,
        mode="readonly",
    )
    assert cmd_prompt[cmd_prompt.index("--sandbox") + 1] == "read-only"
    assert cmd_prompt[-1] == "hello"


def test_read_configured_model(tmp_path: Path) -> None:
    assert read_codex_configured_model(tmp_path) is None
    (tmp_path / "config.toml").write_text('model = "configured-model"\n', encoding="utf-8")
    assert read_codex_configured_model(tmp_path) == "configured-model"


def test_codex_catalog_uses_only_reported_models_and_efforts() -> None:
    models = _catalog_entries([
        {
            "model": "gpt-6.2-astra",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low"},
                {"reasoningEffort": "high"},
                {"reasoningEffort": 'invalid"effort'},
            ],
            "defaultReasoningEffort": "high",
        },
        {"model": "plain-model"},
        {"model": "hidden-model", "hidden": True},
    ])
    assert [m.id for m in models] == ["gpt-6.2-astra:high", "gpt-6.2-astra:low", "plain-model"]


@pytest.mark.asyncio
async def test_codex_login_uses_cli_status_for_chatgpt_session(tmp_path: Path) -> None:
    provider = CodexCliProvider(default_cwd=tmp_path)
    with (
        patch("app.llm.providers.codex_cli.resolve_codex_binary", return_value="codex.exe"),
        patch("app.llm.providers.codex_cli.safe_run") as run,
    ):
        run.return_value = ExecResult(
            args=("codex.exe", "login", "status"), returncode=0,
            stdout="Logged in using ChatGPT", stderr="", duration_s=0.1,
            timed_out=False, truncated=False,
        )
        assert await provider.health_check() is True
        assert provider.is_available() is True
        assert run.call_count == 1
        assert run.call_args.args[0] == ["codex.exe", "login", "status"]
        run.return_value = ExecResult(
            args=("codex.exe", "login", "status"), returncode=0,
            stdout="Logged in using an API key", stderr="", duration_s=0.1,
            timed_out=False, truncated=False,
        )
        assert await provider.health_check() is False
        assert provider.is_available() is False


@pytest.mark.asyncio
async def test_codex_provider_routes_model_effort_and_edit_sandbox(tmp_path: Path) -> None:
    provider = CodexCliProvider(binary="codex", default_cwd=tmp_path)

    def _fake_safe_run(args: list[str], **kwargs: object) -> ExecResult:
        assert args[args.index("--model") + 1] == "gpt-6.2-astra"
        assert args[args.index("-c") + 1] == 'model_reasoning_effort="high"'
        assert args[args.index("--sandbox") + 1] == "read-only"
        assert "--ephemeral" in args
        assert kwargs["cwd"] == tmp_path
        out_idx = args.index("-o") + 1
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
                model="gpt-6.2-astra:high",
                messages=[LLMMessage(role="user", content="Say hi")],
                cwd=tmp_path,
                execution_mode="accept-edits",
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
    assert codex_entry.default_model == "gpt-6.2-sol"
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
    assert r0.json()["enabled_providers"] == ["gemini", "codex_cli", "claude_cli"]

    r1 = client.put(
        "/api/system/preferences",
        headers=headers,
        json={"enabled_providers": ["gemini", "codex_cli"]},
    )
    assert r1.status_code == 200
    assert r1.json()["enabled_providers"] == ["gemini", "codex_cli"]

    r2 = client.put(
        "/api/system/preferences",
        headers=headers,
        json={"enabled_providers": ["gemini", "codex_cli", "claude_cli"]},
    )
    assert r2.status_code == 200
    assert r2.json()["enabled_providers"] == ["gemini", "codex_cli", "claude_cli"]


@pytest.mark.asyncio
async def test_codex_strict_schema_and_stdin_for_large_prompts(tmp_path: Path) -> None:
    import json

    from app.audit.phase_b import _PHASE_B_JSON_SCHEMA, _SKEPTIC_JSON_SCHEMA
    from app.llm.providers.codex_cli import _normalize_codex_strict_schema

    for raw_schema in (_PHASE_B_JSON_SCHEMA, _SKEPTIC_JSON_SCHEMA):
        norm = _normalize_codex_strict_schema(raw_schema)
        assert isinstance(norm, dict)
        assert norm["additionalProperties"] is False
        assert isinstance(norm["properties"], dict)
        assert set(norm["required"]) == set(norm["properties"].keys())

    provider = CodexCliProvider(binary="codex", default_cwd=tmp_path)
    captured_schema: list[dict[str, object]] = []
    captured_stdin: list[object] = []
    captured_cwd: list[object] = []
    captured_args: list[list[str]] = []

    def _fake_safe_run(args: list[str], **kwargs: object) -> ExecResult:
        assert args[-1] == "-"
        captured_args.append(list(args))
        captured_cwd.append(kwargs.get("cwd"))
        captured_stdin.append(kwargs.get("stdin_text"))
        schema_idx = args.index("--output-schema") + 1
        captured_schema.append(json.loads(Path(args[schema_idx]).read_text(encoding="utf-8")))
        out_idx = args.index("-o") + 1
        Path(args[out_idx]).write_text('{"findings":[],"synthesis":{}}', encoding="utf-8")
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.1,
        )

    huge_prompt = "X" * 5_500
    with (
        patch("app.llm.providers.codex_cli.resolve_codex_binary", return_value="codex"),
        patch("app.llm.providers.codex_cli.safe_run", side_effect=_fake_safe_run),
    ):
        resp = await provider.complete(
            CompletionRequest(
                model="gpt-6.3-astra",
                messages=[LLMMessage(role="user", content=huge_prompt)],
                json_schema={
                    "type": "object",
                    "properties": {"ok": {"type": "boolean"}, "items": {"type": "array", "maxItems": 5}},
                },
                cwd=tmp_path,
            )
        )
    assert resp.text == '{"findings":[],"synthesis":{}}'
    assert captured_cwd[0] != tmp_path
    assert isinstance(captured_cwd[0], Path) and captured_cwd[0].name == "audit_cwd"
    assert "--ignore-rules" in captured_args[0]
    assert captured_args[0][captured_args[0].index("--disable") + 1] == "hooks"
    assert isinstance(captured_stdin[0], str) and huge_prompt in captured_stdin[0]
    assert captured_schema[0]["additionalProperties"] is False
    req_fields = captured_schema[0]["required"]
    assert isinstance(req_fields, list)
    assert set(req_fields) == {"ok", "items"}
    props = captured_schema[0]["properties"]
    assert isinstance(props, dict)
    items_schema = props["items"]
    assert isinstance(items_schema, dict)
    assert "maxItems" not in items_schema
