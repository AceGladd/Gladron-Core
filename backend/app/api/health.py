"""Health check and ticket issuance routes (master spec section 3 and 6.3)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.core.auth import TicketStore, TokenAuth
from app.core.middleware import make_auth_dependency


def build_health_router(token_auth: TokenAuth, ticket_store: TicketStore) -> APIRouter:
    """Build router for health check and WebSocket ticket issuance."""
    router = APIRouter(tags=["system"])

    @router.get("/api/health")
    async def health_check() -> dict[str, str]:
        return {"status": "ok"}

    @router.post("/api/ws-ticket", dependencies=[Depends(make_auth_dependency(token_auth))])
    async def issue_ws_ticket() -> dict[str, Any]:
        ticket = ticket_store.issue()
        return {"ticket": ticket, "expires_in_s": int(ticket_store._ttl_s)}

    return router
