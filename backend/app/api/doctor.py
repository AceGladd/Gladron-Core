"""API router for diagnostic health inspection and safe reversible remediation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import anyio
from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import ConfigDict, Field

from app.core.auth import TokenAuth
from app.core.middleware import error_body, make_auth_dependency
from app.core.types import FrozenModel
from app.doctor.deep_scan import DeepScanManager, DeepScanRunView
from app.doctor.engine import (
    CheckResult,
    CheckStatus,
    DoctorReport,
    FixOutcome,
)
from app.doctor.engine import (
    apply_fixes as engine_apply_fixes,
)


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


class DoctorFixOutcomeView(FrozenModel):
    """Sanitized outcome of attempting a single reversible remediation action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check_id: str
    applied: bool
    message: str


class DoctorFixResponseView(FrozenModel):
    """Updated diagnostic report plus reversible fix execution outcomes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    overall: CheckStatus
    counts: dict[str, int]
    results: list[DoctorCheckResultView]
    outcomes: list[DoctorFixOutcomeView]


class DeepScanStartRequest(FrozenModel):
    """Request payload for starting an unlimited-time 5-Tier Deep Scan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str | None = None
    include_live_models: bool = False
    tiers: list[str] | None = None


class DeepScanStartResponse(FrozenModel):
    """HTTP 202 acknowledgement returned immediately on Deep Scan start."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_id: str
    status: str = "running"
    total_planned: int = Field(default=0, ge=0)


class DeepScanFixSafeResponse(FrozenModel):
    """Result of applying zero-token safe reversible fixes from a Deep Scan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_id: str
    applied: list[str]
    rerun_scan_id: str | None = None


def _to_results_view(report: DoctorReport) -> list[DoctorCheckResultView]:
    return [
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


def _is_safe_reversible_fix(result: CheckResult) -> bool:
    return bool(result.fix is not None and result.fix.reversible)


def build_doctor_router(
    *,
    token_auth: TokenAuth,
    run_doctor: Callable[[bool, Sequence[str] | None], DoctorReport],
    apply_safe_fixes: Callable[[DoctorReport], Sequence[FixOutcome]] | None = None,
    timeout_s: float = 120.0,
    deep_scan_manager: DeepScanManager | None = None,
) -> APIRouter:
    """Build and configure the authenticated diagnostic doctor API router."""
    router = APIRouter(
        prefix="/api/doctor",
        tags=["doctor"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )
    _manager_holder: list[DeepScanManager | None] = [deep_scan_manager]

    def _get_manager() -> DeepScanManager:
        mgr = _manager_holder[0]
        if mgr is None:
            repo_root = Path(__file__).resolve().parents[3]
            mgr = DeepScanManager(
                repo_root=repo_root,
                data_dir=repo_root / ".gladron_brain" / "telemetry",
            )
            _manager_holder[0] = mgr
        return mgr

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

        return DoctorReportView(
            overall=report.overall,
            counts=dict(report.counts),
            results=_to_results_view(report),
        )

    @router.post("/fix", status_code=200, response_model=DoctorFixResponseView)
    async def post_doctor_fix() -> Response | DoctorFixResponseView:
        """Apply ONLY safe reversible fixes and return the refreshed diagnostic report."""

        def _execute() -> tuple[DoctorReport, list[DoctorFixOutcomeView]]:
            initial = run_doctor(False, None)
            if apply_safe_fixes is not None:
                raw_outcomes = list(apply_safe_fixes(initial))
            else:
                raw_outcomes = engine_apply_fixes(initial, confirm=_is_safe_reversible_fix)
            outcomes = [
                DoctorFixOutcomeView(
                    check_id=item.check_id,
                    applied=item.applied,
                    message=item.message,
                )
                for item in raw_outcomes
            ]
            refreshed = run_doctor(False, None)
            return refreshed, outcomes

        try:
            with anyio.fail_after(timeout_s):
                refreshed, outcomes = await anyio.to_thread.run_sync(
                    _execute, abandon_on_cancel=True
                )
        except TimeoutError:
            return Response(
                content=error_body("DOCTOR_TIMEOUT", "Doctor fix run timed out"),
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                media_type="application/json",
            )

        return DoctorFixResponseView(
            overall=refreshed.overall,
            counts=dict(refreshed.counts),
            results=_to_results_view(refreshed),
            outcomes=outcomes,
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

    @router.post(
        "/deep-scan/start",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=DeepScanStartResponse,
    )
    async def post_deep_scan_start(
        body: DeepScanStartRequest | None = None,
    ) -> DeepScanStartResponse:
        """Start an unlimited-time asynchronous 5-Tier Deep Scan (HTTP 202, no timeout)."""
        req = body if body is not None else DeepScanStartRequest()
        mgr = _get_manager()
        started = mgr.start_scan(
            include_live_models=req.include_live_models,
            tiers=req.tiers,
        )
        return DeepScanStartResponse(
            scan_id=started.scan_id,
            status=started.status,
            total_planned=started.total_count,
        )

    @router.get(
        "/deep-scan/latest",
        status_code=200,
        response_model=DeepScanRunView | None,
    )
    async def get_deep_scan_latest() -> DeepScanRunView | None:
        """Return the most recent persisted 5-Tier Deep Scan report (or null)."""
        mgr = _get_manager()
        return await anyio.to_thread.run_sync(mgr.get_latest)

    @router.get(
        "/deep-scan/{scan_id}",
        status_code=200,
        response_model=DeepScanRunView,
    )
    async def get_deep_scan_status(scan_id: str) -> Response | DeepScanRunView:
        """Return live or completed status of a specific 5-Tier Deep Scan."""
        mgr = _get_manager()
        view = mgr.get_scan(scan_id)
        if view is None:
            latest = await anyio.to_thread.run_sync(mgr.get_latest)
            if latest is not None and latest.scan_id == scan_id:
                return latest
            return Response(
                content=error_body("DEEP_SCAN_NOT_FOUND", f"Deep scan '{scan_id}' not found"),
                status_code=status.HTTP_404_NOT_FOUND,
                media_type="application/json",
            )
        return view

    @router.post(
        "/deep-scan/{scan_id}/cancel",
        status_code=200,
        response_model=DeepScanRunView,
    )
    async def post_deep_scan_cancel(scan_id: str) -> Response | DeepScanRunView:
        """Cancel an in-flight 5-Tier Deep Scan cleanly between probes."""
        mgr = _get_manager()
        view = mgr.get_scan(scan_id)
        if view is None:
            latest = await anyio.to_thread.run_sync(mgr.get_latest)
            if latest is not None and latest.scan_id == scan_id:
                return latest
            return Response(
                content=error_body("DEEP_SCAN_NOT_FOUND", f"Deep scan '{scan_id}' not found"),
                status_code=status.HTTP_404_NOT_FOUND,
                media_type="application/json",
            )
        mgr.cancel_scan(scan_id)
        refreshed = mgr.get_scan(scan_id)
        return refreshed if refreshed is not None else view

    @router.post(
        "/deep-scan/{scan_id}/fix-safe",
        status_code=200,
        response_model=DeepScanFixSafeResponse,
    )
    async def post_deep_scan_fix_safe(scan_id: str) -> DeepScanFixSafeResponse:
        """Apply ONLY zero-token safe reversible fixes and trigger a fresh verification scan."""
        mgr = _get_manager()
        applied = await anyio.to_thread.run_sync(mgr.apply_safe_fixes, scan_id)
        rerun = mgr.start_scan(include_live_models=False)
        return DeepScanFixSafeResponse(
            scan_id=scan_id,
            applied=applied,
            rerun_scan_id=rerun.scan_id,
        )

    return router
