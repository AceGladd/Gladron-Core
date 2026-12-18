"""Google API Free-Tier integration endpoints (status and Gemini Embedding semantic search)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.errors import ConfigError, NotFoundError, SecretNotFoundError
from app.core.middleware import make_auth_dependency
from app.core.security import SecretVault
from app.core.types import FrozenModel
from app.db.models_core import Project
from app.llm.google_pro import (
    QUOTA_BACKED_GEMINI_CATALOG,
    QuotaGeminiModelInfo,
    SemanticEmbeddingIndex,
    SemanticSearchResult,
)
from app.memory.brain_store import BrainStore

__all__ = [
    "GoogleProStatusResponse",
    "SemanticSearchRequest",
    "build_google_pro_router",
]


class GoogleProStatusResponse(FrozenModel):
    """Live status of Google API Free-Tier integrations and active quota-backed Gemini models."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gemini_key_set: bool
    gemini_quota_only_models: bool = True
    gemini_auto_rotate_quota: bool = True
    gemini_embeddings_enabled: bool = False
    quota_models: list[QuotaGeminiModelInfo] = Field(default_factory=list)


class SemanticSearchRequest(FrozenModel):
    """Input payload for POST /api/projects/{project_id}/google-pro/semantic-search."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str = Field(min_length=2, max_length=2_000)
    top_k: int = Field(default=6, ge=1, le=20)
    model: str = Field(default="gemini-embedding-001", min_length=1, max_length=100)


def build_google_pro_router(
    *,
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    vault: SecretVault,
    settings_store: Callable[[], Settings],
    brain_for: Callable[[str], BrainStore],
) -> APIRouter:
    """Build authenticated `/api/google-pro` router for Google API Free-Tier integrations."""
    router = APIRouter(
        prefix="/api",
        tags=["google-pro"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    def _get_gemini_key() -> str | None:
        for key_name in ("llm.gemini", "gemini"):
            try:
                val = vault.get(key_name)
                if val and val.strip():
                    return val.strip()
            except SecretNotFoundError:
                continue
        return None

    def _require_gemini_key() -> str:
        key = _get_gemini_key()
        if not key:
            raise ConfigError(
                "Google Gemini API key is not configured. Add it in Settings -> API Keys."
            )
        return key

    def _resolve_repo_root(project_id: str) -> tuple[str, Path]:
        valid_id = project_id.strip()
        with session_factory() as session:
            proj = session.get(Project, valid_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {valid_id!r} not found",
                    details={"project_id": valid_id},
                )
            repo_root = Path(proj.target_repo_path)
        return valid_id, repo_root

    @router.get("/google-pro/status", response_model=GoogleProStatusResponse)
    async def get_google_pro_status() -> GoogleProStatusResponse:
        current = settings_store()
        key = _get_gemini_key()
        return GoogleProStatusResponse(
            gemini_key_set=bool(key and key.strip()),
            gemini_quota_only_models=bool(getattr(current, "gemini_quota_only_models", True)),
            gemini_auto_rotate_quota=bool(getattr(current, "gemini_auto_rotate_quota", True)),
            gemini_embeddings_enabled=bool(getattr(current, "gemini_embeddings_enabled", False)),
            quota_models=list(QUOTA_BACKED_GEMINI_CATALOG),
        )

    @router.post(
        "/projects/{project_id}/google-pro/semantic-search",
        response_model=SemanticSearchResult,
    )
    async def post_semantic_search(
        project_id: str,
        body: SemanticSearchRequest,
    ) -> SemanticSearchResult:
        api_key = _require_gemini_key()
        pid, repo_root = _resolve_repo_root(project_id)
        brain = brain_for(pid)
        idx = SemanticEmbeddingIndex(brain.root / "semantic_embeddings.db", model=body.model)
        return await idx.sync_and_search(
            repo_root=repo_root,
            query=body.query,
            api_key=api_key,
            top_k=body.top_k,
        )

    return router
