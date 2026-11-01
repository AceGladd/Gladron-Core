"""Model registry, metadata cache, and configuration overrides for LLM providers."""

from __future__ import annotations

import json
import time
import tomllib
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

from app.core.errors import ValidationFailure
from app.llm.types import ModelInfo, ProviderClient

KNOWN_TAGS: Final[frozenset[str]] = frozenset({
    "reasoning",
    "coding",
    "cheap",
    "local",
    "vision",
    "free_tier_may_train",
})


def load_overrides(path: Path) -> tuple[list[ModelInfo], dict[str, list[str]]]:
    """Load model overrides and provider default tags from a TOML configuration file."""
    if not path.is_file():
        return [], {}

    try:
        content = path.read_text(encoding="utf-8")
        data = tomllib.loads(content)
    except Exception as exc:
        raise ValidationFailure(f"Failed to parse TOML configuration {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValidationFailure(f"Invalid TOML root in {path}: expected table")

    models: list[ModelInfo] = []
    models_raw = data.get("model", [])
    if isinstance(models_raw, list):
        for entry in models_raw:
            if not isinstance(entry, dict):
                continue
            prov = entry.get("provider")
            mid = entry.get("id")
            if not isinstance(prov, str) or not prov.strip():
                raise ValidationFailure(f"Model override entry missing provider in {path}")
            if not isinstance(mid, str) or not mid.strip():
                raise ValidationFailure(f"Model override entry missing id in {path}")

            tags_raw = entry.get("tags", [])
            if not isinstance(tags_raw, list):
                raise ValidationFailure(f"tags must be a list in model override {prov}/{mid}")

            tags: list[str] = []
            for t in tags_raw:
                if not isinstance(t, str) or t not in KNOWN_TAGS:
                    raise ValidationFailure(f"Unknown model tag: {t!r}")
                if t not in tags:
                    tags.append(t)

            cw = entry.get("context_window")
            context_window = int(cw) if isinstance(cw, (int, float)) else None

            in_p = entry.get("input_price_per_mtok")
            input_price = float(in_p) if isinstance(in_p, (int, float)) else None

            out_p = entry.get("output_price_per_mtok")
            output_price = float(out_p) if isinstance(out_p, (int, float)) else None

            models.append(
                ModelInfo(
                    id=mid.strip(),
                    provider=prov.strip(),
                    context_window=context_window,
                    input_price_per_mtok=input_price,
                    output_price_per_mtok=output_price,
                    tags=tags,
                )
            )

    provider_defaults: dict[str, list[str]] = {}
    prov_defaults_raw = data.get("provider_defaults", {})
    if isinstance(prov_defaults_raw, dict):
        for prov_name, prov_cfg in prov_defaults_raw.items():
            if not isinstance(prov_name, str) or not isinstance(prov_cfg, dict):
                continue
            p_tags_raw = prov_cfg.get("tags", [])
            if not isinstance(p_tags_raw, list):
                raise ValidationFailure(f"tags must be a list for provider_defaults.{prov_name}")
            p_tags: list[str] = []
            for t in p_tags_raw:
                if not isinstance(t, str) or t not in KNOWN_TAGS:
                    raise ValidationFailure(f"Unknown model tag: {t!r}")
                if t not in p_tags:
                    p_tags.append(t)
            provider_defaults[prov_name.strip()] = p_tags

    return models, provider_defaults


class ModelRegistry:
    """Discovers, caches, and indexes supported LLM models with pricing and tags."""

    def __init__(
        self,
        *,
        cache_path: Path,
        providers: Mapping[str, ProviderClient],
        overrides_path: Path | None = None,
        ttl_s: float = 86400.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cache_path = cache_path
        self.providers = dict(providers)
        self.overrides_path = overrides_path
        self.ttl_s = ttl_s
        self.clock = clock

    def _load_cache(self) -> tuple[dict[str, float], list[ModelInfo]]:
        """Read cached model metadata and fetch timestamps from disk safely."""
        if not self.cache_path.is_file():
            return {}, []
        try:
            content = self.cache_path.read_text(encoding="utf-8")
            raw = json.loads(content)
            if not isinstance(raw, dict):
                return {}, []

            fetched_at_raw = raw.get("fetched_at", {})
            fetched_at: dict[str, float] = {}
            if isinstance(fetched_at_raw, dict):
                for k, v in fetched_at_raw.items():
                    if isinstance(k, str) and isinstance(v, (int, float)):
                        fetched_at[k] = float(v)

            models_raw = raw.get("models", [])
            models: list[ModelInfo] = []
            if isinstance(models_raw, list):
                for item in models_raw:
                    if isinstance(item, dict):
                        try:
                            models.append(ModelInfo.model_validate(item))
                        except Exception as exc:
                            _err = exc
                            continue
            return fetched_at, models
        except Exception:
            return {}, []

    def _write_cache_atomic(
        self, fetched_at: dict[str, float], models: list[ModelInfo]
    ) -> None:
        """Atomically persist cache dictionary as JSON."""
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fetched_at": fetched_at,
            "models": [m.model_dump() for m in models],
        }
        content = json.dumps(payload, indent=2)
        tmp_name = f"{self.cache_path.name}.tmp.{uuid.uuid4().hex}"
        tmp_path = self.cache_path.parent / tmp_name
        tmp_path.write_text(content, encoding="utf-8")
        tmp_path.replace(self.cache_path)

    async def refresh(
        self, provider: str | None = None, *, force: bool = False
    ) -> dict[str, str]:
        """Query providers for model catalogs and update the on-disk cache."""
        fetched_at, cached_models = self._load_cache()

        # Group current cached models by provider
        models_by_provider: dict[str, list[ModelInfo]] = {}
        for m in cached_models:
            models_by_provider.setdefault(m.provider, []).append(m)

        target_providers = (
            [provider] if provider is not None else list(self.providers.keys())
        )
        statuses: dict[str, str] = {}
        now = self.clock()

        for prov_name in target_providers:
            client = self.providers.get(prov_name)
            if client is None:
                statuses[prov_name] = "error: KeyError"
                continue

            last_fetched = fetched_at.get(prov_name)
            if not force and last_fetched is not None and (now - last_fetched) < self.ttl_s:
                statuses[prov_name] = "cached"
                continue

            try:
                fetched_models = await client.list_models()
                models_by_provider[prov_name] = fetched_models
                fetched_at[prov_name] = now
                statuses[prov_name] = "ok"
            except Exception as exc:
                statuses[prov_name] = f"error: {exc.__class__.__name__}"
                # Keep previous cached models for this provider

        # Merge base models with overrides
        override_models: list[ModelInfo] = []
        provider_default_tags: dict[str, list[str]] = {}
        if self.overrides_path is not None:
            override_models, provider_default_tags = load_overrides(self.overrides_path)

        # Base models from API (or previous cache)
        merged_map: dict[tuple[str, str], ModelInfo] = {}
        for p_models in models_by_provider.values():
            for m in p_models:
                merged_map[(m.provider, m.id)] = m

        # Apply overrides
        for ov in override_models:
            key = (ov.provider, ov.id)
            if key in merged_map:
                base_m = merged_map[key]
                new_cw = (
                    ov.context_window
                    if ov.context_window is not None
                    else base_m.context_window
                )
                new_in_price = (
                    ov.input_price_per_mtok
                    if ov.input_price_per_mtok is not None
                    else base_m.input_price_per_mtok
                )
                new_out_price = (
                    ov.output_price_per_mtok
                    if ov.output_price_per_mtok is not None
                    else base_m.output_price_per_mtok
                )
                # Combine tags preserving uniqueness and order
                combined_tags: list[str] = list(base_m.tags)
                for t in ov.tags:
                    if t not in combined_tags:
                        combined_tags.append(t)

                merged_map[key] = ModelInfo(
                    id=base_m.id,
                    provider=base_m.provider,
                    context_window=new_cw,
                    input_price_per_mtok=new_in_price,
                    output_price_per_mtok=new_out_price,
                    tags=combined_tags,
                )
            else:
                merged_map[key] = ov

        # Apply provider default tags
        for (prov_name, _mid), m in list(merged_map.items()):
            defaults = provider_default_tags.get(prov_name)
            if defaults:
                updated_tags = list(m.tags)
                for dt in defaults:
                    if dt not in updated_tags:
                        updated_tags.append(dt)
                merged_map[(prov_name, _mid)] = m.model_copy(
                    update={"tags": updated_tags}
                )

        # Sort by provider, id
        final_models = sorted(
            merged_map.values(), key=lambda item: (item.provider, item.id)
        )

        self._write_cache_atomic(fetched_at, final_models)
        return statuses

    def list(
        self, *, provider: str | None = None, tag: str | None = None
    ) -> list[ModelInfo]:
        """List cached models, optionally filtered by provider and tag, sorted by (provider, id)."""
        _, models = self._load_cache()
        if provider is not None:
            models = [m for m in models if m.provider == provider]
        if tag is not None:
            models = [m for m in models if tag in m.tags]
        return sorted(models, key=lambda m: (m.provider, m.id))

    def get(self, provider: str, model_id: str) -> ModelInfo | None:
        """Retrieve a specific cached model by provider and id."""
        _, models = self._load_cache()
        for m in models:
            if m.provider == provider and m.id == model_id:
                return m
        return None

    def has_tag(self, provider: str, model_id: str, tag: str) -> bool:
        """Check if a specific model has the given tag."""
        m = self.get(provider, model_id)
        if m is None:
            return False
        return tag in m.tags

    def price_for(
        self, provider: str, model_id: str
    ) -> tuple[float | None, float | None]:
        """Return (input_price_per_mtok, output_price_per_mtok) for a model."""
        m = self.get(provider, model_id)
        if m is None:
            return None, None
        return m.input_price_per_mtok, m.output_price_per_mtok

    def age_s(self, provider: str) -> float | None:
        """Return seconds since the provider catalog was last fetched, or None if never fetched."""
        fetched_at, _ = self._load_cache()
        ts = fetched_at.get(provider)
        if ts is None:
            return None
        return max(0.0, self.clock() - ts)
