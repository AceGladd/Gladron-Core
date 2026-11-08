"""API router for diagnostic health inspection.

No endpoint applies fixes: remediation actions are strictly CLI-only via `gladron doctor --fix`.
The API exposes read-only status reports and aligned ASCII tables.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import anyio
from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import ConfigDict

from app.core.auth import TokenAuth
from app.core.middleware import error_body, make_auth_dependency
from app.core.types import FrozenModel
from app.doctor.engine import CheckStatus, DoctorReport


class DoctorCheckResultView(FrozenModel):
    """Sanitized view of a single diagnostic check result for the REST API."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    title: str
    group: str
    status: CheckStatus
    cause: str
    fix_command: str | None = None


class DoctorReportView(FrozenModel):
    """Sanitized view of a diagnostic report for the REST API."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    overall: CheckStatus
    counts: dict[str, int]
    results: list[DoctorCheckResultView]


def build_doctor_router(
    *,
    token_auth: TokenAuth,
    run_doctor: Callable[[bool, Sequence[str] | None], DoctorReport],
    timeout_s: float = 30.0,
) -> APIRouter:
    """Build and configure the authenticated diagnostic doctor API router."""
    router = APIRouter(
        prefix="/api/doctor",
        tags=["doctor"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.get("", status_code=200, response_model=DoctorReportView)
    @router.get("/", status_code=200, response_model=DoctorReportView, include_in_schema=False)
    async def get_doctor_report(
        quick: bool = Query(default=False, description="Run only fast diagnostic checks"),
    ) -> Response | DoctorReportView:
        """Run diagnostics and return JSON summary with status and fix commands."""
        try:
            with anyio.fail_after(timeout_s):
                report = await anyio.to_thread.run_sync(
                    run_doctor, quick, None, abandon_on_cancel=True
                )
        except TimeoutError:
            return Response(
                content=error_body("DOCTOR_TIMEOUT", "Doctor check run timed out"),
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                media_type="application/json",
            )

        results_view = [
            DoctorCheckResultView(
                id=r.id,
                title=r.title,
                group=r.group,
                status=r.status,
                cause=r.cause,
                fix_command=r.fix.command if r.fix is not None else None,
            )
            for r in report.results
        ]
        return DoctorReportView(
            overall=report.overall,
            counts=dict(report.counts),
            results=results_view,
        )

    @router.get("/table", status_code=200)
    async def get_doctor_table(
        quick: bool = Query(default=False, description="Run only fast diagnostic checks"),
    ) -> Response:
        """Run diagnostics and return aligned text/plain ASCII table."""
        try:
            with anyio.fail_after(timeout_s):
                report = await anyio.to_thread.run_sync(
                    run_doctor, quick, None, abandon_on_cancel=True
                )
        except TimeoutError:
            return Response(
                content=error_body("DOCTOR_TIMEOUT", "Doctor check run timed out"),
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                media_type="application/json",
            )

        return Response(content=report.to_table(), media_type="text/plain; charset=utf-8")

    return router
