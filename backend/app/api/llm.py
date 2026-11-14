"""API router for LLM configuration, model catalog, routing, privacy policies, usage, and testing."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.errors import NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.security import SecretVault
from app.core.types import FrozenModel
from app.db.models_core import Project
from app.db.models_ext import CostLedger
from app.db.session import session_scope
from app.llm.factory import PROVIDER_BRANDS
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter
from app.llm.types import (
    PURPOSES,
    CompletionRequest,
    LLMMessage,
    ModelInfo,
    ProviderClient,
)
from app.memory.brain_store import validate_project_id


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


def _is_key_set_for_brand(
    brand_id: str,
    vault_key: str | None,
    keyless: bool,
    vault: SecretVault | None,
    providers: Mapping[str, ProviderClient],
) -> bool:
    if keyless:
        return True
    if vault is not None and vault_key is not None and (
        vault.has(vault_key) or vault.has(brand_id)
    ):
        return True
    client = providers.get(brand_id)
    if client is not None:
        kg = getattr(client, "key_getter", None)
        if callable(kg):
            try:
                return kg() is not None
            except Exception as exc:
                _err = exc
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
) -> APIRouter:
    """Build and configure the FastAPI router for LLM management endpoints."""
    api_router = APIRouter(
        tags=["llm"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    bg_refresh_task: asyncio.Task[dict[str, str]] | None = None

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
        for brand in PROVIDER_BRANDS:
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
        """List all 10 provider brands with key presence (never values) and catalog status."""
        return _build_brands_list()

    @api_router.get("/api/llm/catalog")
    async def get_catalog() -> dict[str, object]:
        """Return both provider brands and the merged model catalog in a single response."""
        models = registry.list()
        return {
            "brands": _build_brands_list(),
            "models": [m.model_dump() for m in models],
        }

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

        req = CompletionRequest(
            model=body.model,
            messages=[LLMMessage(role="user", content="Reply with OK")],
            max_tokens=5,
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
            return {"routes": routes}

    @api_router.put("/api/projects/{project_id}/llm/routes")
    async def put_project_routes(
        project_id: str, body: PutRoutesRequest
    ) -> dict[str, Any]:
        """Update task purpose routing designations (including default and fallback) for a project."""
        valid_id = validate_project_id(project_id)

        for purpose, route_entry in body.routes.items():
            if purpose != "default" and purpose not in PURPOSES:
                raise ValidationFailure(
                    f"Unknown purpose: {purpose!r}",
                    details={"purpose": purpose},
                )
            if route_entry.provider not in providers:
                raise ValidationFailure(
                    f"Unknown provider: {route_entry.provider!r}",
                    details={"provider": route_entry.provider},
                )
            if not route_entry.custom:
                m = registry.get(route_entry.provider, route_entry.model)
                if m is None:
                    raise ValidationFailure(
                        f"Model {route_entry.model!r} not in registry for "
                        f"provider {route_entry.provider!r}",
                        details={
                            "provider": route_entry.provider,
                            "model": route_entry.model,
                        },
                    )

            fb_prov = (
                route_entry.fallback_provider.strip()
                if route_entry.fallback_provider is not None
                and route_entry.fallback_provider.strip()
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
                if fb_prov == route_entry.provider and fb_mod == route_entry.model:
                    raise ValidationFailure(
                        "Fallback route must differ from primary route",
                        details={
                            "provider": route_entry.provider,
                            "model": route_entry.model,
                        },
                    )
                if not route_entry.custom:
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
                purpose: route_entry.model_dump()
                for purpose, route_entry in body.routes.items()
            }
            s_json["llm"] = llm_cfg
            proj.settings_json = s_json
            session.commit()

        return {
            "routes": {
                purpose: route_entry.model_dump()
                for purpose, route_entry in body.routes.items()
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

    return api_router
