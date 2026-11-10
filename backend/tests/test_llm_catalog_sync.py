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
    assert len(all_models) >= 30

    meta = seed_metadata()
    assert meta == registry.seed_metadata()

    for brand in PROVIDER_BRANDS:
        brand_models = registry.list(provider=brand.id)
        assert len(brand_models) >= 3, f"Expected seed models for {brand.id}"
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
            assert m_meta.get("verified_at") == "2026-11-10"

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
        ModelInfo(id="claude-sonnet-4-5", provider="anthropic"),
        # Brand new live model not in seed
        ModelInfo(
            id="claude-sonnet-4-5-experimental-live",
            provider="anthropic",
            context_window=200000,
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
    new_m = registry.get("anthropic", "claude-sonnet-4-5-experimental-live")
    assert new_m is not None
    assert new_m.context_window == 200000

    # Seeded model retains its seed price, context window, and tags
    seeded_m = registry.get("anthropic", "claude-sonnet-4-5")
    assert seeded_m is not None
    assert seeded_m.input_price_per_mtok == 3.0
    assert seeded_m.output_price_per_mtok == 15.0
    assert seeded_m.context_window == 200000
    assert "coding" in seeded_m.tags
    assert "reasoning" in seeded_m.tags

    # Other seeded anthropic models (e.g. claude-opus-4-5) also remain available
    opus_m = registry.get("anthropic", "claude-opus-4-5")
    assert opus_m is not None
    assert opus_m.input_price_per_mtok == 5.0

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
) -> None:
    """Missing vault keys yield 'no_key' status rather than 'error:...'."""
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
        assert isinstance(b_models, int) and b_models >= 3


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
        assert providers_out[b.id]["models"] >= 3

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
    assert len(models) >= 30
    reg = ModelRegistry(
        cache_path=tmp_path / "direct_cache.json",
        providers={
            "openai": FakeProvider(
                "openai", [ModelInfo(id="gpt-4o", provider="openai")]
            )
        },
        clock=lambda: 1762790000.0,
    )
    res = asyncio.run(sync_mod.sync_all_models(reg, provider="openai"))
    assert res["ok"] is True
