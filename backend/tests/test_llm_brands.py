"""Tests for M14.2: ten provider brands, vault key migration, and live model filtering."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
from keyring.backend import KeyringBackend

from app.core.security import SecretVault
from app.llm.factory import (
    BUILTIN_PROVIDERS,
    PROVIDER_BRANDS,
    VAULT_KEY_NAMES,
    ProviderBrand,
    build_providers,
)
from app.llm.providers.anthropic import AnthropicProvider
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
            label="Google · Gemini",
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
    )

    assert len(PROVIDER_BRANDS) == 10
    assert expected_brands == PROVIDER_BRANDS

    # Derived constants
    assert frozenset(b.id for b in PROVIDER_BRANDS) == BUILTIN_PROVIDERS
    expected_vault_keys = {
        b.id: f"llm.{b.id}" for b in PROVIDER_BRANDS if not b.keyless
    }
    assert expected_vault_keys == VAULT_KEY_NAMES
    assert "ollama" not in VAULT_KEY_NAMES

    # Presets registered for the new OpenAI-compatible cloud providers
    for brand_id in ("deepseek", "xai", "mistral", "qwen", "openrouter"):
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
            provider, (AnthropicProvider, GeminiProvider, OpenAICompatProvider)
        )
        if brand.keyless:
            assert brand.id == "ollama"
            assert provider.key_getter() is None
        else:
            assert brand.vault_key == f"llm.{brand.id}"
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
