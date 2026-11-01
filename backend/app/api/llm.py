"""API router for LLM configuration, model catalog, routing, privacy policies, and testing."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.errors import NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.db.models_core import Project
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter
from app.llm.types import PURPOSES, CompletionRequest, LLMMessage, ProviderClient
from app.memory.brain_store import validate_project_id


class RefreshModelsRequest(FrozenModel):
    """Payload to trigger provider model catalog refresh."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str | None = None
    force: bool = False


class RouteEntry(FrozenModel):
    """Routing destination for a specific purpose."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str
    model: str
    custom: bool = False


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


def build_llm_router(
    *,
    token_auth: TokenAuth,
    registry: ModelRegistry,
    router: LLMRouter,
    providers: Mapping[str, ProviderClient],
    session_factory: sessionmaker[Session],
) -> APIRouter:
    """Build and configure the FastAPI router for LLM management endpoints."""
    api_router = APIRouter(
        tags=["llm"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @api_router.get("/api/llm/models")
    async def list_models(
        provider: str | None = Query(default=None),
        tag: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List registered LLM models, optionally filtered by provider and capability tag."""
        prov = provider.strip() if provider is not None and provider.strip() else None
        t = tag.strip() if tag is not None and tag.strip() else None
        models = registry.list(provider=prov, tag=t)
        return [m.model_dump() for m in models]

    @api_router.post("/api/llm/models/refresh")
    async def refresh_models(body: RefreshModelsRequest) -> dict[str, str]:
        """Trigger a catalog refresh from upstream provider APIs."""
        return await registry.refresh(provider=body.provider, force=body.force)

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
        """Update task purpose routing designations for a project."""
        valid_id = validate_project_id(project_id)

        for purpose, route_entry in body.routes.items():
            if purpose not in PURPOSES:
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

    return api_router
