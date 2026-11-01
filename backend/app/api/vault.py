"""API router for secret vault management (keyring-backed encrypted credential store)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import ConfigDict, Field

from app.core.auth import TokenAuth
from app.core.errors import SecretNotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.security import MAX_SECRET_LENGTH, NAME_RE, SecretVault
from app.core.types import FrozenModel


class PutSecretRequest(FrozenModel):
    """Payload to store or update a secret credential."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    value: str = Field(min_length=1, max_length=MAX_SECRET_LENGTH)


def build_vault_router(*, token_auth: TokenAuth, vault: SecretVault) -> APIRouter:
    """Build and configure the FastAPI router for vault credential endpoints."""
    router = APIRouter(
        prefix="/api/vault",
        tags=["vault"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.get("", status_code=200)
    @router.get("/", status_code=200, include_in_schema=False)
    async def list_secrets() -> dict[str, Any]:
        """List registered secret names and their masked values."""
        names = vault.list_names()
        masked = {name: vault.masked(name) for name in names}
        return {"names": names, "masked": masked}

    @router.put("/{name}", status_code=204)
    async def put_secret(name: str, body: PutSecretRequest) -> Response:
        """Store or update a secret credential in the OS vault."""
        if not NAME_RE.match(name):
            raise ValidationFailure(
                f"Invalid secret name {name!r}",
                details={"name": name},
            )
        vault.set(name, body.value)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete("/{name}", status_code=204)
    async def delete_secret(name: str) -> Response:
        """Remove a secret credential from the OS vault."""
        if not NAME_RE.match(name):
            raise ValidationFailure(
                f"Invalid secret name {name!r}",
                details={"name": name},
            )
        if not vault.has(name):
            raise SecretNotFoundError(
                f"Secret {name!r} not found",
                details={"name": name},
            )
        vault.delete(name)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
