"""FastAPI router for verification attempts, gate results, and finding reports."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.errors import NotFoundError
from app.core.ids import to_iso_z
from app.core.middleware import make_auth_dependency
from app.core.types import Finding
from app.db import models_core
from app.pipeline.report import render_findings_markdown

logger = logging.getLogger("gladron.api.verification")

__all__ = [
    "AttemptView",
    "GateResultView",
    "build_verification_router",
]


class AttemptView(BaseModel):
    """View model representing a verification attempt."""

    model_config = ConfigDict(frozen=True)

    id: str
    module_id: str
    number: int
    ladder_level: int
    passed: bool | None
    failure_fingerprint: str | None
    failure_class: str | None
    created_at: str
    finished_at: str | None


class GateResultView(BaseModel):
    """View model representing an evaluated gate result."""

    model_config = ConfigDict(frozen=True)

    id: str
    attempt_id: str
    gate: str
    status: str
    findings_json: list[dict[str, object]]
    output_excerpt: str
    duration_ms: int


def build_verification_router(
    *,
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
) -> APIRouter:
    """Build authenticated FastAPI router for verification attempts and gate outcomes."""
    router = APIRouter(
        tags=["verification"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.get("/api/projects/{pid}/modules/{mid}/attempts", response_model=list[AttemptView])
    async def list_attempts(pid: str, mid: str) -> list[AttemptView]:
        with session_factory() as session:
            project = session.get(models_core.Project, pid)
            if project is None:
                raise NotFoundError(f"Project '{pid}' not found")

            module = session.get(models_core.Module, mid)
            if module is None or module.project_id != pid:
                raise NotFoundError(f"Module '{mid}' not found in project '{pid}'")

            attempts = session.scalars(
                select(models_core.Attempt)
                .where(models_core.Attempt.module_id == mid)
                .order_by(models_core.Attempt.number.asc())
            ).all()

            return [
                AttemptView(
                    id=a.id,
                    module_id=a.module_id,
                    number=a.number,
                    ladder_level=a.ladder_level,
                    passed=a.passed,
                    failure_fingerprint=a.failure_fingerprint,
                    failure_class=a.failure_class.value if a.failure_class is not None else None,
                    created_at=to_iso_z(a.created_at),
                    finished_at=to_iso_z(a.finished_at) if a.finished_at is not None else None,
                )
                for a in attempts
            ]

    @router.get("/api/attempts/{attempt_id}/gates", response_model=list[GateResultView])
    async def list_gate_results(attempt_id: str) -> list[GateResultView]:
        with session_factory() as session:
            attempt = session.get(models_core.Attempt, attempt_id)
            if attempt is None:
                raise NotFoundError(f"Attempt '{attempt_id}' not found")

            gates = session.scalars(
                select(models_core.GateResult)
                .where(models_core.GateResult.attempt_id == attempt_id)
                .order_by(models_core.GateResult.created_at.asc())
            ).all()

            return [
                GateResultView(
                    id=g.id,
                    attempt_id=g.attempt_id,
                    gate=g.gate.value,
                    status=g.status.value,
                    findings_json=[f for f in g.findings_json if isinstance(f, dict)],
                    output_excerpt=g.output_excerpt,
                    duration_ms=g.duration_ms,
                )
                for g in gates
            ]

    @router.get("/api/attempts/{attempt_id}/report")
    async def get_attempt_report(attempt_id: str) -> Response:
        with session_factory() as session:
            attempt = session.get(models_core.Attempt, attempt_id)
            if attempt is None:
                raise NotFoundError(f"Attempt '{attempt_id}' not found")

            gates = session.scalars(
                select(models_core.GateResult)
                .where(models_core.GateResult.attempt_id == attempt_id)
                .order_by(models_core.GateResult.created_at.asc())
            ).all()

            findings: list[Finding] = []
            for g in gates:
                for item in g.findings_json:
                    if isinstance(item, dict):
                        try:
                            findings.append(Finding.model_validate(item))
                        except Exception as exc:
                            logger.debug("Skipping invalid finding json: %s", exc)
                            continue

            report_md = render_findings_markdown(findings)
            return Response(content=report_md, media_type="text/markdown")

    return router
