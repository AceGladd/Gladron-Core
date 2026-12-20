"""Model registry, metadata cache, and configuration overrides for LLM providers."""

from __future__ import annotations

import json
import logging
import math
import time
import tomllib
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import httpx

from app.core.errors import ValidationFailure
from app.llm.types import LLMAuthError, ModelInfo, ProviderClient

logger = logging.getLogger(__name__)

KNOWN_TAGS: Final[frozenset[str]] = frozenset({
    "reasoning",
    "coding",
    "cheap",
    "local",
    "vision",
    "free_tier_may_train",
})

DEFAULT_OVERRIDES_PATH: Final[Path] = Path(__file__).resolve().parent / "models.toml"
DEFAULT_OPENROUTER_CATALOG_URL: Final[str] = "https://openrouter.ai/api/v1/models"
DEFAULT_TTL_S: Final[float] = 3600.0
_OPENROUTER_PUBLIC_CACHE_KEY: Final[str] = "_openrouter_public"

_OPENROUTER_PREFIX_MAP: Final[dict[str, str]] = {
    "google": "gemini",
    "x-ai": "xai",
    "meta-llama": "meta",
    "mistralai": "mistral",
    "anthropic": "anthropic",
    "openai": "openai",
    "deepseek": "deepseek",
    "qwen": "qwen",
    "groq": "groq",
}
_OPENROUTER_SLUG_PROVIDERS: Final[frozenset[str]] = frozenset({
    "gemini",
    "anthropic",
    "openai",
    "deepseek",
    "xai",
    "mistral",
    "qwen",
})

_SEED_META_STORE: dict[Path, dict[tuple[str, str], dict[str, str | None]]] = {}


def _parse_overrides_file(
    path: Path,
) -> tuple[
    list[ModelInfo],
    dict[str, list[str]],
    dict[tuple[str, str], dict[str, str | None]],
]:
    if not path.is_file():
        return [], {}, {}

    try:
        content = path.read_text(encoding="utf-8")
        data = tomllib.loads(content)
    except Exception as exc:
        raise ValidationFailure(f"Failed to parse TOML configuration {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValidationFailure(f"Invalid TOML root in {path}: expected table")

    models: list[ModelInfo] = []
    meta_map: dict[tuple[str, str], dict[str, str | None]] = {}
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

            prov_clean = prov.strip()
            mid_clean = mid.strip()

            tags_raw = entry.get("tags", [])
            if not isinstance(tags_raw, list):
                raise ValidationFailure(
                    f"tags must be a list in model override {prov_clean}/{mid_clean}"
                )

            tags: list[str] = []
            for t in tags_raw:
                if not isinstance(t, str) or t not in KNOWN_TAGS:
                    raise ValidationFailure(f"Unknown model tag: {t!r}")
                if t not in tags:
                    tags.append(t)

            cw = entry.get("context_window")
            context_window = (
                int(cw) if isinstance(cw, (int, float)) and not isinstance(cw, bool) else None
            )

            max_out_raw = entry.get("max_output_tokens")
            if max_out_raw is not None and (
                isinstance(max_out_raw, bool)
                or not isinstance(max_out_raw, int)
                or max_out_raw <= 0
            ):
                raise ValidationFailure(
                    f"max_output_tokens must be a positive int in {prov_clean}/{mid_clean}"
                )
            max_output_tokens = max_out_raw if isinstance(max_out_raw, int) else None

            in_p = entry.get("input_price_per_mtok")
            input_price = (
                float(in_p) if isinstance(in_p, (int, float)) and not isinstance(in_p, bool) else None
            )

            out_p = entry.get("output_price_per_mtok")
            output_price = (
                float(out_p)
                if isinstance(out_p, (int, float)) and not isinstance(out_p, bool)
                else None
            )

            cr_p = entry.get("cache_read_price_per_mtok")
            cache_read_price = (
                float(cr_p) if isinstance(cr_p, (int, float)) and not isinstance(cr_p, bool) else None
            )

            cw_p = entry.get("cache_write_price_per_mtok")
            cache_write_price = (
                float(cw_p) if isinstance(cw_p, (int, float)) and not isinstance(cw_p, bool) else None
            )

            zdr_raw = entry.get("zdr_supported", False)
            if not isinstance(zdr_raw, bool):
                raise ValidationFailure(
                    f"zdr_supported must be a bool in {prov_clean}/{mid_clean}"
                )

            ret_warn_raw = entry.get("retention_warning")
            if ret_warn_raw is not None and not isinstance(ret_warn_raw, str):
                raise ValidationFailure(
                    f"retention_warning must be a string in {prov_clean}/{mid_clean}"
                )
            retention_warning = (
                ret_warn_raw.strip()
                if isinstance(ret_warn_raw, str) and ret_warn_raw.strip()
                else None
            )

            cliff_tok_raw = entry.get("price_cliff_tokens")
            if cliff_tok_raw is not None and (
                isinstance(cliff_tok_raw, bool)
                or not isinstance(cliff_tok_raw, int)
                or cliff_tok_raw <= 0
            ):
                raise ValidationFailure(
                    f"price_cliff_tokens must be a positive int in {prov_clean}/{mid_clean}"
                )
            price_cliff_tokens = cliff_tok_raw if isinstance(cliff_tok_raw, int) else None

            cliff_mult_raw = entry.get("price_cliff_multiplier")
            if cliff_mult_raw is not None and (
                isinstance(cliff_mult_raw, bool)
                or not isinstance(cliff_mult_raw, (int, float))
                or float(cliff_mult_raw) < 1.0
            ):
                raise ValidationFailure(
                    f"price_cliff_multiplier must be >= 1.0 in {prov_clean}/{mid_clean}"
                )
            price_cliff_multiplier = (
                float(cliff_mult_raw) if isinstance(cliff_mult_raw, (int, float)) else None
            )

            strip_raw = entry.get("strip_sampling_params", False)
            if not isinstance(strip_raw, bool):
                raise ValidationFailure(
                    f"strip_sampling_params must be a bool in {prov_clean}/{mid_clean}"
                )

            num_ctx_raw = entry.get("default_num_ctx")
            if num_ctx_raw is not None and (
                isinstance(num_ctx_raw, bool)
                or not isinstance(num_ctx_raw, int)
                or num_ctx_raw < 1024
            ):
                raise ValidationFailure(
                    f"default_num_ctx must be an int >= 1024 in {prov_clean}/{mid_clean}"
                )
            default_num_ctx = num_ctx_raw if isinstance(num_ctx_raw, int) else None

            effort_raw = entry.get("effort_tiers", [])
            if not isinstance(effort_raw, list) or not all(
                isinstance(e, str) and e.strip() for e in effort_raw
            ):
                raise ValidationFailure(
                    f"effort_tiers must be a list of non-empty strings in {prov_clean}/{mid_clean}"
                )
            effort_tiers = [e.strip() for e in effort_raw]

            src_raw = entry.get("source")
            if src_raw is not None and not isinstance(src_raw, str):
                raise ValidationFailure(
                    f"source must be a string in model override {prov_clean}/{mid_clean}"
                )
            ver_raw = entry.get("verified_at")
            if ver_raw is not None and not isinstance(ver_raw, str):
                raise ValidationFailure(
                    f"verified_at must be a string in model override {prov_clean}/{mid_clean}"
                )

            meta_map[(prov_clean, mid_clean)] = {
                "source": src_raw.strip() if isinstance(src_raw, str) and src_raw.strip() else None,
                "verified_at": (
                    ver_raw.strip() if isinstance(ver_raw, str) and ver_raw.strip() else None
                ),
            }

            models.append(
                ModelInfo(
                    id=mid_clean,
                    provider=prov_clean,
                    context_window=context_window,
                    max_output_tokens=max_output_tokens,
                    input_price_per_mtok=input_price,
                    output_price_per_mtok=output_price,
                    cache_read_price_per_mtok=cache_read_price,
                    cache_write_price_per_mtok=cache_write_price,
                    zdr_supported=zdr_raw,
                    retention_warning=retention_warning,
                    price_cliff_tokens=price_cliff_tokens,
                    price_cliff_multiplier=price_cliff_multiplier,
                    strip_sampling_params=strip_raw,
                    default_num_ctx=default_num_ctx,
                    effort_tiers=effort_tiers,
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

    _SEED_META_STORE[path.resolve()] = meta_map
    return models, provider_defaults, meta_map


def load_overrides(path: Path) -> tuple[list[ModelInfo], dict[str, list[str]]]:
    """Load model overrides and provider default tags from a TOML configuration file."""
    models, provider_defaults, _ = _parse_overrides_file(path)
    return models, provider_defaults


def seed_metadata(
    path: Path | None = None,
) -> dict[tuple[str, str], dict[str, str | None]]:
    """Return a side map of (provider, id) -> {'source': ..., 'verified_at': ...} for seed entries."""
    target = (path if path is not None else DEFAULT_OVERRIDES_PATH).resolve()
    if target not in _SEED_META_STORE:
        _parse_overrides_file(target)
    return dict(_SEED_META_STORE.get(target, {}))


def _stat_mtime_ns(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _is_no_key_error(exc: Exception, client: ProviderClient) -> bool:
    if isinstance(exc, LLMAuthError) and "no api key" in str(exc).lower():
        return True
    keyless = getattr(client, "keyless", False)
    key_getter = getattr(client, "key_getter", None)
    if not keyless and callable(key_getter):
        try:
            if key_getter() is None:
                return True
        except Exception as getter_exc:
            _ignored = getter_exc
    base_url = str(getattr(client, "base_url", ""))
    return bool(
        keyless and any(h in base_url for h in ("localhost", "127.0.0.1", "::1"))
    )


def _parse_per_token_price(raw: object) -> float | None:
    """Convert USD-per-token price into USD-per-million-tokens (or None if negative/invalid)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            val = float(stripped)
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(val) or val < 0.0:
        return None
    return round(val * 1_000_000.0, 4)


def _infer_openrouter_tags(slug: str) -> list[str]:
    """Infer KNOWN_TAGS entries from an OpenRouter model slug."""
    lower = slug.lower()
    tags: list[str] = ["coding"]
    if any(kw in lower for kw in ("o3", "o4", "opus", "argon", "reason")):
        tags.append("reasoning")
    if any(kw in lower for kw in ("flash", "mini", "haiku")):
        tags.append("cheap")
    return [t for t in tags if t in KNOWN_TAGS]


def _parse_openrouter_catalog_item(raw: Mapping[str, object]) -> ModelInfo | None:
    """Parse one item from OpenRouter's /api/v1/models catalog into a ModelInfo."""
    raw_id = raw.get("id")
    if not isinstance(raw_id, str):
        return None
    clean_id = raw_id.strip()
    if "/" not in clean_id:
        return None

    prefix, slug = clean_id.split("/", 1)
    prefix_clean = prefix.strip().lower()
    slug_clean = slug.strip()
    if not prefix_clean or not slug_clean:
        return None

    pricing_raw = raw.get("pricing")
    if not isinstance(pricing_raw, Mapping):
        return None

    input_price = _parse_per_token_price(pricing_raw.get("prompt"))
    output_price = _parse_per_token_price(pricing_raw.get("completion"))
    if input_price is None or output_price is None:
        return None

    provider = _OPENROUTER_PREFIX_MAP.get(prefix_clean, "openrouter")
    model_id = slug_clean if provider in _OPENROUTER_SLUG_PROVIDERS else clean_id

    cw_raw = raw.get("context_length")
    context_window = (
        cw_raw
        if isinstance(cw_raw, int) and not isinstance(cw_raw, bool) and cw_raw > 0
        else None
    )

    return ModelInfo(
        id=model_id,
        provider=provider,
        context_window=context_window,
        input_price_per_mtok=input_price,
        output_price_per_mtok=output_price,
        tags=_infer_openrouter_tags(slug_clean),
    )


def _merge_live_model_info(existing: ModelInfo, incoming: ModelInfo) -> ModelInfo:
    """Merge live OpenRouter pricing/context metadata onto an existing ModelInfo."""
    merged_tags = list(existing.tags)
    for tag in incoming.tags:
        if tag not in merged_tags:
            merged_tags.append(tag)
    return ModelInfo(
        id=incoming.id,
        provider=incoming.provider,
        context_window=(
            incoming.context_window
            if incoming.context_window is not None
            else existing.context_window
        ),
        max_output_tokens=(
            incoming.max_output_tokens
            if incoming.max_output_tokens is not None
            else existing.max_output_tokens
        ),
        input_price_per_mtok=(
            incoming.input_price_per_mtok
            if incoming.input_price_per_mtok is not None
            else existing.input_price_per_mtok
        ),
        output_price_per_mtok=(
            incoming.output_price_per_mtok
            if incoming.output_price_per_mtok is not None
            else existing.output_price_per_mtok
        ),
        cache_read_price_per_mtok=(
            incoming.cache_read_price_per_mtok
            if incoming.cache_read_price_per_mtok is not None
            else existing.cache_read_price_per_mtok
        ),
        cache_write_price_per_mtok=(
            incoming.cache_write_price_per_mtok
            if incoming.cache_write_price_per_mtok is not None
            else existing.cache_write_price_per_mtok
        ),
        zdr_supported=incoming.zdr_supported or existing.zdr_supported,
        retention_warning=incoming.retention_warning or existing.retention_warning,
        price_cliff_tokens=(
            incoming.price_cliff_tokens
            if incoming.price_cliff_tokens is not None
            else existing.price_cliff_tokens
        ),
        price_cliff_multiplier=(
            incoming.price_cliff_multiplier
            if incoming.price_cliff_multiplier is not None
            else existing.price_cliff_multiplier
        ),
        strip_sampling_params=incoming.strip_sampling_params or existing.strip_sampling_params,
        default_num_ctx=(
            incoming.default_num_ctx
            if incoming.default_num_ctx is not None
            else existing.default_num_ctx
        ),
        effort_tiers=list(incoming.effort_tiers or existing.effort_tiers),
        tags=merged_tags,
    )


class ModelRegistry:
    """Discovers, caches, and indexes supported LLM models with pricing and tags.

    When ``overrides_path`` is ``None`` (the default), the packaged seed catalog
    at ``app/llm/models.toml`` is used so the composition root always has a
    populated catalog even before any live provider refresh.
    """

    def __init__(
        self,
        *,
        cache_path: Path,
        providers: Mapping[str, ProviderClient],
        overrides_path: Path | None = None,
        ttl_s: float = DEFAULT_TTL_S,
        clock: Callable[[], float] = time.time,
        openrouter_catalog_url: str = DEFAULT_OPENROUTER_CATALOG_URL,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cache_path = cache_path
        self.providers = dict(providers)
        self.overrides_path: Path = (
            overrides_path if overrides_path is not None else DEFAULT_OVERRIDES_PATH
        )
        self.ttl_s = ttl_s
        self.clock = clock
        self.openrouter_catalog_url = openrouter_catalog_url
        self._http_transport = http_transport

        self._memo_key: tuple[int | None, int | None] | None = None
        self._memo_models: list[ModelInfo] | None = None
        self._memo_by_key: dict[tuple[str, str], ModelInfo] = {}
        self._memo_fetched_at: dict[str, float] = {}
        self._memo_statuses: dict[str, str] = {}
        self._memo_seed_meta: dict[tuple[str, str], dict[str, str | None]] = {}

    def _invalidate_memo(self) -> None:
        self._memo_key = None
        self._memo_models = None
        self._memo_by_key = {}

    def _load_cache_full(
        self,
    ) -> tuple[dict[str, float], dict[str, str], list[ModelInfo]]:
        """Read cached model metadata, statuses, and fetch timestamps from disk safely."""
        if not self.cache_path.is_file():
            return {}, {}, []
        try:
            content = self.cache_path.read_text(encoding="utf-8")
            raw = json.loads(content)
            if not isinstance(raw, dict):
                return {}, {}, []

            fetched_at_raw = raw.get("fetched_at", {})
            fetched_at: dict[str, float] = {}
            if isinstance(fetched_at_raw, dict):
                for k, v in fetched_at_raw.items():
                    if isinstance(k, str) and isinstance(v, (int, float)):
                        fetched_at[k] = float(v)

            statuses_raw = raw.get("statuses", {})
            statuses: dict[str, str] = (
                {
                    k: v
                    for k, v in statuses_raw.items()
                    if isinstance(k, str) and isinstance(v, str)
                }
                if isinstance(statuses_raw, dict)
                else {}
            )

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
            return fetched_at, statuses, models
        except Exception:
            return {}, {}, []

    def _load_cache(self) -> tuple[dict[str, float], list[ModelInfo]]:
        """Read cached model metadata and fetch timestamps from disk safely."""
        fetched_at, _, models = self._load_cache_full()
        return fetched_at, models

    def _write_cache_atomic(
        self,
        fetched_at: dict[str, float],
        models: list[ModelInfo],
        statuses: Mapping[str, str] | None = None,
    ) -> None:
        """Atomically persist cache dictionary as JSON and invalidate memoized view."""
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        existing_statuses = dict(self._memo_statuses)
        if statuses is not None:
            existing_statuses.update(statuses)
        payload: dict[str, object] = {
            "fetched_at": fetched_at,
            "statuses": existing_statuses,
            "models": [m.model_dump() for m in models],
        }
        content = json.dumps(payload, indent=2)
        tmp_name = f"{self.cache_path.name}.tmp.{uuid.uuid4().hex}"
        tmp_path = self.cache_path.parent / tmp_name
        tmp_path.write_text(content, encoding="utf-8")
        tmp_path.replace(self.cache_path)
        self._invalidate_memo()

    def _merge_seed_and_cache(
        self,
        seed_models: list[ModelInfo],
        provider_default_tags: Mapping[str, list[str]],
        cached_models: list[ModelInfo],
    ) -> list[ModelInfo]:
        """Merge seed (overrides) and cache models keyed by (provider, id).

        Cache entries win for existence and take precedence when present, while
        seed fills missing price, context_window, and tags.
        """
        merged_map: dict[tuple[str, str], ModelInfo] = {}
        for m in cached_models:
            merged_map[(m.provider, m.id)] = m

        for ov in seed_models:
            key = (ov.provider, ov.id)
            if key in merged_map:
                base_m = merged_map[key]
                new_cw = (
                    base_m.context_window
                    if base_m.context_window is not None
                    else ov.context_window
                )
                new_in_price = (
                    base_m.input_price_per_mtok
                    if base_m.input_price_per_mtok is not None
                    else ov.input_price_per_mtok
                )
                new_out_price = (
                    base_m.output_price_per_mtok
                    if base_m.output_price_per_mtok is not None
                    else ov.output_price_per_mtok
                )
                new_cache_read_price = (
                    base_m.cache_read_price_per_mtok
                    if base_m.cache_read_price_per_mtok is not None
                    else ov.cache_read_price_per_mtok
                )
                new_cache_write_price = (
                    base_m.cache_write_price_per_mtok
                    if base_m.cache_write_price_per_mtok is not None
                    else ov.cache_write_price_per_mtok
                )
                combined_tags: list[str] = list(base_m.tags)
                for t in ov.tags:
                    if t not in combined_tags:
                        combined_tags.append(t)

                merged_map[key] = ModelInfo(
                    id=base_m.id,
                    provider=base_m.provider,
                    context_window=new_cw,
                    max_output_tokens=(
                        base_m.max_output_tokens
                        if base_m.max_output_tokens is not None
                        else ov.max_output_tokens
                    ),
                    input_price_per_mtok=new_in_price,
                    output_price_per_mtok=new_out_price,
                    cache_read_price_per_mtok=new_cache_read_price,
                    cache_write_price_per_mtok=new_cache_write_price,
                    zdr_supported=base_m.zdr_supported or ov.zdr_supported,
                    retention_warning=ov.retention_warning or base_m.retention_warning,
                    price_cliff_tokens=(
                        ov.price_cliff_tokens
                        if ov.price_cliff_tokens is not None
                        else base_m.price_cliff_tokens
                    ),
                    price_cliff_multiplier=(
                        ov.price_cliff_multiplier
                        if ov.price_cliff_multiplier is not None
                        else base_m.price_cliff_multiplier
                    ),
                    strip_sampling_params=(
                        ov.strip_sampling_params or base_m.strip_sampling_params
                    ),
                    default_num_ctx=(
                        ov.default_num_ctx
                        if ov.default_num_ctx is not None
                        else base_m.default_num_ctx
                    ),
                    effort_tiers=list(base_m.effort_tiers or ov.effort_tiers),
                    tags=combined_tags,
                )
            else:
                merged_map[key] = ov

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

        return sorted(
            merged_map.values(), key=lambda item: (item.provider, item.id)
        )

    def _ensure_merged(self) -> list[ModelInfo]:
        current_key = (
            _stat_mtime_ns(self.cache_path),
            _stat_mtime_ns(self.overrides_path),
        )
        if self._memo_models is not None and self._memo_key == current_key:
            return self._memo_models

        fetched_at, statuses, cached_models = self._load_cache_full()
        seed_models: list[ModelInfo] = []
        provider_default_tags: dict[str, list[str]] = {}
        seed_meta: dict[tuple[str, str], dict[str, str | None]] = {}
        if self.overrides_path is not None:
            seed_models, provider_default_tags, seed_meta = _parse_overrides_file(
                self.overrides_path
            )

        merged = self._merge_seed_and_cache(
            seed_models, provider_default_tags, cached_models
        )
        self._memo_key = current_key
        self._memo_models = merged
        self._memo_by_key = {(m.provider, m.id): m for m in merged}
        self._memo_fetched_at = fetched_at
        self._memo_statuses = statuses
        self._memo_seed_meta = seed_meta
        return merged

    def seed_metadata(self) -> dict[tuple[str, str], dict[str, str | None]]:
        """Return seed source and verified_at metadata for this registry's overrides_path."""
        self._ensure_merged()
        return dict(self._memo_seed_meta)

    async def _fetch_openrouter_public(
        self,
        now: float,
        fetched_at: dict[str, float],
        *,
        force: bool,
    ) -> dict[str, list[ModelInfo]]:
        """Fetch keyless OpenRouter catalog and return parsed models grouped by provider."""
        last_public = fetched_at.get(_OPENROUTER_PUBLIC_CACHE_KEY)
        if not force and last_public is not None and (now - last_public) < self.ttl_s:
            return {}

        try:
            async with httpx.AsyncClient(
                timeout=10.0,
                transport=self._http_transport,
            ) as http_client:
                resp = await http_client.get(self.openrouter_catalog_url)
            if resp.status_code != 200:
                return {}
            body = resp.json()
        except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
            logger.debug("OpenRouter catalog fetch failed: %s", exc.__class__.__name__)
            return {}

        if not isinstance(body, Mapping):
            return {}
        data_raw = body.get("data")
        if not isinstance(data_raw, list):
            return {}

        parsed_by_provider: dict[str, list[ModelInfo]] = {}
        for item in data_raw:
            if not isinstance(item, Mapping):
                continue
            parsed = _parse_openrouter_catalog_item(item)
            if parsed is None:
                continue
            parsed_by_provider.setdefault(parsed.provider, []).append(parsed)
        return parsed_by_provider

    def _should_fetch_openrouter_public(self, provider: str | None) -> bool:
        """Return True when keyless OpenRouter public catalog fetch should run."""
        if provider == "openrouter":
            return True
        if provider is not None:
            return False
        return (
            not self.providers
            or "openrouter" in self.providers
            or self._http_transport is not None
            or self.openrouter_catalog_url != DEFAULT_OPENROUTER_CATALOG_URL
        )

    async def refresh(
        self, provider: str | None = None, *, force: bool = False
    ) -> dict[str, str]:
        """Query providers and OpenRouter public catalog, then update the on-disk cache."""
        fetched_at, persisted_statuses, cached_models = self._load_cache_full()
        pre_fetched_at = dict(fetched_at)

        models_by_provider: dict[str, list[ModelInfo]] = {}
        for m in cached_models:
            models_by_provider.setdefault(m.provider, []).append(m)

        statuses: dict[str, str] = {}
        now = self.clock()
        openrouter_enriched: dict[tuple[str, str], ModelInfo] = {}

        if self._should_fetch_openrouter_public(provider):
            or_by_provider = await self._fetch_openrouter_public(
                now, fetched_at, force=force
            )
            if or_by_provider:
                fetched_at[_OPENROUTER_PUBLIC_CACHE_KEY] = now
                fetched_at["openrouter"] = now
                statuses["openrouter"] = "ok"
                for prov_key, or_models in or_by_provider.items():
                    fetched_at[prov_key] = now
                    existing_map: dict[str, ModelInfo] = {
                        m.id: m for m in models_by_provider.get(prov_key, [])
                    }
                    for parsed in or_models:
                        openrouter_enriched[(parsed.provider, parsed.id)] = parsed
                        if parsed.id in existing_map:
                            existing_map[parsed.id] = _merge_live_model_info(
                                existing_map[parsed.id], parsed
                            )
                        else:
                            existing_map[parsed.id] = parsed
                    models_by_provider[prov_key] = list(existing_map.values())

        target_providers = (
            [provider] if provider is not None else list(self.providers.keys())
        )

        for prov_name in target_providers:
            client = self.providers.get(prov_name)
            if client is None:
                if prov_name == "openrouter":
                    if "openrouter" in statuses:
                        continue
                    last_or = pre_fetched_at.get(_OPENROUTER_PUBLIC_CACHE_KEY)
                    if not force and last_or is not None and (now - last_or) < self.ttl_s:
                        statuses["openrouter"] = "cached"
                        continue
                statuses[prov_name] = "error: KeyError"
                continue

            last_fetched = pre_fetched_at.get(prov_name)
            if not force and last_fetched is not None and (now - last_fetched) < self.ttl_s:
                statuses[prov_name] = "cached"
                continue

            keyless = getattr(client, "keyless", False)
            key_getter = getattr(client, "key_getter", None)
            if not keyless and callable(key_getter) and key_getter() is None:
                if prov_name == "openrouter" and statuses.get("openrouter") == "ok":
                    continue
                statuses[prov_name] = "no_key"
                continue

            is_avail_fn = getattr(client, "is_available", None)
            if callable(is_avail_fn) and not is_avail_fn():
                statuses[prov_name] = "no_key"
                continue

            try:
                fetched_models = await client.list_models()
                merged_fetched: list[ModelInfo] = []
                for fm in fetched_models:
                    enriched = openrouter_enriched.get((fm.provider, fm.id))
                    if enriched is not None:
                        merged_fetched.append(_merge_live_model_info(enriched, fm))
                    else:
                        merged_fetched.append(fm)
                models_by_provider[prov_name] = merged_fetched
                fetched_at[prov_name] = now
                statuses[prov_name] = "ok"
            except Exception as exc:
                if _is_no_key_error(exc, client):
                    statuses[prov_name] = "no_key"
                else:
                    statuses[prov_name] = f"error: {exc.__class__.__name__}"

        override_models: list[ModelInfo] = []
        provider_default_tags: dict[str, list[str]] = {}
        if self.overrides_path is not None:
            override_models, provider_default_tags = load_overrides(self.overrides_path)

        live_models: list[ModelInfo] = [
            m for p_models in models_by_provider.values() for m in p_models
        ]
        final_models = self._merge_seed_and_cache(
            override_models, provider_default_tags, live_models
        )

        all_statuses = dict(persisted_statuses)
        all_statuses.update(statuses)
        self._memo_statuses = all_statuses
        self._write_cache_atomic(fetched_at, final_models, statuses=all_statuses)
        return statuses

    def register_custom_model(self, info: ModelInfo) -> ModelInfo:
        """Add or replace a custom model entry in the on-disk cache and return it."""
        fetched_at, statuses, cached_models = self._load_cache_full()
        updated: list[ModelInfo] = [
            m for m in cached_models if (m.provider, m.id) != (info.provider, info.id)
        ]
        updated.append(info)
        self._write_cache_atomic(fetched_at, updated, statuses=statuses)
        self._invalidate_memo()
        return info

    def catalog_status(self) -> dict[str, dict[str, object]]:
        """Return per-brand catalog status including model count, fetched_at, status, and live flag."""
        models = self._ensure_merged()
        counts: dict[str, int] = {}
        for m in models:
            counts[m.provider] = counts.get(m.provider, 0) + 1

        all_brands: list[str] = list(self.providers.keys())
        for prov in sorted(counts.keys()):
            if prov not in all_brands:
                all_brands.append(prov)

        result: dict[str, dict[str, object]] = {}
        for brand in all_brands:
            ts = self._memo_fetched_at.get(brand)
            iso_ts: str | None = None
            if ts is not None:
                iso_ts = (
                    datetime.fromtimestamp(ts, tz=UTC)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
            st = self._memo_statuses.get(brand)
            if st is None:
                st = "cached" if ts is not None else "seed"
            live = ts is not None and st in ("ok", "cached")
            result[brand] = {
                "models": counts.get(brand, 0),
                "fetched_at": iso_ts,
                "status": st,
                "live": live,
            }
        return result

    def list(
        self, *, provider: str | None = None, tag: str | None = None
    ) -> list[ModelInfo]:
        """List merged (seed and cache) models, optionally filtered by provider and tag."""
        models = self._ensure_merged()
        if provider is not None:
            models = [m for m in models if m.provider == provider]
        if tag is not None:
            models = [m for m in models if tag in m.tags]
        return list(models)

    def get(self, provider: str, model_id: str) -> ModelInfo | None:
        """Retrieve a specific model from the merged (seed and cache) catalog."""
        self._ensure_merged()
        return self._memo_by_key.get((provider, model_id))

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

    def cache_prices_for(
        self, provider: str, model_id: str
    ) -> tuple[float | None, float | None]:
        """Return (cache_read_price_per_mtok, cache_write_price_per_mtok) for a model."""
        m = self.get(provider, model_id)
        if m is None:
            return None, None
        return m.cache_read_price_per_mtok, m.cache_write_price_per_mtok

    def age_s(self, provider: str) -> float | None:
        """Return seconds since the provider catalog was last fetched, or None if never fetched."""
        self._ensure_merged()
        ts = self._memo_fetched_at.get(provider)
        if ts is None:
            return None
        return max(0.0, self.clock() - ts)


async def discover_ollama_tags(
    base_url: str = "http://localhost:11434",
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 5.0,
) -> list[str]:
    """Query local Ollama GET /api/tags and return sorted installed model names."""
    url = f"{base_url.rstrip('/').removesuffix('/v1')}/api/tags"
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return []
        payload = resp.json()
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        return []
    if not isinstance(payload, Mapping):
        return []
    models_raw = payload.get("models")
    if not isinstance(models_raw, list):
        return []
    names: list[str] = []
    for item in models_raw:
        if isinstance(item, Mapping):
            name = item.get("name")
            if isinstance(name, str) and name.strip() and name.strip() not in names:
                names.append(name.strip())
    return sorted(names)


async def inspect_ollama_ps(
    base_url: str = "http://localhost:11434",
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 5.0,
) -> list[dict[str, object]]:
    """Query local Ollama GET /api/ps and return active loaded model runtime entries."""
    url = f"{base_url.rstrip('/').removesuffix('/v1')}/api/ps"
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return []
        payload = resp.json()
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        return []
    if not isinstance(payload, Mapping):
        return []
    models_raw = payload.get("models")
    if not isinstance(models_raw, list):
        return []
    return [dict(item) for item in models_raw if isinstance(item, Mapping)]


async def discover_provider_models(
    provider_name: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 10.0,
) -> list[str]:
    """Dynamically discover models via Ollama /api/tags or keyed /v1/models endpoints."""
    prov = provider_name.strip().lower()
    if prov == "ollama":
        return await discover_ollama_tags(
            base_url or "http://localhost:11434",
            transport=transport,
            timeout_s=min(timeout_s, 5.0),
        )
    if not api_key or not api_key.strip():
        return []
    if prov == "anthropic":
        url = f"{(base_url or 'https://api.anthropic.com/v1').rstrip('/')}/models"
        headers = {"x-api-key": api_key.strip(), "anthropic-version": "2023-06-01"}
    elif prov == "openai":
        url = f"{(base_url or 'https://api.openai.com/v1').rstrip('/')}/models"
        headers = {"Authorization": f"Bearer {api_key.strip()}"}
    else:
        return []
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code != 200:
            return []
        payload = resp.json()
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        return []
    if not isinstance(payload, Mapping):
        return []
    items = payload.get("data")
    if not isinstance(items, list):
        return []
    ids: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            mid = item.get("id")
            if isinstance(mid, str) and mid.strip() and mid.strip() not in ids:
                ids.append(mid.strip())
    return sorted(ids)


_SEED_CACHE: list[ModelInfo] | None = None


def _all_seed_models() -> list[ModelInfo]:
    global _SEED_CACHE
    if _SEED_CACHE is None:
        models, _, _ = _parse_overrides_file(DEFAULT_OVERRIDES_PATH)
        _SEED_CACHE = models
    return list(_SEED_CACHE)


def seed_models_for_provider(provider: str) -> tuple[ModelInfo, ...]:
    """Return curated seed ModelInfo entries from models.toml for one provider."""
    target = provider.strip().lower()
    return tuple(m for m in _all_seed_models() if m.provider.lower() == target)


def seed_strip_sampling_models() -> frozenset[str]:
    """Return lowercase model IDs from models.toml requiring temperature/top_p stripping."""
    return frozenset(m.id.strip().lower() for m in _all_seed_models() if m.strip_sampling_params)


def seed_flat_rate_recommendations() -> tuple[str, ...]:
    """Return flat-rate >=1M context models without a price cliff (Google + Anthropic ZDR)."""
    models = _all_seed_models()
    flat = [
        m
        for m in models
        if (m.context_window or 0) >= 1_000_000 and m.price_cliff_tokens is None
    ]
    gem = [
        m.id
        for m in sorted(
            (m for m in flat if m.provider == "gemini" and "reasoning" in m.tags),
            key=lambda x: x.input_price_per_mtok or 0.0,
        )
    ]
    ant = [
        m.id
        for m in sorted(
            (m for m in flat if m.provider == "anthropic" and m.zdr_supported),
            key=lambda x: -(x.input_price_per_mtok or 0.0),
        )
    ]
    ordered: list[str] = []
    for mid in (*gem[:2], *ant[:1]):
        if mid not in ordered:
            ordered.append(mid)
    return tuple(ordered)
