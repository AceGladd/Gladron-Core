"""Health check and ticket issuance routes (master spec section 3 and 6.3)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query

from app.core.auth import TicketStore, TokenAuth
from app.core.middleware import make_auth_dependency

logger = logging.getLogger(__name__)

_COUNTERS_LOCK: threading.Lock = threading.Lock()
_ACTIVE_COUNTERS: dict[str, Callable[[], int]] = {}


def register_active_task_counter(name: str, counter: Callable[[], int]) -> None:
    """Register or update a named callback returning the active background task count."""
    with _COUNTERS_LOCK:
        _ACTIVE_COUNTERS[name] = counter


def get_active_tasks_count() -> int:
    """Return total active background automation/CLI tasks across registered providers."""
    with _COUNTERS_LOCK:
        providers = list(_ACTIVE_COUNTERS.values())
    total = 0
    for fn in providers:
        try:
            count = int(fn())
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.debug("Active task counter callback failed: %s", exc)
            count = 0
        if count > 0:
            total += count
    return total


def build_health_router(token_auth: TokenAuth, ticket_store: TicketStore) -> APIRouter:
    """Build router for health check and WebSocket ticket issuance."""
    router = APIRouter(tags=["system"])

    @router.get("/api/health")
    async def health_check(details: bool = Query(default=False)) -> dict[str, Any]:
        if details:
            return {"status": "ok", "active_tasks": get_active_tasks_count()}
        return {"status": "ok"}

    @router.post("/api/ws-ticket", dependencies=[Depends(make_auth_dependency(token_auth))])
    async def issue_ws_ticket() -> dict[str, Any]:
        ticket = ticket_store.issue()
        return {"ticket": ticket, "expires_in_s": int(ticket_store._ttl_s)}

    return router
