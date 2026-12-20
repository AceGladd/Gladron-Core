"""API router for LLM configuration, model catalog, routing, privacy policies, usage, and testing."""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.config import DEFAULT_EXECUTION_MODE, ExecutionMode, Settings
from app.core.errors import GladronError, NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.security import SecretVault
from app.core.types import FrozenModel, ProbeResult
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.db.session import session_scope
from app.llm.cli_backends import ClaudeCliProvider, CodexCliProvider
from app.llm.factory import (
    PROVIDER_BRANDS,
    VAULT_KEY_NAMES,
    _build_default_routes_for_provider,
    _resolve_mode_default_routes,
)
from app.llm.model_sync import (
    TIER_KEYS,
    ModelTiersProfile,
    PartialModelTiers,
    ProjectModelTiersResponse,
    TierModelSlot,
    UnifiedModelProfile,
    apply_project_model_tiers,
    apply_unified_selection,
    is_cli_provider_available,
    load_global_model_tiers,
    provider_for_tool_id,
    resolve_project_execution_mode,
    resolve_project_model_tiers,
    resolve_unified_profile,
    save_global_model_tiers,
    tool_id_for_provider,
)
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, Route
from app.llm.types import (
    PURPOSES,
    CompletionRequest,
    LLMMessage,
    ModelInfo,
    ProviderClient,
)
from app.memory.brain_store import BrainStore, validate_project_id
from app.workers.cli_catalog import list_cli_catalog


class ProjectEconomicsSummary(FrozenModel):
    """Summary of project token usage and measured cost efficiency metrics."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    project_id: str
    total_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    total_cost_usd: float = 0.0
    cache_savings_usd: float = 0.0


def _normalize_execution_mode(
    raw: object,
    default: ExecutionMode = DEFAULT_EXECUTION_MODE,
) -> ExecutionMode:
    if isinstance(raw, str) and raw in ("cli", "direct_api", "hybrid"):
        return raw  # type: ignore[return-value]  # validated against literal set
    return default


def _configured_api_brands(
    vault: SecretVault | None,
    vault_key_names: Mapping[str, str],
) -> list[str]:
    if vault is None:
        return []
    return sorted(
        brand_id for brand_id, vk in vault_key_names.items() if vault.has(vk) or vault.has(brand_id)
    )


def _list_available_cli_providers(providers: Mapping[str, ProviderClient]) -> list[str]:
    return sorted(
        name for name, client in providers.items() if is_cli_provider_available(client)
    )


class RefreshModelsRequest(FrozenModel):
    """Payload to trigger provider model catalog refresh."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str | None = None
    force: bool = False


class RouteEntry(FrozenModel):
    """Routing destination and optional quota fallback for a specific purpose or default."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str
    model: str
    custom: bool = False
    fallback_provider: str | None = None
    fallback_model: str | None = None


class PutRoutesRequest(FrozenModel):
    """Payload to configure project model routes per purpose."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    routes: dict[str, RouteEntry]


class PrivacyConfig(FrozenModel):
    """Privacy restrictions and vendor training acknowledgments."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    local_only: bool = False
    acknowledged_providers: list[str] = Field(default_factory=list)


class TestLLMRequest(FrozenModel):
    """Payload to perform a lightweight connectivity test on a provider and model."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str
    model: str


class BudgetUpdateRequest(FrozenModel):
    """Payload to update a project's daily LLM spending cap in USD."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    budget: float | None = Field(default=None, ge=0.0, le=100000.0)
    budget_usd: float | None = Field(default=None, ge=0.0, le=100000.0)


class PutUnifiedProfileRequest(FrozenModel):
    """Single-choice CLI tool + primary + optional small/fast model profile selection payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    tool_id: str | None = None
    provider: str = ""
    model: str = Field(min_length=1, max_length=200)
    small_task_provider: str | None = None
    small_task_model: str | None = Field(default=None, max_length=200)
    execution_mode: ExecutionMode | None = None
    preserve_custom_overrides: bool = False


class CustomEndpointRequest(FrozenModel):
    """Payload to register a custom OpenAI-compatible or local LLM model endpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str
    base_url: str
    model_id: str
    display_name: str | None = None
    context_window: int = Field(default=128000, ge=1024)
    input_price_per_mtok: float = Field(default=0.0, ge=0.0)
    output_price_per_mtok: float = Field(default=0.0, ge=0.0)


class PutGlobalExecutionModeRequest(FrozenModel):
    """Payload to switch Gladron Core's global execution mode without restart."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    mode: ExecutionMode


class PutProjectExecutionModeRequest(FrozenModel):
    """Payload to configure or clear a per-project execution mode override."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    mode: ExecutionMode | None = None
    use_global: bool = False
    cli_provider: str | None = None


class PutProjectModelTiersRequest(FrozenModel):
    """Payload to configure project 4-tier global inheritance and optional per-tier overrides."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    use_global_models: bool = True
    tiers: PartialModelTiers | None = None


def _is_key_set_for_brand(
    brand_id: str,
    vault_key: str | None,
    keyless: bool,
    vault: SecretVault | None,
    providers: Mapping[str, ProviderClient],
) -> bool:
    client = providers.get(brand_id)
    is_avail_fn = getattr(client, "is_available", None) if client is not None else None
    if callable(is_avail_fn):
        try:
            return bool(is_avail_fn())
        except Exception as exc:
            _err = exc
            return False
    if keyless:
        return True
    if vault is not None and vault_key is not None and (
        vault.has(vault_key) or vault.has(brand_id)
    ):
        return True
    if client is not None:
        kg = getattr(client, "key_getter", None)
        if callable(kg):
            try:
                return kg() is not None
            except Exception as exc:
                _err = exc
    return False


_CLI_MODEL_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
CORE_LLM_PROVIDER_IDS: frozenset[str] = frozenset({"gemini", "codex_cli", "claude_cli"})


def _normalize_route_provider(provider: str) -> str:
    """Normalize short CLI provider aliases to canonical provider identifiers."""
    cleaned = provider.strip()
    if cleaned == "codex":
        return "codex_cli"
    if cleaned == "claude_code":
        return "claude_cli"
    return cleaned


def _is_valid_cli_route_model(provider: str, model: str) -> bool:
    """Return True when a CLI provider carries a valid dynamic CLI model slug."""
    if provider.endswith("_cli"):
        return bool(_CLI_MODEL_SLUG_RE.match(model.strip()))
    return False


def _format_iso_utc(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, str):
        return value
    return str(value)


def build_llm_router(
    *,
    token_auth: TokenAuth,
    registry: ModelRegistry,
    router: LLMRouter,
    providers: Mapping[str, ProviderClient],
    session_factory: sessionmaker[Session],
    vault: SecretVault | None = None,
    settings_store: Callable[[], Settings] | None = None,
    save_execution_mode: Callable[[ExecutionMode], None] | None = None,
    worker_registry: Any | None = None,
    custom_clis_dir: Path | None = None,
    brain_for: Callable[[str], BrainStore] | None = None,
    data_root: Path | None = None,
) -> APIRouter:
    """Build and configure the FastAPI router for LLM management endpoints."""
    api_router = APIRouter(
        tags=["llm"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    fallback_global_mode: list[ExecutionMode] = [DEFAULT_EXECUTION_MODE]
    in_memory_global_tiers: list[ModelTiersProfile | None] = [None]
    bg_refresh_task: asyncio.Task[dict[str, str]] | None = None

    def _validate_tier_slot(tier_name: str, slot: TierModelSlot) -> TierModelSlot:
        norm_provider = _normalize_route_provider(slot.provider)
        model_clean = slot.model.strip()
        if norm_provider not in providers:
            raise ValidationFailure(
                f"Unknown provider for {tier_name}: {slot.provider!r}",
                details={"tier": tier_name, "provider": slot.provider},
            )
        if not model_clean:
            raise ValidationFailure(
                f"Model must not be empty for {tier_name}",
                details={"tier": tier_name},
            )
        if not _is_valid_cli_route_model(norm_provider, model_clean):
            m = registry.get(norm_provider, model_clean)
            if m is None:
                raise ValidationFailure(
                    f"Model {model_clean!r} not in registry for provider {norm_provider!r}",
                    details={"tier": tier_name, "provider": norm_provider, "model": model_clean},
                )
        eff_tool = (
            slot.tool_id.strip()
            if slot.tool_id is not None and slot.tool_id.strip()
            else tool_id_for_provider(norm_provider)
        )
        return TierModelSlot(provider=norm_provider, model=model_clean, tool_id=eff_tool)

    def _load_global_tiers() -> ModelTiersProfile:
        if data_root is not None:
            return load_global_model_tiers(data_root, registry.list())
        if in_memory_global_tiers[0] is not None:
            return in_memory_global_tiers[0]
        return load_global_model_tiers(None, registry.list())

    def _save_global_tiers(profile: ModelTiersProfile) -> ModelTiersProfile:
        if data_root is not None:
            return save_global_model_tiers(data_root, profile)
        in_memory_global_tiers[0] = profile
        return profile

    def _current_global_mode() -> ExecutionMode:
        if settings_store is not None:
            try:
                return _normalize_execution_mode(
                    getattr(settings_store(), "execution_mode", DEFAULT_EXECUTION_MODE),
                    DEFAULT_EXECUTION_MODE,
                )
            except Exception:
                return fallback_global_mode[0]
        return fallback_global_mode[0]

    async def _probe_workers_safe() -> dict[str, ProbeResult] | None:
        if worker_registry is None:
            return None
        probe_fn = getattr(worker_registry, "probe_all", None)
        if not callable(probe_fn):
            return None
        try:
            raw = await probe_fn()
            if isinstance(raw, Mapping):
                return {
                    str(k): v
                    for k, v in raw.items()
                    if isinstance(v, ProbeResult)
                }
        except Exception:
            return None
        return None

    async def _installed_cli_tools_safe(
        worker_probes: Mapping[str, ProbeResult] | None,
    ) -> list[str]:
        if worker_probes is not None:
            ok_names = {name for name, probe in worker_probes.items() if probe.ok}
            aliases = getattr(worker_registry, "_aliases", None)
            if isinstance(aliases, Mapping):
                for alias_name, target_name in aliases.items():
                    if target_name in ok_names:
                        ok_names.add(str(alias_name))
            return sorted(ok_names)
        try:
            from app.workers.custom_cli_store import load_custom_cli_manifests

            manifests: list[Any] = []
            if custom_clis_dir is not None:
                manifests, _errs = await asyncio.to_thread(
                    load_custom_cli_manifests, custom_clis_dir
                )
            entries = await asyncio.to_thread(
                list_cli_catalog,
                registry,
                custom_manifests=manifests,
            )
            return [entry.tool_id for entry in entries if entry.installed]
        except Exception:
            return []

    def _global_mode_response() -> dict[str, Any]:
        mode = _current_global_mode()
        return {
            "mode": mode,
            "available_modes": ["cli", "direct_api", "hybrid"],
            "configured_api_providers": _configured_api_brands(vault, VAULT_KEY_NAMES),
            "available_cli_providers": _list_available_cli_providers(providers),
        }

    async def _project_execution_mode_payload(
        project_id: str,
        s_json: Mapping[str, object],
    ) -> dict[str, Any]:
        global_mode = _current_global_mode()
        mode, source, cli_provider = resolve_project_execution_mode(
            s_json,
            global_mode=global_mode,
        )
        worker_probes = await _probe_workers_safe()
        installed_tools = await _installed_cli_tools_safe(worker_probes)
        cli_ready = _list_available_cli_providers(providers)
        api_ready = _configured_api_brands(vault, VAULT_KEY_NAMES)
        active_cli = cli_provider if cli_provider in cli_ready else (cli_ready[0] if cli_ready else "")
        ready = (
            bool(cli_ready)
            if mode == "cli"
            else (bool(api_ready) if mode == "direct_api" else bool(cli_ready or api_ready))
        )
        preflight_dict: dict[str, Any] = {
            "ready": ready,
            "mode": mode,
            "active_cli_provider": active_cli,
            "available_cli_providers": cli_ready,
            "configured_api_providers": api_ready,
            "installed_cli_tools": installed_tools,
        }
        return {
            "project_id": project_id,
            "mode": mode,
            "global_mode": global_mode,
            "source": source,
            "cli_provider": active_cli or cli_provider,
            "preflight": preflight_dict,
        }

    def _build_brands_list() -> list[dict[str, object]]:
        cat_status = registry.catalog_status()
        items: list[dict[str, object]] = []
        for brand in PROVIDER_BRANDS:
            st_info = cat_status.get(brand.id, {})
            key_set = _is_key_set_for_brand(
                brand.id,
                brand.vault_key,
                brand.keyless,
                vault,
                providers,
            )
            models_cnt = st_info.get("models", 0)
            items.append(
                {
                    "id": brand.id,
                    "label": brand.label,
                    "keyless": brand.keyless,
                    "local": brand.local,
                    "key_set": key_set,
                    "models": models_cnt if isinstance(models_cnt, int) else 0,
                    "status": str(st_info.get("status", "seed")),
                    "fetched_at": st_info.get("fetched_at"),
                }
            )
        return items

    def _any_keyed_brand_stale() -> bool:
        if settings_store is not None:
            current_settings = settings_store()
            show_extra = bool(getattr(current_settings, "show_extra_providers", False))
            raw_enabled = getattr(current_settings, "enabled_providers", None)
            enabled_set: frozenset[str] = (
                frozenset(str(p).strip() for p in raw_enabled if str(p).strip())
                if isinstance(raw_enabled, (list, tuple, set, frozenset))
                else CORE_LLM_PROVIDER_IDS
            )
        else:
            show_extra = True
            enabled_set = CORE_LLM_PROVIDER_IDS
        for brand in PROVIDER_BRANDS:
            if not show_extra and brand.id not in enabled_set:
                continue
            if brand.keyless or brand.id not in providers:
                continue
            age = registry.age_s(brand.id)
            if age is None or age > registry.ttl_s:
                return True
        return False

    def _schedule_single_flight_refresh_if_stale() -> None:
        nonlocal bg_refresh_task
        if not _any_keyed_brand_stale():
            return
        if bg_refresh_task is not None and not bg_refresh_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            bg_refresh_task = loop.create_task(registry.refresh(force=False))
        except RuntimeError:
            return

    @api_router.get("/api/llm/brands")
    async def list_brands() -> list[dict[str, object]]:
        """List all provider brands with key/CLI readiness (never values) and catalog status."""
        return await asyncio.to_thread(_build_brands_list)

    @api_router.get("/api/llm/catalog")
    async def get_catalog() -> dict[str, object]:
        """Return both provider brands and the merged model catalog in a single response."""
        brands = await asyncio.to_thread(_build_brands_list)
        models = registry.list()
        codex = providers.get("codex_cli")
        if isinstance(codex, CodexCliProvider):
            models = [model for model in models if model.provider != codex.name]
            brand = next((row for row in brands if row["id"] == codex.name), None)
            if brand is not None:
                try:
                    live_models = await codex.list_models() if brand["key_set"] else []
                except GladronError:
                    live_models = []
                    brand["status"] = "error"
                brand["models"] = len(live_models)
                models.extend(live_models)
        claude = providers.get("claude_cli")
        if isinstance(claude, ClaudeCliProvider):
            models = [model for model in models if model.provider != claude.name]
            c_brand = next((row for row in brands if row["id"] == claude.name), None)
            if c_brand is not None:
                c_models = await claude.list_models()
                c_brand["models"] = len(c_models)
                models.extend(c_models)
        return {"brands": brands, "models": [model.model_dump() for model in models]}

    @api_router.get("/api/llm/models")
    async def list_models(
        provider: str | None = Query(default=None),
        tag: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List registered LLM models, triggering a single-flight background refresh when stale."""
        _schedule_single_flight_refresh_if_stale()
        prov = provider.strip() if provider is not None and provider.strip() else None
        t = tag.strip() if tag is not None and tag.strip() else None
        models = registry.list(provider=prov, tag=t)
        return [m.model_dump() for m in models]

    @api_router.post("/api/llm/models/refresh")
    async def refresh_models(body: RefreshModelsRequest) -> dict[str, Any]:
        """Trigger a catalog refresh from upstream provider APIs and include catalog_status."""
        statuses = await registry.refresh(provider=body.provider, force=body.force)
        result: dict[str, Any] = dict(statuses)
        result["catalog_status"] = registry.catalog_status()
        return result

    @api_router.post("/api/llm/endpoints")
    async def register_custom_endpoint(req: CustomEndpointRequest) -> dict[str, Any]:
        """Validate and register a custom LLM endpoint model in the model registry cache."""
        provider_clean = req.provider.strip()
        model_id_clean = req.model_id.strip()
        base_url_clean = req.base_url.strip()

        if not provider_clean:
            raise ValidationFailure("provider must not be empty")
        if not model_id_clean:
            raise ValidationFailure("model_id must not be empty")
        if not base_url_clean.startswith(("http://", "https://")):
            raise ValidationFailure(
                "base_url must start with http:// or https://",
                details={"base_url": base_url_clean},
            )
        after_scheme = base_url_clean.split("://", 1)[1].strip()
        if not after_scheme:
            raise ValidationFailure(
                "base_url must include a host",
                details={"base_url": base_url_clean},
            )

        info = ModelInfo(
            id=model_id_clean,
            provider=provider_clean,
            context_window=req.context_window,
            input_price_per_mtok=req.input_price_per_mtok,
            output_price_per_mtok=req.output_price_per_mtok,
            tags=["coding"],
        )
        registered = registry.register_custom_model(info)
        return {
            "registered": True,
            "model": registered.model_dump(),
            "base_url": base_url_clean,
        }

    @api_router.post("/api/llm/test")
    async def test_provider_model(body: TestLLMRequest) -> dict[str, Any]:
        """Execute a 5-token ping against a provider/model and report latency or sanitized error."""
        t0 = time.monotonic()
        provider_client = providers.get(body.provider)
        if provider_client is None:
            return {
                "ok": False,
                "error_code": "PROVIDER_NOT_CONFIGURED",
                "latency_ms": 0,
            }

        if isinstance(provider_client, (CodexCliProvider, ClaudeCliProvider)):
            ready = await provider_client.health_check()
            return {
                "ok": ready,
                "error_code": None if ready else "LLM_AUTH_ERROR",
                "latency_ms": int((time.monotonic() - t0) * 1000),
            }

        req = CompletionRequest(
            model=body.model,
            messages=[LLMMessage(role="user", content="Reply with OK")],
            max_tokens=64,
            timeout_s=15.0,
        )
        try:
            await provider_client.complete(req)
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": True,
                "error_code": None,
                "latency_ms": latency_ms,
            }
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            code = getattr(exc, "code", exc.__class__.__name__)
            if not isinstance(code, str):
                code = exc.__class__.__name__
            return {
                "ok": False,
                "error_code": code,
                "latency_ms": latency_ms,
            }

    @api_router.get("/api/projects/{project_id}/llm/routes")
    async def get_project_routes(project_id: str) -> dict[str, Any]:
        """Retrieve task purpose routing designations for a project."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            llm_cfg = s_json.get("llm", {}) if isinstance(s_json, dict) else {}
            routes = llm_cfg.get("routes", {}) if isinstance(llm_cfg, dict) else {}
            effective_routes: dict[str, Any] = {}
            default_source = "explicit" if routes else "unset"
            mode, _source, _pref = resolve_project_execution_mode(
                s_json,
                global_mode=_current_global_mode(),
            )
            if not routes:
                resolved: dict[str, Route] = {}
                resolved_source = "unset"
                if vault is not None:
                    resolved, resolved_source = _resolve_mode_default_routes(
                        s_json=s_json,
                        vault=vault,
                        providers=providers,
                        vault_key_names=VAULT_KEY_NAMES,
                        models=registry.list(),
                        global_mode=_current_global_mode(),
                    )
                if resolved:
                    default_source = resolved_source
                    for purpose, route in resolved.items():
                        entry: dict[str, Any] = {
                            "provider": route.provider,
                            "model": route.model,
                        }
                        if route.fallback_provider is not None:
                            entry["fallback_provider"] = route.fallback_provider
                        if route.fallback_model is not None:
                            entry["fallback_model"] = route.fallback_model
                        effective_routes[purpose] = entry
            else:
                # Heal any stale/missing purpose routes dynamically against the live synced catalog
                all_models = registry.list()
                valid_by_provider: dict[str, set[str]] = {}
                for m in all_models:
                    valid_by_provider.setdefault(m.provider, set()).add(m.id)

                default_entry = routes.get("default")
                seed_provider: str | None = (
                    str(default_entry.get("provider"))
                    if isinstance(default_entry, dict) and default_entry.get("provider")
                    else None
                )
                if seed_provider is None:
                    for val in routes.values():
                        if isinstance(val, dict) and val.get("provider"):
                            seed_provider = str(val.get("provider"))
                            break

                recommended: dict[str, Route] = {}
                if seed_provider and valid_by_provider.get(seed_provider):
                    recommended = _build_default_routes_for_provider(seed_provider, all_models)

                if recommended:
                    for purpose_key in ("default", *PURPOSES):
                        existing_entry = routes.get(purpose_key)
                        if isinstance(existing_entry, dict):
                            ep = str(existing_entry.get("provider") or "")
                            em = str(existing_entry.get("model") or "")
                            is_custom = bool(existing_entry.get("custom", False))
                            known_models = valid_by_provider.get(ep, set())
                            model_valid = bool(em) and (
                                is_custom or not known_models or em in known_models
                            )
                            if model_valid:
                                healed = dict(existing_entry)
                                fb_p = str(healed.get("fallback_provider") or "")
                                fb_m = str(healed.get("fallback_model") or "")
                                fb_known = valid_by_provider.get(fb_p, set())
                                if fb_p and fb_m and fb_known and fb_m not in fb_known:
                                    rec = recommended.get(purpose_key)
                                    if rec and rec.fallback_model:
                                        healed["fallback_provider"] = rec.fallback_provider
                                        healed["fallback_model"] = rec.fallback_model
                                effective_routes[purpose_key] = healed
                                continue
                        rec_route = recommended.get(purpose_key)
                        if rec_route is not None:
                            rec_entry: dict[str, Any] = {
                                "provider": rec_route.provider,
                                "model": rec_route.model,
                            }
                            if rec_route.fallback_provider is not None:
                                rec_entry["fallback_provider"] = rec_route.fallback_provider
                            if rec_route.fallback_model is not None:
                                rec_entry["fallback_model"] = rec_route.fallback_model
                            effective_routes[purpose_key] = rec_entry
            return {
                "routes": routes,
                "effective_routes": effective_routes,
                "default_source": default_source,
                "execution_mode": mode,
            }

    @api_router.put("/api/projects/{project_id}/llm/routes")
    async def put_project_routes(
        project_id: str, body: PutRoutesRequest
    ) -> dict[str, Any]:
        """Update task purpose routing designations (including default and fallback) for a project."""
        valid_id = validate_project_id(project_id)
        normalized_routes: dict[str, RouteEntry] = {}

        for purpose, route_entry in body.routes.items():
            if purpose != "default" and purpose not in PURPOSES:
                raise ValidationFailure(
                    f"Unknown purpose: {purpose!r}",
                    details={"purpose": purpose},
                )
            norm_provider = _normalize_route_provider(route_entry.provider)
            if norm_provider not in providers:
                raise ValidationFailure(
                    f"Unknown provider: {route_entry.provider!r}",
                    details={"provider": route_entry.provider},
                )
            if not route_entry.custom and not _is_valid_cli_route_model(
                norm_provider, route_entry.model
            ):
                m = registry.get(norm_provider, route_entry.model)
                if m is None:
                    raise ValidationFailure(
                        f"Model {route_entry.model!r} not in registry for "
                        f"provider {norm_provider!r}",
                        details={
                            "provider": norm_provider,
                            "model": route_entry.model,
                        },
                    )

            fb_prov_raw = (
                route_entry.fallback_provider.strip()
                if route_entry.fallback_provider is not None
                and route_entry.fallback_provider.strip()
                else None
            )
            fb_prov = (
                _normalize_route_provider(fb_prov_raw)
                if fb_prov_raw is not None
                else None
            )
            fb_mod = (
                route_entry.fallback_model.strip()
                if route_entry.fallback_model is not None
                and route_entry.fallback_model.strip()
                else None
            )
            if (fb_prov is None) != (fb_mod is None):
                raise ValidationFailure(
                    "Both fallback_provider and fallback_model must be provided together",
                    details={"purpose": purpose},
                )
            if fb_prov is not None and fb_mod is not None:
                if fb_prov not in providers:
                    raise ValidationFailure(
                        f"Unknown fallback provider: {fb_prov!r}",
                        details={"fallback_provider": fb_prov},
                    )
                if fb_prov == norm_provider and fb_mod == route_entry.model:
                    raise ValidationFailure(
                        "Fallback route must differ from primary route",
                        details={
                            "provider": norm_provider,
                            "model": route_entry.model,
                        },
                    )
                if not route_entry.custom and not _is_valid_cli_route_model(
                    fb_prov, fb_mod
                ):
                    fb_m_info = registry.get(fb_prov, fb_mod)
                    if fb_m_info is None:
                        raise ValidationFailure(
                            f"Fallback model {fb_mod!r} not in registry for "
                            f"provider {fb_prov!r}",
                            details={
                                "fallback_provider": fb_prov,
                                "fallback_model": fb_mod,
                            },
                        )

            normalized_routes[purpose] = RouteEntry(
                provider=norm_provider,
                model=route_entry.model.strip(),
                custom=route_entry.custom,
                fallback_provider=fb_prov,
                fallback_model=fb_mod,
            )

        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            llm_cfg = dict(s_json.get("llm", {})) if isinstance(s_json.get("llm"), dict) else {}
            llm_cfg["routes"] = {
                purpose: entry.model_dump()
                for purpose, entry in normalized_routes.items()
            }
            s_json["llm"] = llm_cfg
            proj.settings_json = s_json
            session.commit()

        return {
            "routes": {
                purpose: entry.model_dump()
                for purpose, entry in normalized_routes.items()
            }
        }

    @api_router.get("/api/projects/{project_id}/llm/privacy")
    async def get_project_privacy(project_id: str) -> dict[str, Any]:
        """Retrieve privacy mode and acknowledged providers for a project."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            llm_cfg = s_json.get("llm", {}) if isinstance(s_json, dict) else {}
            privacy = llm_cfg.get("privacy", {}) if isinstance(llm_cfg, dict) else {}
            return {
                "local_only": bool(privacy.get("local_only", False)),
                "acknowledged_providers": list(privacy.get("acknowledged_providers", [])),
            }

    @api_router.put("/api/projects/{project_id}/llm/privacy")
    async def put_project_privacy(
        project_id: str, body: PrivacyConfig
    ) -> dict[str, Any]:
        """Update privacy mode and acknowledged providers for a project."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            llm_cfg = dict(s_json.get("llm", {})) if isinstance(s_json.get("llm"), dict) else {}
            llm_cfg["privacy"] = body.model_dump()
            s_json["llm"] = llm_cfg
            proj.settings_json = s_json
            session.commit()
            return body.model_dump()

    @api_router.get("/api/projects/{project_id}/llm/budget")
    async def get_project_budget(project_id: str) -> dict[str, Any]:
        """Retrieve current daily LLM budget spending metrics for a project."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
        return router.budget_status(valid_id)

    @api_router.put("/api/projects/{project_id}/llm/budget")
    async def put_project_budget(
        project_id: str,
        req: BudgetUpdateRequest,
    ) -> dict[str, Any]:
        """Persist a project's daily LLM budget limit and return updated budget status."""
        new_budget = req.budget if req.budget is not None else req.budget_usd
        if new_budget is None:
            raise ValidationFailure("budget is required")
        if not math.isfinite(new_budget):
            raise ValidationFailure("budget must be finite")

        valid_id = validate_project_id(project_id)
        with session_scope(session_factory) as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            raw_llm = s_json.get("llm")
            llm_sec = dict(raw_llm) if isinstance(raw_llm, dict) else {}
            llm_sec["daily_budget_usd"] = float(new_budget)
            s_json["llm"] = llm_sec
            proj.settings_json = s_json
        return router.budget_status(valid_id)

    @api_router.get("/api/projects/{project_id}/llm/usage")
    async def get_project_usage(project_id: str) -> dict[str, Any]:
        """Aggregate LLM token usage, calls, and cost per (provider, model) in SQL for a project."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )

            group_stmt = (
                select(
                    CostLedger.provider,
                    CostLedger.model,
                    func.coalesce(func.sum(CostLedger.tokens_in), 0),
                    func.coalesce(func.sum(CostLedger.tokens_out), 0),
                    func.count(CostLedger.id),
                    func.coalesce(func.sum(CostLedger.estimated_cost_usd), 0.0),
                    func.max(CostLedger.created_at),
                )
                .where(CostLedger.project_id == valid_id)
                .group_by(CostLedger.provider, CostLedger.model)
                .order_by(CostLedger.provider, CostLedger.model)
            )
            grouped_rows = session.execute(group_stmt).all()

            totals_stmt = select(
                func.coalesce(func.sum(CostLedger.tokens_in), 0),
                func.coalesce(func.sum(CostLedger.tokens_out), 0),
                func.count(CostLedger.id),
                func.coalesce(func.sum(CostLedger.estimated_cost_usd), 0.0),
            ).where(CostLedger.project_id == valid_id)
            tot_row = session.execute(totals_stmt).one()

        by_model: list[dict[str, object]] = [
            {
                "provider": str(r[0]),
                "model": str(r[1]),
                "tokens_in": int(r[2] or 0),
                "tokens_out": int(r[3] or 0),
                "calls": int(r[4] or 0),
                "cost_usd": float(r[5] or 0.0),
                "last_used_at": _format_iso_utc(r[6]),
            }
            for r in grouped_rows
        ]

        totals: dict[str, object] = {
            "tokens_in": int(tot_row[0] or 0),
            "tokens_out": int(tot_row[1] or 0),
            "calls": int(tot_row[2] or 0),
            "cost_usd": float(tot_row[3] or 0.0),
        }

        b_status = router.budget_status(valid_id)
        raw_spent = b_status.get("spent_today")
        spent_today = float(raw_spent) if isinstance(raw_spent, (int, float)) else 0.0
        raw_budget = b_status.get("budget")
        daily_budget = (
            float(raw_budget) if isinstance(raw_budget, (int, float)) else None
        )

        return {
            "by_model": by_model,
            "items": by_model,
            "totals": totals,
            "spent_today_usd": spent_today,
            "daily_budget_usd": daily_budget,
        }

    @api_router.get("/api/llm/execution-mode")
    async def get_global_execution_mode() -> dict[str, Any]:
        """Return global default execution mode and detected capabilities."""
        return _global_mode_response()

    @api_router.put("/api/llm/execution-mode")
    async def put_global_execution_mode(
        body: PutGlobalExecutionModeRequest,
    ) -> dict[str, Any]:
        """Switch global default execution mode at runtime without restart."""
        fallback_global_mode[0] = body.mode
        if save_execution_mode is not None:
            save_execution_mode(body.mode)
        return _global_mode_response()

    @api_router.get("/api/projects/{project_id}/execution-mode")
    async def get_project_execution_mode(project_id: str) -> dict[str, Any]:
        """Return resolved execution mode and preflight readiness for a project."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
        return await _project_execution_mode_payload(valid_id, s_json)

    @api_router.put("/api/projects/{project_id}/execution-mode")
    async def put_project_execution_mode(
        project_id: str,
        body: PutProjectExecutionModeRequest,
    ) -> dict[str, Any]:
        """Set or reset a per-project execution mode override and evaluate readiness."""
        valid_id = validate_project_id(project_id)
        if not body.use_global and body.mode is None:
            raise ValidationFailure(
                "Either provide mode or set use_global=true",
                details={"project_id": valid_id},
            )
        with session_scope(session_factory) as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            raw_exec = s_json.get("execution")
            exec_cfg = dict(raw_exec) if isinstance(raw_exec, dict) else {}
            if body.use_global:
                s_json.pop("execution_mode", None)
                exec_cfg.pop("mode", None)
                if body.cli_provider is None:
                    exec_cfg.pop("cli_provider", None)
            else:
                s_json["execution_mode"] = body.mode
                exec_cfg["mode"] = body.mode
            if body.cli_provider is not None:
                cli_clean = body.cli_provider.strip()
                if cli_clean:
                    if cli_clean not in providers:
                        raise ValidationFailure(
                            f"Unknown CLI provider: {body.cli_provider!r}",
                            details={"cli_provider": body.cli_provider},
                        )
                    exec_cfg["cli_provider"] = cli_clean
                else:
                    exec_cfg.pop("cli_provider", None)
            if exec_cfg:
                s_json["execution"] = exec_cfg
            else:
                s_json.pop("execution", None)
            proj.settings_json = s_json
        return await _project_execution_mode_payload(valid_id, s_json)

    @api_router.get("/api/projects/{project_id}/execution-mode/preflight")
    async def get_project_execution_mode_preflight(project_id: str) -> dict[str, Any]:
        """Run instant preflight readiness check for the project's active execution mode."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
        payload = await _project_execution_mode_payload(valid_id, s_json)
        return dict(payload["preflight"])

    @api_router.get("/api/projects/{project_id}/profile", response_model=UnifiedModelProfile)
    async def get_project_unified_profile(project_id: str) -> UnifiedModelProfile:
        """Return single-source unified CLI tool + 2-tier model profile for a project."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
        global_mode = _normalize_execution_mode(
            getattr(settings_store(), "execution_mode", DEFAULT_EXECUTION_MODE)
            if settings_store is not None
            else DEFAULT_EXECUTION_MODE
        )
        return resolve_unified_profile(
            s_json,
            global_mode=global_mode,
            vault=vault,
            providers=providers,
            catalog_models=registry.list(),
        )

    @api_router.put("/api/projects/{project_id}/profile", response_model=UnifiedModelProfile)
    async def put_project_unified_profile(
        project_id: str,
        body: PutUnifiedProfileRequest,
    ) -> UnifiedModelProfile:
        """Atomically persist CLI tool + primary model and synchronize all 2-tier routes."""
        valid_id = validate_project_id(project_id)
        catalog = registry.list()
        eff_provider = body.provider.strip() or provider_for_tool_id(body.tool_id)
        with session_scope(session_factory) as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            updated = apply_unified_selection(
                s_json,
                tool_id=body.tool_id,
                provider_id=eff_provider,
                primary_model_id=body.model,
                catalog_models=catalog,
                preserve_custom_overrides=body.preserve_custom_overrides,
                execution_mode=body.execution_mode,
                small_task_provider=body.small_task_provider,
                small_task_model=body.small_task_model,
            )
            proj.settings_json = updated
        global_mode = _normalize_execution_mode(
            getattr(settings_store(), "execution_mode", DEFAULT_EXECUTION_MODE)
            if settings_store is not None
            else DEFAULT_EXECUTION_MODE
        )
        return resolve_unified_profile(
            updated,
            global_mode=global_mode,
            vault=vault,
            providers=providers,
            catalog_models=catalog,
        )

    @api_router.get("/api/llm/tiers/global", response_model=ModelTiersProfile)
    async def get_global_model_tiers() -> ModelTiersProfile:
        """Return the canonical Global 4-Tier Model Profile (T1 Architect -> T4 Fast)."""
        return _load_global_tiers()

    @api_router.put("/api/llm/tiers/global", response_model=ModelTiersProfile)
    async def put_global_model_tiers(body: ModelTiersProfile) -> ModelTiersProfile:
        """Validate and persist the Global 4-Tier Model Profile to global_model_tiers.json."""
        validated = ModelTiersProfile(
            tier1_architect=_validate_tier_slot("tier1_architect", body.tier1_architect),
            tier2_coder=_validate_tier_slot("tier2_coder", body.tier2_coder),
            tier3_reviewer=_validate_tier_slot("tier3_reviewer", body.tier3_reviewer),
            tier4_fast=_validate_tier_slot("tier4_fast", body.tier4_fast),
        )
        saved = _save_global_tiers(validated)
        with session_scope(session_factory) as session:
            projects = session.query(Project).all()
            for proj in projects:
                s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
                if s_json.get("use_global_models") is False:
                    continue
                proj.settings_json = apply_project_model_tiers(
                    s_json,
                    use_global_models=True,
                    overrides=PartialModelTiers(),
                    global_profile=saved,
                )
        return saved

    @api_router.get(
        "/api/projects/{project_id}/llm/tiers",
        response_model=ProjectModelTiersResponse,
    )
    async def get_project_model_tiers(project_id: str) -> ProjectModelTiersResponse:
        """Return project 4-tier settings with resolved Global inheritance and overrides."""
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
        global_prof = _load_global_tiers()
        use_global, overrides, effective, inherited = resolve_project_model_tiers(
            s_json,
            global_profile=global_prof,
        )
        return ProjectModelTiersResponse(
            project_id=valid_id,
            use_global_models=use_global,
            overrides=overrides,
            effective=effective,
            global_profile=global_prof,
            inherited_tiers=inherited,
        )

    @api_router.put(
        "/api/projects/{project_id}/llm/tiers",
        response_model=ProjectModelTiersResponse,
    )
    async def put_project_model_tiers(
        project_id: str,
        body: PutProjectModelTiersRequest,
    ) -> ProjectModelTiersResponse:
        """Persist per-project use_global_models flag and optional partial 4-tier overrides."""
        valid_id = validate_project_id(project_id)
        validated_overrides = PartialModelTiers()
        if body.tiers is not None:
            slots: dict[str, TierModelSlot | None] = {}
            for tk in TIER_KEYS:
                raw_slot = body.tiers.slot_for(tk)
                slots[tk] = _validate_tier_slot(tk, raw_slot) if raw_slot is not None else None
            validated_overrides = PartialModelTiers(
                tier1_architect=slots["tier1_architect"],
                tier2_coder=slots["tier2_coder"],
                tier3_reviewer=slots["tier3_reviewer"],
                tier4_fast=slots["tier4_fast"],
            )

        global_prof = _load_global_tiers()
        with session_scope(session_factory) as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            updated = apply_project_model_tiers(
                s_json,
                use_global_models=body.use_global_models,
                overrides=validated_overrides,
                global_profile=global_prof,
            )
            proj.settings_json = updated

        use_global, overrides, effective, inherited = resolve_project_model_tiers(
            updated,
            global_profile=global_prof,
        )
        return ProjectModelTiersResponse(
            project_id=valid_id,
            use_global_models=use_global,
            overrides=overrides,
            effective=effective,
            global_profile=global_prof,
            inherited_tiers=inherited,
        )

    @api_router.get(
        "/api/projects/{project_id}/economics/summary",
        response_model=ProjectEconomicsSummary,
    )
    async def get_project_economics_summary(project_id: str) -> ProjectEconomicsSummary:
        """Return measured token usage and cost totals from CostLedger."""
        valid_id = validate_project_id(project_id)
        _ = brain_for
        with session_factory() as session:
            stmt = select(
                func.count(CostLedger.id),
                func.coalesce(func.sum(CostLedger.tokens_in), 0),
                func.coalesce(func.sum(CostLedger.tokens_out), 0),
                func.coalesce(func.sum(CostLedger.estimated_cost_usd), 0.0),
                func.coalesce(func.sum(CostLedger.cache_savings_usd), 0.0),
            ).where(CostLedger.project_id == valid_id)
            row = session.execute(stmt).one()
        return ProjectEconomicsSummary(
            project_id=valid_id,
            total_calls=int(row[0] or 0),
            tokens_in=int(row[1] or 0),
            tokens_out=int(row[2] or 0),
            total_cost_usd=float(row[3] or 0.0),
            cache_savings_usd=float(row[4] or 0.0),
        )

    return api_router
