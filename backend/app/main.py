"""FastAPI application factory (master spec section 3 and 6.3)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Lifespan

from app.api.health import build_health_router
from app.api.ws import WsShutdownController, build_ws_router
from app.core.auth import RateLimiter, TicketStore, TokenAuth
from app.core.config import Settings
from app.core.errors import GladronError
from app.core.event_log import EventBus
from app.core.middleware import (
    BodySizeLimitMiddleware,
    HostGuardMiddleware,
    OriginGuardMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    default_allowed_hosts,
    default_allowed_origins,
    error_body,
    make_auth_dependency,
    status_for,
)

logger = logging.getLogger("gladron.main")


@asynccontextmanager
async def _default_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Default lifespan context manager when none is provided."""
    try:
        yield
    finally:
        ws_shutdown = getattr(app.state, "ws_shutdown", None)
        if isinstance(ws_shutdown, WsShutdownController):
            ws_shutdown.trigger()
        pending = getattr(app.state, "active_tasks", None)
        if isinstance(pending, set) and pending:
            snapshot = list(pending)
            for task in snapshot:
                task.cancel()
            with suppress(Exception):
                await asyncio.gather(*snapshot, return_exceptions=True)


def create_app(
    *,
    settings: Settings,
    token_auth: TokenAuth | None = None,
    event_bus: EventBus | None = None,
    routers: Sequence[APIRouter] = (),
    lifespan: Lifespan[FastAPI] | None = None,
    ws_heartbeat_interval_s: float = 20.0,
) -> FastAPI:
    """Create and configure the gladron_core FastAPI application."""
    auth = token_auth if token_auth is not None else TokenAuth()
    bus = event_bus if event_bus is not None else EventBus()
    ticket_store = TicketStore()
    rate_limiter = RateLimiter(rate_per_s=50.0, burst=100)

    app = FastAPI(
        title="gladron_core",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan or _default_lifespan,
    )

    # State
    ws_shutdown = WsShutdownController()
    app.state.settings = settings
    app.state.token_auth = auth
    app.state.ticket_store = ticket_store
    app.state.event_bus = bus
    app.state.rate_limiter = rate_limiter
    app.state.active_tasks = set()
    app.state.ws_shutdown = ws_shutdown

    # OpenAPI route guarded by auth
    @app.get(
        "/api/openapi.json",
        dependencies=[Depends(make_auth_dependency(auth))],
        tags=["system"],
    )
    async def get_openapi() -> dict[str, Any]:
        return app.openapi()

    # Exception Handlers
    @app.exception_handler(GladronError)
    async def gladron_error_handler(request: Request, exc: GladronError) -> Response:
        return Response(
            content=error_body(exc.code, exc.message),
            status_code=status_for(exc),
            media_type="application/json",
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        code = "NOT_FOUND" if exc.status_code == 404 else f"HTTP_{exc.status_code}"
        return Response(
            content=error_body(code, str(exc.detail)),
            status_code=exc.status_code,
            media_type="application/json",
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> Response:
        return Response(
            content=error_body("VALIDATION_FAILURE", "invalid request"),
            status_code=422,
            media_type="application/json",
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> Response:
        logger.exception("Unhandled server exception: %s", type(exc).__name__)
        return Response(
            content=error_body("INTERNAL_ERROR", "internal error"),
            status_code=500,
            media_type="application/json",
        )

    # Include routers
    app.include_router(build_health_router(auth, ticket_store))
    app.include_router(
        build_ws_router(
            ticket_store,
            bus,
            heartbeat_interval_s=ws_heartbeat_interval_s,
            shutdown_controller=ws_shutdown,
        )
    )
    for router in routers:
        app.include_router(router)

    # Middleware: LIFO order so SecurityHeadersMiddleware is outermost
    app.add_middleware(
        RateLimitMiddleware,
        limiter=rate_limiter,
        exempt_paths=frozenset({"/api/health"}),
    )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=1_048_576)
    app.add_middleware(
        OriginGuardMiddleware,
        allowed_origins=default_allowed_origins(settings.api_port),
    )
    app.add_middleware(
        HostGuardMiddleware,
        allowed_hosts=default_allowed_hosts(settings.api_port),
    )
    app.add_middleware(SecurityHeadersMiddleware)

    return app
