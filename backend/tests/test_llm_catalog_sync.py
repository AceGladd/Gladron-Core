"""Tests for M14.3: always-populated model catalog, seed merging, memoization, and sync_models CLI."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from keyring.backend import KeyringBackend

from app.core.security import SecretVault
from app.llm.factory import PROVIDER_BRANDS, build_providers
from app.llm.registry import (
    DEFAULT_OVERRIDES_PATH,
    KNOWN_TAGS,
    ModelRegistry,
    _parse_openrouter_catalog_item,
    load_overrides,
    seed_metadata,
)
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    ModelInfo,
    ProviderClient,
    Usage,
)


def _load_sync_models_module() -> Any:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "sync_models.py"
    spec = importlib.util.spec_from_file_location("sync_models_script", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load spec for {script_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


class FakeProvider(ProviderClient):
    """Fake provider client returning a configurable list of models."""

    def __init__(
        self,
        name: str,
        models: list[ModelInfo],
        *,
        keyless: bool = False,
        key_getter: Any = None,
    ) -> None:
        self.name = name
        self._models = list(models)
        self.keyless = keyless
        self.key_getter = key_getter if key_getter is not None else (lambda: "fake-key")

    async def list_models(self) -> list[ModelInfo]:
        return list(self._models)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="ok",
            usage=Usage(tokens_in=1, tokens_out=1),
            model=request.model,
            provider=self.name,
        )


def test_fresh_registry_lists_seed_models_for_every_seeded_brand(
    tmp_path: Path,
) -> None:
    """Fresh registry without cache file lists seed models for all 10 brands with metadata."""
    cache_path = tmp_path / "missing_cache.json"
    registry = ModelRegistry(cache_path=cache_path, providers={})

    assert registry.overrides_path == DEFAULT_OVERRIDES_PATH
    all_models = registry.list()
    assert len(all_models) >= 20

    meta = seed_metadata()
    assert meta == registry.seed_metadata()

    seeded_brands = {
        "anthropic",
        "openai",
        "gemini",
        "deepseek",
        "zhipu",
        "ollama",
        "codex_cli",
        "claude_cli",
    }
    for brand in PROVIDER_BRANDS:
        brand_models = registry.list(provider=brand.id)
        if brand.id in seeded_brands:
            assert len(brand_models) >= 1, f"Expected seed models for {brand.id}"
        for m in brand_models:
            assert m.context_window is not None and m.context_window > 0
            assert m.input_price_per_mtok is not None
            assert m.output_price_per_mtok is not None
            assert len(m.tags) >= 1
            assert set(m.tags).issubset(KNOWN_TAGS)
            m_meta = meta.get((m.provider, m.id))
            assert m_meta is not None
            src_url = m_meta.get("source")
            assert isinstance(src_url, str) and src_url.startswith("https://")
            assert m_meta.get("verified_at") == "2026-12-18"

            # Verify get, has_tag, price_for work on merged view without cache
            fetched = registry.get(m.provider, m.id)
            assert fetched == m
            assert registry.has_tag(m.provider, m.id, m.tags[0]) is True
            assert registry.price_for(m.provider, m.id) == (
                m.input_price_per_mtok,
                m.output_price_per_mtok,
            )

    # Ollama specific check: local + coding tags, 0.0 prices
    ollama_models = registry.list(provider="ollama")
    for om in ollama_models:
        assert "local" in om.tags
        assert "coding" in om.tags
        assert om.input_price_per_mtok == 0.0
        assert om.output_price_per_mtok == 0.0


@pytest.mark.asyncio
async def test_live_refresh_merges_new_id_and_preserves_seed_metadata(
    tmp_path: Path,
) -> None:
    """Fake live list adding a new id appears after refresh while seed metadata stays."""
    cache_path = tmp_path / "cache.json"
    live_models = [
        # Existing seeded model returned from live API without pricing/tags
        ModelInfo(id="claude-sonnet-5-5", provider="anthropic"),
        # Brand new live model not in seed
        ModelInfo(
            id="claude-sonnet-5-5-experimental-live",
            provider="anthropic",
            context_window=1000000,
        ),
    ]
    fake_anthropic = FakeProvider("anthropic", live_models)
    registry = ModelRegistry(
        cache_path=cache_path,
        providers={"anthropic": fake_anthropic},
        clock=lambda: 1762790000.0,
    )

    statuses = await registry.refresh(provider="anthropic", force=True)
    assert statuses["anthropic"] == "ok"

    # New live model appears in merged list
    new_m = registry.get("anthropic", "claude-sonnet-5-5-experimental-live")
    assert new_m is not None
    assert new_m.context_window == 1000000

    # Seeded model retains its seed price, context window, and tags
    seeded_m = registry.get("anthropic", "claude-sonnet-5-5")
    assert seeded_m is not None
    assert seeded_m.input_price_per_mtok == 2.0
    assert seeded_m.output_price_per_mtok == 10.0
    assert seeded_m.context_window == 1000000
    assert "coding" in seeded_m.tags
    assert "reasoning" in seeded_m.tags

    # Other seeded anthropic models (e.g. claude-opus-5-5) also remain available
    opus_m = registry.get("anthropic", "claude-opus-5-5")
    assert opus_m is not None
    assert opus_m.input_price_per_mtok == 4.0

    # Check catalog_status()
    cat = registry.catalog_status()
    assert "anthropic" in cat
    anth_stat = cat["anthropic"]
    assert anth_stat["status"] == "ok"
    assert anth_stat["live"] is True
    assert isinstance(anth_stat["fetched_at"], str)
    models_cnt = anth_stat["models"]
    assert isinstance(models_cnt, int) and models_cnt >= 4


@pytest.mark.asyncio
async def test_no_key_status_for_missing_keys_and_offline_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing vault keys and unavailable CLIs yield 'no_key' status rather than 'error:...'."""
    monkeypatch.setattr(
        "app.llm.providers.codex_cli.resolve_codex_binary",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "app.llm.cli_backends.resolve_codex_binary",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "app.llm.cli_backends.resolve_claude_binary",
        lambda *_args, **_kwargs: None,
    )
    vault = SecretVault(
        index_path=tmp_path / "vault.json",
        backend=InMemoryKeyring(),
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    def offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    providers = build_providers(vault, transport=httpx.MockTransport(offline_handler))
    registry = ModelRegistry(
        cache_path=tmp_path / "cache.json",
        providers=providers,
        http_transport=httpx.MockTransport(offline_handler),
    )

    statuses = await registry.refresh(force=True)
    for brand in PROVIDER_BRANDS:
        assert statuses[brand.id] == "no_key"

    cat = registry.catalog_status()
    for brand in PROVIDER_BRANDS:
        info = cat[brand.id]
        assert info["status"] == "no_key"
        assert info["live"] is False
        assert info["fetched_at"] is None
        b_models = info["models"]
        assert isinstance(b_models, int) and b_models >= 0


def test_memoization_avoids_re_reading_files_until_mtime_or_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Second list()/get() does not re-read seed or cache files unless mtime changes."""
    seed_file = tmp_path / "seed.toml"
    seed_file.write_text(
        '[[model]]\nprovider = "openai"\nid = "gpt-4o"\ncontext_window = 128000\n'
        'input_price_per_mtok = 2.5\noutput_price_per_mtok = 10.0\ntags = ["coding"]\n'
        'source = "https://platform.openai.com/docs/models"\nverified_at = "2026-11-10"\n',
        encoding="utf-8",
    )
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "fetched_at": {"openai": 1000.0},
                "statuses": {"openai": "ok"},
                "models": [{"id": "gpt-4o", "provider": "openai", "tags": []}],
            }
        ),
        encoding="utf-8",
    )

    registry = ModelRegistry(
        cache_path=cache_file,
        providers={},
        overrides_path=seed_file,
    )

    read_counts = {"seed": 0, "cache": 0}
    orig_read_text = Path.read_text

    def spy_read_text(self_path: Path, *args: Any, **kwargs: Any) -> str:
        if self_path.resolve() == seed_file.resolve():
            read_counts["seed"] += 1
        elif self_path.resolve() == cache_file.resolve():
            read_counts["cache"] += 1
        return orig_read_text(self_path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)

    # First call reads both files once
    m1 = registry.list()
    assert len(m1) == 1
    assert read_counts == {"seed": 1, "cache": 1}

    # Subsequent calls use memoized view without reading files
    _ = registry.list(provider="openai")
    _ = registry.get("openai", "gpt-4o")
    _ = registry.has_tag("openai", "gpt-4o", "coding")
    _ = registry.price_for("openai", "gpt-4o")
    assert read_counts == {"seed": 1, "cache": 1}

    # Touching seed file with a newer mtime invalidates memoization
    seed_stat = seed_file.stat()
    os.utime(
        seed_file,
        ns=(seed_stat.st_atime_ns, seed_stat.st_mtime_ns + 10_000_000),
    )
    _ = registry.list()
    assert read_counts == {"seed": 2, "cache": 2}


def test_cli_json_output_is_valid_and_deterministic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """sync_models CLI --json outputs valid deterministic JSON and exits 0 when no provider errors."""
    import asyncio

    sync_mod = _load_sync_models_module()

    def make_test_vault(*, index_path: Path) -> SecretVault:
        return SecretVault(
            index_path=index_path,
            backend=InMemoryKeyring(),
            trusted_backend_names=frozenset({"InMemoryKeyring"}),
        )

    monkeypatch.setattr(sync_mod, "SecretVault", make_test_vault)

    def offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    transport = httpx.MockTransport(offline_handler)

    orig_registry_init = ModelRegistry.__init__

    def offline_registry_init(
        self: ModelRegistry, *args: Any, **kwargs: Any
    ) -> None:
        if kwargs.get("http_transport") is None:
            kwargs["http_transport"] = transport
        orig_registry_init(self, *args, **kwargs)

    monkeypatch.setattr(ModelRegistry, "__init__", offline_registry_init)
    monkeypatch.setattr(
        "app.llm.providers.codex_cli.resolve_codex_binary",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "app.llm.cli_backends.resolve_codex_binary",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "app.llm.cli_backends.resolve_claude_binary",
        lambda *_args, **_kwargs: None,
    )

    data_dir = tmp_path / "cli_data"
    rc1 = sync_mod.main(
        ["--json", "--data-dir", str(data_dir)],
        transport=transport,
    )
    out1 = capsys.readouterr().out
    assert rc1 == 0

    parsed1 = json.loads(out1)
    assert parsed1["ok"] is True
    assert parsed1["errors"] == []
    providers_out = parsed1["providers"]
    assert set(providers_out.keys()) == {b.id for b in PROVIDER_BRANDS}
    for b in PROVIDER_BRANDS:
        assert providers_out[b.id]["status"] == "no_key"
        assert providers_out[b.id]["models"] >= 0

    # Second run produces identical JSON
    rc2 = sync_mod.main(
        ["--json", "--data-dir", str(data_dir)],
        transport=transport,
    )
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert out1 == out2

    # Also test sync_all_models directly
    models, _ = load_overrides(DEFAULT_OVERRIDES_PATH)
    assert len(models) >= 20
    reg = ModelRegistry(
        cache_path=tmp_path / "direct_cache.json",
        providers={
            "openai": FakeProvider(
                "openai", [ModelInfo(id="gpt-6.2-sol", provider="openai")]
            )
        },
        clock=lambda: 1762790000.0,
    )
    res = asyncio.run(sync_mod.sync_all_models(reg, provider="openai"))
    assert res["ok"] is True


def test_registry_default_ttl_is_one_hour_and_frontier_gemini_models_seeded(
    tmp_path: Path,
) -> None:
    """Default TTL is 3600s and models.toml seeds gemini-4-neon and gemini-4-carbon."""
    registry = ModelRegistry(cache_path=tmp_path / "cache.json", providers={})
    assert registry.ttl_s == 3600.0

    neon = registry.get("gemini", "gemini-4-neon")
    assert neon is not None
    assert neon.context_window == 1000000
    assert neon.input_price_per_mtok == 3.0
    assert neon.output_price_per_mtok == 15.0
    assert {"coding", "reasoning", "vision"}.issubset(set(neon.tags))

    carbon = registry.get("gemini", "gemini-4-carbon")
    assert carbon is not None
    assert carbon.context_window == 1000000
    assert carbon.input_price_per_mtok == 4.0
    assert carbon.output_price_per_mtok == 20.0
    assert {"coding", "reasoning", "vision"}.issubset(set(carbon.tags))


def test_parse_openrouter_catalog_item_mapping_and_pricing_edge_cases() -> None:
    """_parse_openrouter_catalog_item maps providers, accepts 0, and skips negative/invalid."""
    meta_item = _parse_openrouter_catalog_item(
        {
            "id": "meta-llama/llama-3.3-70b-instruct:free",
            "context_length": 131072,
            "pricing": {"prompt": "0", "completion": 0},
        }
    )
    assert meta_item is not None
    assert meta_item.provider == "meta"
    assert meta_item.id == "meta-llama/llama-3.3-70b-instruct:free"
    assert meta_item.input_price_per_mtok == 0.0
    assert meta_item.output_price_per_mtok == 0.0
    assert meta_item.context_window == 131072

    other_item = _parse_openrouter_catalog_item(
        {
            "id": "cohere/command-a",
            "context_length": 256000,
            "pricing": {"prompt": "0.0000025", "completion": "0.00001"},
        }
    )
    assert other_item is not None
    assert other_item.provider == "openrouter"
    assert other_item.id == "cohere/command-a"
    assert other_item.input_price_per_mtok == 2.5
    assert other_item.output_price_per_mtok == 10.0

    # Negative and unparseable prices must be skipped
    assert (
        _parse_openrouter_catalog_item(
            {
                "id": "google/gemini-bad",
                "pricing": {"prompt": "-1", "completion": "0.000001"},
            }
        )
        is None
    )
    assert (
        _parse_openrouter_catalog_item(
            {
                "id": "google/gemini-nan",
                "pricing": {"prompt": "not-a-number", "completion": "0"},
            }
        )
        is None
    )


@pytest.mark.asyncio
async def test_keyless_openrouter_refresh_updates_live_pricing_and_respects_ttl(
    tmp_path: Path,
) -> None:
    """Keyless OpenRouter GET updates live pricing, skips negative prices, accepts 0, and uses TTL."""
    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        assert "authorization" not in {k.lower() for k in request.headers}
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "google/gemini-4-neon",
                        "context_length": 1000000,
                        "pricing": {"prompt": "0.0000035", "completion": "0.0000155"},
                    },
                    {
                        "id": "google/gemini-4-carbon",
                        "context_length": 1000000,
                        "pricing": {"prompt": "0.0000045", "completion": "0.000021"},
                    },
                    {
                        "id": "x-ai/grok-4",
                        "context_length": 256000,
                        "pricing": {"prompt": "0.000003", "completion": "0.000015"},
                    },
                    {
                        "id": "mistralai/mistral-free-tier",
                        "context_length": 32768,
                        "pricing": {"prompt": "0", "completion": "0"},
                    },
                    {
                        "id": "google/gemini-negative-price",
                        "context_length": 100000,
                        "pricing": {"prompt": "-1", "completion": "-1"},
                    },
                ]
            },
        )

    now_ts = [1762800000.0]
    registry = ModelRegistry(
        cache_path=tmp_path / "openrouter_cache.json",
        providers={},
        clock=lambda: now_ts[0],
        http_transport=httpx.MockTransport(handler),
    )

    statuses = await registry.refresh(force=True)
    assert statuses["openrouter"] == "ok"
    assert len(requests_seen) == 1

    # Explicit provider="openrouter" refresh respects TTL and avoids KeyError even with providers={}
    ttl_statuses = await registry.refresh(provider="openrouter", force=False)
    assert ttl_statuses["openrouter"] == "cached"
    assert len(requests_seen) == 1

    # Forced provider="openrouter" refresh succeeds cleanly with providers={}
    forced_or = await registry.refresh(provider="openrouter", force=True)
    assert forced_or["openrouter"] == "ok"
    assert len(requests_seen) == 2

    neon = registry.get("gemini", "gemini-4-neon")
    assert neon is not None
    assert neon.input_price_per_mtok == 3.5
    assert neon.output_price_per_mtok == 15.5
    assert "vision" in neon.tags

    carbon = registry.get("gemini", "gemini-4-carbon")
    assert carbon is not None
    assert carbon.input_price_per_mtok == 4.5
    assert carbon.output_price_per_mtok == 21.0
    assert "reasoning" in carbon.tags

    mistral_free = registry.get("mistral", "mistral-free-tier")
    assert mistral_free is not None
    assert mistral_free.input_price_per_mtok == 0.0
    assert mistral_free.output_price_per_mtok == 0.0

    assert registry.get("gemini", "gemini-negative-price") is None

    # Within TTL (1800s < 3600s), force=False skips OpenRouter fetch
    now_ts[0] += 1800.0
    await registry.refresh(force=False)
    assert len(requests_seen) == 2

    # Past TTL (3601s >= 3600s), force=False triggers another fetch
    now_ts[0] += 1801.0
    await registry.refresh(force=False)
    assert len(requests_seen) == 3

    # Keyless OpenRouter ProviderClient keeps "ok" when public catalog succeeds
    registry_with_or = ModelRegistry(
        cache_path=tmp_path / "openrouter_keyless_provider.json",
        providers={
            "openrouter": FakeProvider(
                "openrouter",
                [],
                keyless=False,
                key_getter=lambda: None,
            )
        },
        clock=lambda: now_ts[0],
        http_transport=httpx.MockTransport(handler),
    )
    keyless_or_statuses = await registry_with_or.refresh(force=True)
    assert keyless_or_statuses["openrouter"] == "ok"


@pytest.mark.asyncio
async def test_openrouter_http_error_does_not_fail_provider_refresh(
    tmp_path: Path,
) -> None:
    """OpenRouter network, HTTP 500, or invalid JSON failures are caught cleanly."""
    mode = ["connect_error"]

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if mode[0] == "connect_error":
            raise httpx.ConnectError("unreachable", request=request)
        if mode[0] == "http_500":
            return httpx.Response(503, text="upstream down")
        return httpx.Response(200, text="{not valid json")

    fake_openai = FakeProvider(
        "openai",
        [ModelInfo(id="gpt-4o", provider="openai", context_window=128000)],
    )
    registry = ModelRegistry(
        cache_path=tmp_path / "resilient_cache.json",
        providers={"openai": fake_openai},
        http_transport=httpx.MockTransport(failing_handler),
    )
    for current_mode in ("connect_error", "http_500", "bad_json"):
        mode[0] = current_mode
        statuses = await registry.refresh(force=True)
        assert statuses["openai"] == "ok"
        assert registry.get("openai", "gpt-4o") is not None


@pytest.mark.asyncio
async def test_openrouter_live_pricing_preserved_when_authenticated_provider_lists_models(
    tmp_path: Path,
) -> None:
    """Authenticated provider list_models() without pricing retains live OpenRouter pricing."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "google/gemini-4-neon",
                        "context_length": 1000000,
                        "pricing": {"prompt": "0.0000032", "completion": "0.000016"},
                    }
                ]
            },
        )

    fake_gemini = FakeProvider(
        "gemini",
        [ModelInfo(id="gemini-4-neon", provider="gemini", context_window=1000000)],
    )
    registry = ModelRegistry(
        cache_path=tmp_path / "merge_cache.json",
        providers={"gemini": fake_gemini},
        http_transport=httpx.MockTransport(handler),
    )
    statuses = await registry.refresh(force=True)
    assert statuses["gemini"] == "ok"
    neon = registry.get("gemini", "gemini-4-neon")
    assert neon is not None
    assert neon.input_price_per_mtok == 3.2
    assert neon.output_price_per_mtok == 16.0


def test_register_custom_model_persists_across_registry_instances(
    tmp_path: Path,
) -> None:
    """register_custom_model persists atomically and survives reloading a fresh ModelRegistry."""
    cache_path = tmp_path / "custom_cache.json"
    registry1 = ModelRegistry(cache_path=cache_path, providers={})

    custom = ModelInfo(
        id="my-local-qwen-coder",
        provider="custom_vllm",
        context_window=65536,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        tags=["local", "coding"],
    )
    returned = registry1.register_custom_model(custom)
    assert returned == custom
    assert registry1.get("custom_vllm", "my-local-qwen-coder") == custom

    # Update the same (provider, id) in place
    updated = custom.model_copy(update={"context_window": 131072})
    registry1.register_custom_model(updated)

    registry2 = ModelRegistry(cache_path=cache_path, providers={})
    loaded = registry2.get("custom_vllm", "my-local-qwen-coder")
    assert loaded == updated
    assert loaded is not None
    assert loaded.context_window == 131072
