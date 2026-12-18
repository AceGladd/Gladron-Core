"""FastAPI router and ASGI request middleware for the continuous flight recorder."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeAlias

from fastapi import APIRouter, FastAPI, Query, Request, params
from pydantic import Field, field_validator
from starlette.datastructures import URL
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.auth import TokenAuth
from app.core.errors import ConfigError
from app.core.flight_log import (
    ErrorEventLevel,
    ErrorEventRecord,
    FlightLevel,
    FlightLogEntry,
    FlightRecorder,
    FlightSessionSummary,
)
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel

DependencyCallable: TypeAlias = TokenAuth | Callable[..., object]


class UiLogEventInput(FrozenModel):
    """Single frontend UI telemetry event payload accepted by POST /api/logs/ui."""

    category: str = Field(min_length=1, max_length=120)
    level: FlightLevel = "INFO"
    component: str = Field(min_length=1, max_length=200)
    message: str = Field(default="", max_length=8000)
    detail: dict[str, object] = Field(default_factory=dict)
    duration_ms: float | None = Field(default=None, ge=0.0)

    @field_validator("level", mode="before")
    @classmethod
    def _normalize_level(cls, value: object) -> object:
        if isinstance(value, str):
            upper = value.strip().upper()
            if upper == "WARNING":
                return "WARN"
            return upper
        return value

    @field_validator("message", mode="before")
    @classmethod
    def _default_message(cls, value: object) -> object:
        if value is None:
            return ""
        return value

    @field_validator("detail", mode="before")
    @classmethod
    def _default_detail(cls, value: object) -> object:
        if value is None:
            return {}
        return value


class UiLogBatchInput(FrozenModel):
    """Batch wrapper payload accepted by POST /api/logs/ui."""

    events: list[UiLogEventInput] = Field(max_length=500)


class UiLogIngestResponse(FrozenModel):
    """Response returned by POST /api/logs/ui."""

    recorded: int
    seq: int


class FlightLogListResponse(FrozenModel):
    """Response returned by GET /api/logs/flight."""

    session_id: str
    entries: list[FlightLogEntry]
    counts_by_level: dict[str, int]


class FlightLogClearResponse(FrozenModel):
    """Response returned by DELETE /api/logs/flight."""

    cleared: int


class ErrorEventCreateRequest(FrozenModel):
    """Payload accepted by POST /api/logs/error-event."""

    source: str = Field(default="ui", min_length=1, max_length=64)
    level: ErrorEventLevel = "ERROR"
    category: str = Field(default="ui.error", min_length=1, max_length=120)
    component: str = Field(default="ui", min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=8000)
    error_code: str | None = Field(default=None, max_length=120)
    http_status: int | None = Field(default=None, ge=100, le=599)
    detail: dict[str, object] = Field(default_factory=dict)

    @field_validator("level", mode="before")
    @classmethod
    def _normalize_error_level(cls, value: object) -> object:
        if isinstance(value, str):
            upper = value.strip().upper()
            if upper in ("WARN", "WARNING"):
                return "WARN"
            if upper in ("CRITICAL", "FATAL"):
                return "CRITICAL"
            return "ERROR"
        return value

    @field_validator("detail", mode="before")
    @classmethod
    def _default_error_detail(cls, value: object) -> object:
        if value is None:
            return {}
        return value


class ErrorEventListResponse(FrozenModel):
    """Response returned by GET /api/logs/error-events."""

    events: list[ErrorEventRecord]
    unresolved_count: int
    total_count: int


class ErrorEventClearRequest(FrozenModel):
    """Optional request body for POST /api/logs/error-events/clear."""

    ids: list[str] | None = None


class ErrorEventClearResponse(FrozenModel):
    """Response returned by POST /api/logs/error-events/clear."""

    cleared: int
    unresolved_count: int


def _resolve_recorder(request: Request, explicit: FlightRecorder | None) -> FlightRecorder:
    """Resolve the active FlightRecorder from router closure or FastAPI app state."""
    if explicit is not None:
        return explicit
    state_recorder = getattr(request.app.state, "flight_recorder", None)
    if isinstance(state_recorder, FlightRecorder):
        return state_recorder
    raise ConfigError("flight recorder is not configured on application state")


def _build_auth_dependencies(token_auth: DependencyCallable | None) -> list[params.Depends]:
    """Convert TokenAuth or a custom dependency callable into FastAPI router dependencies."""
    if token_auth is None:
        return []
    if isinstance(token_auth, TokenAuth):
        return [params.Depends(dependency=make_auth_dependency(token_auth))]
    return [params.Depends(dependency=token_auth)]


class FlightLogMiddleware:
    """ASGI middleware recording `/api/*` HTTP traffic (excluding `/api/logs/*`)."""

    def __init__(self, app: ASGIApp, *, recorder: FlightRecorder) -> None:
        self.app = app
        self.recorder = recorder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = URL(scope=scope).path
        if not (path == "/api" or path.startswith("/api/")):
            await self.app(scope, receive, send)
            return
        if path == "/api/logs" or path.startswith("/api/logs/"):
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        started = time.perf_counter()
        status_code = 500
        response_started = False

        async def wrapped_send(message: Message) -> None:
            nonlocal status_code, response_started
            if message.get("type") == "http.response.start":
                response_started = True
                raw_status = message.get("status", 500)
                status_code = int(raw_status) if isinstance(raw_status, int) else 500
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            err_status = status_code if response_started else 500
            err_level: FlightLevel = "ERROR" if err_status >= 500 else "WARN"
            self.recorder.record(
                source="backend",
                category="http.request",
                level=err_level,
                component="http",
                message=f"{method} {path} -> {err_status} ({type(exc).__name__})",
                detail={
                    "method": method,
                    "path": path,
                    "status_code": err_status,
                    "exception": type(exc).__name__,
                    "error": str(exc),
                },
                duration_ms=duration_ms,
            )
            raise

        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        level: FlightLevel
        if status_code >= 500:
            level = "ERROR"
        elif status_code >= 400:
            level = "WARN"
        else:
            level = "INFO"

        self.recorder.record(
            source="backend",
            category="http.request",
            level=level,
            component="http",
            message=f"{method} {path} -> {status_code}",
            detail={
                "method": method,
                "path": path,
                "status_code": status_code,
            },
            duration_ms=duration_ms,
        )


def install_flight_log_middleware(app: FastAPI, recorder: FlightRecorder) -> None:
    """Attach `recorder` to `app.state` and register `FlightLogMiddleware` on `app`."""
    app.state.flight_recorder = recorder
    app.add_middleware(FlightLogMiddleware, recorder=recorder)


def build_flight_log_router(
    *,
    token_auth: DependencyCallable | None = None,
    recorder: FlightRecorder | None = None,
) -> APIRouter:
    """Build the `/api/logs` FastAPI router for UI telemetry and flight diagnostics."""
    router = APIRouter(
        prefix="/api/logs",
        tags=["flight-log"],
        dependencies=_build_auth_dependencies(token_auth),
    )

    @router.post("/ui", response_model=UiLogIngestResponse)
    async def ingest_ui_logs(
        request: Request,
        payload: UiLogEventInput | UiLogBatchInput,
    ) -> UiLogIngestResponse:
        active_recorder = _resolve_recorder(request, recorder)
        events = payload.events if isinstance(payload, UiLogBatchInput) else [payload]
        if not events:
            return UiLogIngestResponse(recorded=0, seq=active_recorder.current_seq)

        last_seq = active_recorder.current_seq
        for item in events:
            entry = active_recorder.record(
                source="frontend",
                category=item.category,
                level=item.level,
                component=item.component,
                message=item.message,
                detail=item.detail,
                duration_ms=item.duration_ms,
            )
            last_seq = entry.seq
        return UiLogIngestResponse(recorded=len(events), seq=last_seq)

    @router.get("/flight", response_model=FlightLogListResponse)
    async def list_flight_logs(
        request: Request,
        limit: int = Query(default=200, ge=0, le=10000),
        level: str | None = Query(default=None),
        source: str | None = Query(default=None),
        category: str | None = Query(default=None),
    ) -> FlightLogListResponse:
        active_recorder = _resolve_recorder(request, recorder)
        entries = active_recorder.list_entries(
            limit=limit,
            level=level,
            source=source,
            category=category,
        )
        return FlightLogListResponse(
            session_id=active_recorder.session_id,
            entries=entries,
            counts_by_level=active_recorder.counts_by_level(),
        )

    @router.post("/flight/report", response_model=FlightSessionSummary)
    async def export_flight_report(request: Request) -> FlightSessionSummary:
        active_recorder = _resolve_recorder(request, recorder)
        return active_recorder.write_shutdown_report(reason="manual_export")

    @router.delete("/flight", response_model=FlightLogClearResponse)
    async def clear_flight_logs(request: Request) -> FlightLogClearResponse:
        active_recorder = _resolve_recorder(request, recorder)
        cleared = active_recorder.clear()
        return FlightLogClearResponse(cleared=cleared)

    @router.post("/error-event", response_model=ErrorEventRecord)
    async def post_error_event(
        request: Request,
        payload: ErrorEventCreateRequest,
    ) -> ErrorEventRecord:
        active_recorder = _resolve_recorder(request, recorder)
        return active_recorder.record_error_event(
            source=payload.source,
            level=payload.level,
            category=payload.category,
            component=payload.component,
            message=payload.message,
            detail=payload.detail,
            error_code=payload.error_code,
            http_status=payload.http_status,
        )

    @router.get("/error-events", response_model=ErrorEventListResponse)
    async def list_error_events(
        request: Request,
        limit: int = Query(default=200, ge=0, le=2000),
        include_resolved: bool = Query(default=False),
    ) -> ErrorEventListResponse:
        active_recorder = _resolve_recorder(request, recorder)
        events, unresolved_count, total_count = active_recorder.list_error_events(
            limit=limit,
            include_resolved=include_resolved,
        )
        return ErrorEventListResponse(
            events=events,
            unresolved_count=unresolved_count,
            total_count=total_count,
        )

    @router.post("/error-events/clear", response_model=ErrorEventClearResponse)
    async def clear_error_events(
        request: Request,
        body: ErrorEventClearRequest | None = None,
    ) -> ErrorEventClearResponse:
        active_recorder = _resolve_recorder(request, recorder)
        cleared, unresolved_count = active_recorder.clear_error_events(
            ids=body.ids if body is not None else None
        )
        return ErrorEventClearResponse(
            cleared=cleared,
            unresolved_count=unresolved_count,
        )

    return router
