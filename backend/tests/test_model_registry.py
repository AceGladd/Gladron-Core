"""Unit and integration tests for ModelRegistry, metadata caching, and TOML overrides."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import anyio
import pytest

from app.core.errors import ValidationFailure
from app.llm.registry import KNOWN_TAGS, ModelRegistry, load_overrides
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMProviderDown,
    ModelInfo,
    ProviderClient,
    Usage,
)


class FakeProvider(ProviderClient):
    """Configurable fake provider for registry testing."""

    def __init__(self, name: str, models: list[ModelInfo] | None = None) -> None:
        self.name = name
        self.models = list(models) if models is not None else []
        self.call_count = 0
        self.should_fail = False

    async def list_models(self) -> list[ModelInfo]:
        self.call_count += 1
        if self.should_fail:
            raise LLMProviderDown("Provider simulated outage")
        return list(self.models)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text="fake completion",
            usage=Usage(tokens_in=10, tokens_out=10),
            model=request.model,
            provider=self.name,
        )


def test_known_tags_values() -> None:
    """Verify standard known tags set."""
    expected: Final[set[str]] = {
        "reasoning",
        "coding",
        "cheap",
        "local",
        "vision",
        "free_tier_may_train",
    }
    assert expected == KNOWN_TAGS


def test_load_overrides_unknown_tag_rejected(tmp_path: Path) -> None:
    """Verify unknown tags in model or provider_defaults raise ValidationFailure."""
    # 1. Unknown tag in model table
    bad_toml1 = tmp_path / "bad1.toml"
    bad_toml1.write_text(
        '[[model]]\nprovider = "prov"\nid = "mod1"\ntags = ["unknown_tag"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValidationFailure, match="Unknown model tag"):
        load_overrides(bad_toml1)

    # 2. Unknown tag in provider_defaults table
    bad_toml2 = tmp_path / "bad2.toml"
    bad_toml2.write_text(
        '[provider_defaults.prov]\ntags = ["bogus_tag"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValidationFailure, match="Unknown model tag"):
        load_overrides(bad_toml2)

    # 3. Missing file returns empty lists
    models, defaults = load_overrides(tmp_path / "nonexistent.toml")
    assert models == []
    assert defaults == {}


@pytest.mark.anyio
async def test_refresh_merges_and_caches(tmp_path: Path) -> None:
    """Verify refresh queries providers, builds the cache, and writes atomic JSON."""
    cache_file = tmp_path / "cache.json"
    p1 = FakeProvider(
        "alpha",
        [
            ModelInfo(id="model-a1", provider="alpha", context_window=4000),
            ModelInfo(id="model-a2", provider="alpha", context_window=8000),
        ],
    )
    p2 = FakeProvider(
        "beta",
        [ModelInfo(id="model-b1", provider="beta", context_window=16000)],
    )

    registry = ModelRegistry(
        cache_path=cache_file,
        providers={"alpha": p1, "beta": p2},
        overrides_path=tmp_path / "no-overrides.toml",
    )

    statuses = await registry.refresh()
    assert statuses == {"alpha": "ok", "beta": "ok"}
    assert cache_file.is_file()

    # Read back models without network
    all_models = registry.list()
    assert len(all_models) == 3
    assert [m.id for m in all_models] == ["model-a1", "model-a2", "model-b1"]

    # Verify atomic write left no temporary files behind
    tmp_files = await anyio.to_thread.run_sync(lambda: list(tmp_path.glob("*.tmp.*")))
    assert not tmp_files


@pytest.mark.anyio
async def test_ttl_respected_and_force_refresh(tmp_path: Path) -> None:
    """Verify cached status is returned within TTL without provider calls, unless force=True."""
    cache_file = tmp_path / "cache.json"
    sim_time = 1000.0

    p = FakeProvider("alpha", [ModelInfo(id="model-a", provider="alpha")])
    registry = ModelRegistry(
        cache_path=cache_file,
        providers={"alpha": p},
        ttl_s=3600.0,
        clock=lambda: sim_time,
    )

    # 1. Initial refresh
    res1 = await registry.refresh()
    assert res1 == {"alpha": "ok"}
    assert p.call_count == 1
    assert registry.age_s("alpha") == 0.0

    # 2. Advance clock within TTL
    sim_time += 1800.0
    res2 = await registry.refresh()
    assert res2 == {"alpha": "cached"}
    assert p.call_count == 1
    assert registry.age_s("alpha") == 1800.0

    # 3. Force refresh ignores TTL
    res3 = await registry.refresh(force=True)
    assert res3 == {"alpha": "ok"}
    assert p.call_count == 2
    assert registry.age_s("alpha") == 0.0

    # Age for unknown provider is None
    assert registry.age_s("unknown_provider") is None


@pytest.mark.anyio
async def test_failing_provider_keeps_old_data(tmp_path: Path) -> None:
    """Verify failing provider retains previous cached list and reports error class."""
    cache_file = tmp_path / "cache.json"
    p = FakeProvider("alpha", [ModelInfo(id="model-stable", provider="alpha")])

    registry = ModelRegistry(
        cache_path=cache_file,
        providers={"alpha": p},
    )

    # Initial successful refresh
    await registry.refresh()
    assert len(registry.list(provider="alpha")) == 1

    # Simulate provider failure
    p.should_fail = True
    statuses = await registry.refresh(force=True)
    assert statuses == {"alpha": "error: LLMProviderDown"}

    # Registry still preserves previous cached data
    models = registry.list(provider="alpha")
    assert len(models) == 1
    assert models[0].id == "model-stable"


@pytest.mark.anyio
async def test_overrides_replaces_and_adds_tags(tmp_path: Path) -> None:
    """Verify cache values win, seed fills missing pricing, and tags are merged."""
    cache_file = tmp_path / "cache.json"
    overrides_file = tmp_path / "models.toml"
    overrides_file.write_text(
        """
[[model]]
provider = "alpha"
id = "model-a"
context_window = 32000
input_price_per_mtok = 1.25
output_price_per_mtok = 5.0
tags = ["reasoning", "coding"]

[[model]]
provider = "local"
id = "local-expert-8b"
context_window = 8192
tags = ["local", "cheap"]

[provider_defaults.alpha]
tags = ["free_tier_may_train"]
""",
        encoding="utf-8",
    )

    p = FakeProvider(
        "alpha",
        [
            ModelInfo(
                id="model-a",
                provider="alpha",
                context_window=4000,
                tags=["cheap"],
            ),
            ModelInfo(
                id="model-b",
                provider="alpha",
                context_window=2000,
            ),
        ],
    )

    registry = ModelRegistry(
        cache_path=cache_file,
        providers={"alpha": p},
        overrides_path=overrides_file,
    )

    await registry.refresh()

    # 1. model-a: cache context wins, seed fills missing pricing, tags merge
    ma = registry.get("alpha", "model-a")
    assert ma is not None
    assert ma.context_window == 4000
    assert ma.input_price_per_mtok == 1.25
    assert ma.output_price_per_mtok == 5.0
    assert set(ma.tags) == {"cheap", "reasoning", "coding", "free_tier_may_train"}

    # 2. model-b: provider default tag applied
    mb = registry.get("alpha", "model-b")
    assert mb is not None
    assert mb.context_window == 2000
    assert mb.tags == ["free_tier_may_train"]

    # 3. local-expert-8b: override-only model added
    mlocal = registry.get("local", "local-expert-8b")
    assert mlocal is not None
    assert mlocal.provider == "local"
    assert mlocal.context_window == 8192
    assert set(mlocal.tags) == {"local", "cheap"}

    # 4. price_for and has_tag helpers
    in_p, out_p = registry.price_for("alpha", "model-a")
    assert in_p == 1.25
    assert out_p == 5.0
    assert registry.price_for("unknown", "unknown") == (None, None)

    assert registry.has_tag("alpha", "model-a", "reasoning") is True
    assert registry.has_tag("alpha", "model-a", "vision") is False
    assert registry.has_tag("unknown", "unknown", "cheap") is False


@pytest.mark.anyio
async def test_list_filters_and_sorting(tmp_path: Path) -> None:
    """Verify registry.list filters by provider, tag, and returns sorted entries."""
    cache_file = tmp_path / "cache.json"
    p1 = FakeProvider(
        "p2",
        [
            ModelInfo(id="z-model", provider="p2", tags=["cheap"]),
            ModelInfo(id="a-model", provider="p2", tags=["coding"]),
        ],
    )
    p2 = FakeProvider(
        "p1",
        [
            ModelInfo(id="m-model", provider="p1", tags=["cheap", "coding"]),
        ],
    )

    registry = ModelRegistry(
        cache_path=cache_file,
        providers={"p2": p1, "p1": p2},
        overrides_path=tmp_path / "no-overrides.toml",
    )
    await registry.refresh()

    # All sorted by (provider, id)
    all_models = registry.list()
    assert [(m.provider, m.id) for m in all_models] == [
        ("p1", "m-model"),
        ("p2", "a-model"),
        ("p2", "z-model"),
    ]

    # Filter by provider
    p1_only = registry.list(provider="p1")
    assert len(p1_only) == 1
    assert p1_only[0].id == "m-model"

    # Filter by tag
    cheap_only = registry.list(tag="cheap")
    assert [(m.provider, m.id) for m in cheap_only] == [
        ("p1", "m-model"),
        ("p2", "z-model"),
    ]


def test_corrupt_cache_file_ignored(tmp_path: Path) -> None:
    """Verify corrupted cache JSON is safely ignored without unhandled exceptions."""
    cache_file = tmp_path / "corrupt_cache.json"
    cache_file.write_text("{invalid-json-content@@@###}", encoding="utf-8")

    registry = ModelRegistry(
        cache_path=cache_file,
        providers={},
        overrides_path=tmp_path / "no-overrides.toml",
    )

    assert registry.list() == []
    assert registry.get("alpha", "model-a") is None
    assert registry.age_s("alpha") is None


def test_no_hardcoded_model_ids_in_llm_codebase() -> None:
    """Assert zero vendor-specific model IDs exist anywhere under backend/app/llm (excluding tests)."""
    pattern = re.compile(
        r"\b("
        r"gpt-[0-9a-z.-]+|"
        r"claude-[a-z0-9.-]+|"
        r"gemini-[a-z0-9.-]+|"
        r"llama[- ]?[0-9a-z.-]+|"
        r"qwen[0-9][0-9a-z.-]*|qwen-[a-z0-9.-]+|"
        r"mistral-[a-z0-9.-]+|"
        r"o[134]-[a-z0-9-]+"
        r")\b",
        re.IGNORECASE,
    )
    llm_dir = Path(__file__).resolve().parent.parent / "app" / "llm"
    offending: list[str] = []

    for file_path in llm_dir.rglob("*.py"):
        content = file_path.read_text(encoding="utf-8")
        matches = pattern.findall(content)
        if matches:
            offending.append(f"{file_path.name}: {matches}")

    assert not offending, f"Hardcoded model IDs found in app/llm: {offending}"
