"""API router for techintel: tech-lock, components, update radar, proposals, and dependency flow."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.enums import ProposalStatus
from app.core.errors import ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.db.models_ext import DependencyProfile, TechComponent, UpdateProposal
from app.memory.actor import UserActor
from app.memory.brain_store import validate_project_id
from app.techintel.flow import DependencyFlow
from app.techintel.radar import TechRadar
from app.techintel.tech_lock import load_lock


class RefreshRequestBody(FrozenModel):
    """Payload to trigger proactive radar scan."""

    project_id: str | None = None
    force: bool = False


class ProposeRequestBody(FrozenModel):
    """Payload to evaluate and propose adding a new dependency."""

    project_id: str | None = None
    name: str
    ecosystem: Literal["pypi", "npm"]
    purpose: str


class MaintRequestBody(FrozenModel):
    """Payload to approve an update proposal and create a maintenance module."""

    project_id: str
    update_proposal_id: str


def _validate_optional_project_id(project_id: str | None) -> str | None:
    """Validate 32-hex project id when provided, permitting None."""
    if project_id is None:
        return None
    return validate_project_id(project_id)


def build_techintel_router(
    *,
    token_auth: TokenAuth,
    radar: TechRadar,
    flow: DependencyFlow,
    lock_path_for: Callable[[str | None], Path],
    session_factory: sessionmaker[Session],
) -> APIRouter:
    """Build and configure the FastAPI router for technology intelligence endpoints."""
    router = APIRouter(
        prefix="/api/techintel",
        tags=["techintel"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.get("/lock")
    async def get_lock(project_id: str | None = Query(default=None)) -> dict[str, Any]:
        """Retrieve tech-lock document as JSON for a project or the core framework."""
        valid_id = _validate_optional_project_id(project_id)
        path = lock_path_for(valid_id)
        lock = load_lock(path)
        return lock.model_dump(by_alias=True, mode="json")

    @router.get("/components")
    async def get_components(
        project_id: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List tracked tech components from the database."""
        valid_id = _validate_optional_project_id(project_id)
        with session_factory() as session:
            stmt = select(TechComponent)
            if valid_id is not None:
                stmt = stmt.where(TechComponent.project_id == valid_id)
            else:
                stmt = stmt.where(TechComponent.project_id.is_(None))
            stmt = stmt.order_by(TechComponent.component_id.asc())
            rows = session.scalars(stmt).all()
            return [
                {
                    "id": c.id,
                    "project_id": c.project_id,
                    "component_id": c.component_id,
                    "kind": c.kind,
                    "pinned": c.pinned,
                    "latest_stable": c.latest_stable,
                    "status": c.status,
                    "license": c.license,
                    "data_json": c.data_json,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                    "updated_at": c.updated_at.isoformat() if c.updated_at else None,
                }
                for c in rows
            ]

    @router.get("/updates")
    async def get_updates(
        project_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List version update proposals, newest first, for maintenance decision workflows."""
        valid_id = _validate_optional_project_id(project_id)
        with session_factory() as session:
            stmt = select(UpdateProposal)
            if valid_id is not None:
                stmt = stmt.where(UpdateProposal.project_id == valid_id)
            else:
                stmt = stmt.where(UpdateProposal.project_id.is_(None))

            if status is not None:
                status_upper = status.upper()
                if status_upper not in ProposalStatus.__members__:
                    raise ValidationFailure(f"invalid status: {status}")
                stmt = stmt.where(UpdateProposal.status == ProposalStatus(status_upper))

            stmt = stmt.order_by(UpdateProposal.created_at.desc())
            rows = session.scalars(stmt).all()
            return [
                {
                    "id": u.id,
                    "project_id": u.project_id,
                    "component_id": u.component_id,
                    "current_version": u.current_version,
                    "proposed_version": u.proposed_version,
                    "severity": u.severity,
                    "status": u.status.value if hasattr(u.status, "value") else str(u.status),
                    "evidence_json": u.evidence_json,
                    "created_at": u.created_at.isoformat() if u.created_at else None,
                    "updated_at": u.updated_at.isoformat() if u.updated_at else None,
                }
                for u in rows
            ]

    @router.post("/refresh")
    async def refresh_radar(body: RefreshRequestBody) -> dict[str, Any]:
        """Trigger a tech radar scan and return the resulting RadarReport."""
        valid_id = _validate_optional_project_id(body.project_id)
        report = radar.refresh(valid_id, force=body.force)
        return asdict(report)

    @router.get("/profiles")
    async def get_profiles(
        project_id: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List stored reputation and security dependency profiles, newest first."""
        valid_id = _validate_optional_project_id(project_id)
        with session_factory() as session:
            stmt = select(DependencyProfile)
            if valid_id is not None:
                stmt = stmt.where(DependencyProfile.project_id == valid_id)
            else:
                stmt = stmt.where(DependencyProfile.project_id.is_(None))
            stmt = stmt.order_by(DependencyProfile.created_at.desc())
            rows = session.scalars(stmt).all()
            return [
                {
                    "id": p.id,
                    "project_id": p.project_id,
                    "name": p.name,
                    "ecosystem": p.ecosystem,
                    "version": p.version,
                    "verdict": p.verdict.value if hasattr(p.verdict, "value") else str(p.verdict),
                    "profile_json": p.profile_json,
                    "evidence_json": p.evidence_json,
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "updated_at": p.updated_at.isoformat() if p.updated_at else None,
                }
                for p in rows
            ]

    @router.post("/propose")
    async def propose_dependency(body: ProposeRequestBody) -> dict[str, Any]:
        """Evaluate a candidate dependency proposal and return the decision."""
        valid_id = _validate_optional_project_id(body.project_id)
        decision = flow.propose(
            valid_id,
            name=body.name,
            ecosystem=body.ecosystem,
            purpose=body.purpose,
        )
        d = asdict(decision)
        d["verdict"] = decision.verdict.value if hasattr(decision.verdict, "value") else str(decision.verdict)
        return d

    @router.post("/maint")
    async def create_maint_module_endpoint(body: MaintRequestBody) -> dict[str, Any]:
        """Approve an update proposal and create a corresponding maintenance module."""
        valid_id = validate_project_id(body.project_id)
        actor = UserActor(name="local-user", channel="api")
        mod_id = radar.create_maint_module(valid_id, body.update_proposal_id, actor=actor)
        return {"module_id": mod_id}

    return router
