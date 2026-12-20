"""Tests for M14.2: ten provider brands, vault key migration, and live model filtering."""

from __future__ import annotations

import hashlib
import json
import logging
import tomllib
from pathlib import Path

import httpx
import pytest
from keyring.backend import KeyringBackend

from app.core.security import SecretVault
from app.llm.cli_backends import ClaudeCliProvider
from app.llm.factory import (
    BUILTIN_PROVIDERS,
    PROVIDER_BRANDS,
    VAULT_KEY_NAMES,
    ProviderBrand,
    build_providers,
)
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.providers.codex_cli import CodexCliProvider
from app.llm.providers.gemini import GeminiProvider
from app.llm.providers.openai_compat import PRESETS, OpenAICompatProvider
from app.llm.types import CompletionRequest, LLMMessage


class InMemoryKeyring(KeyringBackend):
    """In-memory keyring backend for deterministic unit tests."""

    priority = 1

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._store.pop((service, username), None)


def _make_vault(tmp_path: Path) -> SecretVault:
    backend = InMemoryKeyring()
    return SecretVault(
        index_path=tmp_path / "vault_index.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )


def test_ten_provider_brands_display_order_and_derived_constants() -> None:
    """10 brands in exact display order; VAULT_KEY_NAMES and BUILTIN_PROVIDERS derived."""
    expected_brands = (
        ProviderBrand(
            id="anthropic",
            label="Anthropic · Claude",
            vault_key="llm.anthropic",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="openai",
            label="OpenAI",
            vault_key="llm.openai",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="gemini",
            label="Google API",
            vault_key="llm.gemini",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="deepseek",
            label="DeepSeek",
            vault_key="llm.deepseek",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="zhipu",
            label="Zhipu · GLM",
            vault_key="llm.zhipu",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="xai",
            label="xAI · Grok",
            vault_key="llm.xai",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="mistral",
            label="Mistral AI",
            vault_key="llm.mistral",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="qwen",
            label="Alibaba · Qwen",
            vault_key="llm.qwen",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="groq",
            label="Groq",
            vault_key="llm.groq",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="openrouter",
            label="OpenRouter",
            vault_key="llm.openrouter",
            keyless=False,
            local=False,
        ),
        ProviderBrand(
            id="ollama",
            label="Ollama · local",
            vault_key=None,
            keyless=True,
            local=True,
        ),
        ProviderBrand(
            id="codex_cli",
            label="ChatGPT Pro · Codex CLI",
            vault_key=None,
            keyless=True,
            local=False,
        ),
        ProviderBrand(
            id="claude_cli",
            label="Claude Code · Plan CLI",
            vault_key=None,
            keyless=True,
            local=False,
        ),
    )

    assert len(PROVIDER_BRANDS) == 13
    assert expected_brands == PROVIDER_BRANDS

    # Derived constants
    assert frozenset(b.id for b in PROVIDER_BRANDS) == BUILTIN_PROVIDERS
    expected_vault_keys = {
        b.id: f"llm.{b.id}" for b in PROVIDER_BRANDS if not b.keyless
    }
    assert expected_vault_keys == VAULT_KEY_NAMES
    assert "ollama" not in VAULT_KEY_NAMES
    assert "antigravity_cli" not in VAULT_KEY_NAMES
    assert "codex_cli" not in VAULT_KEY_NAMES
    assert "claude_cli" not in VAULT_KEY_NAMES

    # Presets registered for the OpenAI-compatible cloud providers
    for brand_id in ("deepseek", "zhipu", "xai", "mistral", "qwen", "openrouter"):
        assert brand_id in PRESETS
        preset_url = PRESETS[brand_id]
        assert preset_url.startswith("https://")


def test_every_keyed_brand_reads_llm_dot_id(tmp_path: Path) -> None:
    """Every keyed brand in build_providers reads its key from vault key llm.<id>."""
    vault = _make_vault(tmp_path)
    providers = build_providers(vault)

    assert tuple(providers.keys()) == tuple(b.id for b in PROVIDER_BRANDS)

    for brand in PROVIDER_BRANDS:
        provider = providers[brand.id]
        assert isinstance(
            provider,
            (
                AnthropicProvider,
                GeminiProvider,
                OpenAICompatProvider,
                CodexCliProvider,
                ClaudeCliProvider,
            ),
        )
        if brand.keyless:
            assert brand.id in {"ollama", "codex_cli", "claude_cli"}
            if isinstance(provider, OpenAICompatProvider):
                assert provider.key_getter() is None
            elif isinstance(provider, (CodexCliProvider, ClaudeCliProvider)):
                assert provider.keyless is True
        else:
            assert brand.vault_key == f"llm.{brand.id}"
            assert isinstance(
                provider,
                (AnthropicProvider, GeminiProvider, OpenAICompatProvider),
            )
            assert provider.key_getter() is None
            secret_val = f"secret-for-{brand.id}"
            vault.set(f"llm.{brand.id}", secret_val)
            assert provider.key_getter() == secret_val


def test_legacy_key_migrated_to_llm_prefix_and_deleted_without_logging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Legacy key 'anthropic' is migrated to 'llm.anthropic' and removed; never logged."""
    vault = _make_vault(tmp_path)
    legacy_secret = "sk-ant-legacy-secret-998877"
    vault.set("anthropic", legacy_secret)

    assert vault.has("anthropic") is True
    assert vault.has("llm.anthropic") is False

    providers = build_providers(vault)
    anthropic_prov = providers["anthropic"]
    assert isinstance(anthropic_prov, AnthropicProvider)

    with caplog.at_level(logging.DEBUG):
        resolved = anthropic_prov.key_getter()

    assert resolved == legacy_secret
    assert vault.get("llm.anthropic") == legacy_secret
    assert vault.has("anthropic") is False

    # Subsequent calls read directly from llm.anthropic
    assert anthropic_prov.key_getter() == legacy_secret

    # Secret value must never appear in logs
    assert legacy_secret not in caplog.text


@pytest.mark.asyncio
async def test_list_models_filters_non_chat_deduplicates_and_sorts() -> None:
    """list_models drops embedding/tts/image/audio/moderation/rerank/search ids, deduplicates, and sorts."""
    raw_ids = [
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4o",  # duplicate
        "text-embedding-3-large",
        "embed-english-v3.0",
        "tts-1-hd",
        "whisper-1",
        "gpt-4o-transcribe",
        "gpt-4o-audio-preview",
        "dall-e-3",
        "gpt-image-1",
        "omni-moderation-latest",
        "rerank-english-v3.0",
        "gpt-4o-search-preview",
        "claude-sonnet-4-5",
        "deepseek-chat",
        "deepseek-reasoner",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        assert request.headers.get("Authorization") == "Bearer test-key"
        return httpx.Response(
            200,
            json={"data": [{"id": mid, "context_window": 128000} for mid in raw_ids]},
        )

    provider = OpenAICompatProvider(
        name="deepseek",
        base_url=PRESETS["deepseek"],
        key_getter=lambda: "test-key",
        confirmed_remote=True,
        transport=httpx.MockTransport(handler),
    )

    models = await provider.list_models()
    model_ids = [m.id for m in models]

    assert model_ids == [
        "claude-sonnet-4-5",
        "deepseek-chat",
        "deepseek-reasoner",
        "gpt-4o",
        "gpt-4o-mini",
    ]


@pytest.mark.asyncio
async def test_ollama_is_keyless_and_never_sends_authorization_header(
    tmp_path: Path,
) -> None:
    """ollama is keyless and never sends an Authorization header on list_models or complete."""
    vault = _make_vault(tmp_path)
    # Even if someone writes keys into the vault, ollama must remain keyless
    vault.set("ollama", "unexpected-key")
    vault.set("llm.ollama", "unexpected-key-2")

    captured_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(request.headers)
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "llama3.3:latest"}, {"id": "nomic-embed-text"}]},
            )
        return httpx.Response(
            200,
            json={
                "model": "llama3.3:latest",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Hello from Ollama"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        )

    providers = build_providers(vault, transport=httpx.MockTransport(handler))
    ollama = providers["ollama"]

    models = await ollama.list_models()
    assert [m.id for m in models] == ["llama3.3:latest"]

    resp = await ollama.complete(
        CompletionRequest(
            model="llama3.3:latest",
            messages=[LLMMessage(role="user", content="hi")],
        )
    )
    assert resp.text == "Hello from Ollama"

    assert len(captured_headers) == 2
    for headers in captured_headers:
        assert "authorization" not in {k.lower() for k in headers}


def test_staged_zed_assets_manifest_integrity() -> None:
    """Every staged Zed asset matches manifest SHA-256 and all models.toml brands map cleanly."""
    repo_root = Path(__file__).resolve().parents[2]
    zed_dir = repo_root / "frontend" / "public" / "assets" / "zed"
    manifest_path = zed_dir / "manifest.json"
    assert manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(manifest.keys()) == {"fonts", "icons", "sounds"}

    expected_fonts = {
        "fonts/IBMPlexSans-Regular.ttf",
        "fonts/IBMPlexSans-Italic.ttf",
        "fonts/IBMPlexSans-SemiBold.ttf",
        "fonts/IBMPlexSans-SemiBoldItalic.ttf",
        "fonts/Lilex-Regular.ttf",
        "fonts/Lilex-Italic.ttf",
        "fonts/Lilex-Bold.ttf",
        "fonts/Lilex-BoldItalic.ttf",
    }
    assert expected_fonts == set(manifest["fonts"].keys())

    assert "sounds/agent_done.wav" in manifest["sounds"]

    expected_icons = {
        "icons/ai.svg",
        "icons/ai_anthropic.svg",
        "icons/ai_claude.svg",
        "icons/ai_deep_seek.svg",
        "icons/ai_gemini.svg",
        "icons/ai_google.svg",
        "icons/ai_llama_cpp.svg",
        "icons/ai_lm_studio.svg",
        "icons/ai_mistral.svg",
        "icons/ai_ollama.svg",
        "icons/ai_open_ai.svg",
        "icons/ai_open_code.svg",
        "icons/ai_open_router.svg",
        "icons/ai_vercel.svg",
        "icons/ai_x_ai.svg",
        "icons/ai_zed.svg",
        "icons/zed_agent.svg",
        "icons/terminal.svg",
        "icons/terminal_alt.svg",
        "icons/settings.svg",
        "icons/sparkle.svg",
        "icons/check.svg",
        "icons/warning.svg",
        "icons/close.svg",
        "icons/maximize.svg",
        "icons/minimize.svg",
        "icons/threads_sidebar_left_open.svg",
        "icons/threads_sidebar_right_open.svg",
        "icons/rotate_cw.svg",
        "icons/copy.svg",
        "icons/play_outlined.svg",
        "icons/lock.svg",
        "icons/git_branch.svg",
    }
    assert expected_icons.issubset(set(manifest["icons"].keys()))

    for category in ("fonts", "sounds", "icons"):
        entries = manifest[category]
        assert isinstance(entries, dict) and entries
        for rel_path, meta in entries.items():
            asset_file = zed_dir / rel_path
            assert asset_file.is_file(), f"Missing staged asset: {asset_file}"
            raw = asset_file.read_bytes()
            assert len(raw) > 0, f"Empty staged asset: {asset_file}"
            actual_sha = hashlib.sha256(raw).hexdigest()
            assert actual_sha == meta["sha256"], f"SHA-256 mismatch for {rel_path}"
            if "size_bytes" in meta:
                assert len(raw) == meta["size_bytes"]

    provider_to_icon: dict[str, str] = {
        "anthropic": "ai_anthropic.svg",
        "gemini": "ai_gemini.svg",
        "openai": "ai_open_ai.svg",
        "deepseek": "ai_deep_seek.svg",
        "xai": "ai_x_ai.svg",
        "mistral": "ai_mistral.svg",
        "ollama": "ai_ollama.svg",
        "codex_cli": "ai_open_ai.svg",
        "claude_cli": "ai_anthropic.svg",
        "zhipu": "ai.svg",
        "openrouter": "ai_open_router.svg",
        "qwen": "ai.svg",
        "groq": "ai.svg",
    }

    models_toml = repo_root / "backend" / "app" / "llm" / "models.toml"
    catalog_data = tomllib.loads(models_toml.read_text(encoding="utf-8"))
    toml_providers = {
        str(entry["provider"])
        for entry in catalog_data.get("model", [])
        if isinstance(entry, dict) and "provider" in entry
    }
    assert toml_providers

    for provider in toml_providers | {brand.id for brand in PROVIDER_BRANDS}:
        assert provider in provider_to_icon, f"No icon mapping for provider: {provider}"
        manifest_key = f"icons/{provider_to_icon[provider]}"
        assert manifest_key in manifest["icons"]
        assert (zed_dir / manifest_key).is_file()
