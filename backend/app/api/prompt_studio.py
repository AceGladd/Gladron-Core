"""Authenticated FastAPI router for Prompt Studio compilation, synthesis, and optional verify."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.prompt_studio import (
    CompiledStudioPrompt,
    PromptCompileOptions,
    StudioVerifyResult,
    SynthesizePromptResult,
    compile_studio_prompt,
    synthesize_master_prompt,
    verify_studio_workspace,
)
from app.codemap.provider import CodeGraph
from app.core.auth import TokenAuth
from app.core.config import DataDirs
from app.core.errors import NotFoundError
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.db import models_core
from app.llm.router import LLMRouter
from app.llm.types import ProviderClient
from app.memory.brain_store import validate_project_id

__all__ = [
    "PromptSynthesizeRequest",
    "PromptVerifyRequest",
    "build_prompt_studio_router",
]


class PromptSynthesizeRequest(PromptCompileOptions):
    """Request payload for 1-call Master Prompt synthesis via the selected strongest model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str | None = Field(default=None, max_length=120)
    model: str | None = Field(default=None, max_length=200)


class PromptVerifyRequest(FrozenModel):
    """Request payload for optional 0-token security, anti-stub, and lint verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    files: list[str] = Field(default_factory=list)
    run_autofix: bool = False
    include_security_scan: bool = True


def build_prompt_studio_router(
    *,
    token_auth: TokenAuth,
    session_factory: sessionmaker[Session],
    dirs: DataDirs,
    llm_router: LLMRouter,
    llm_providers: Mapping[str, ProviderClient] | None = None,
    graph_for: Callable[[str], CodeGraph | None] | None = None,
    global_rules_path: Path | None = None,
) -> APIRouter:
    """Build authenticated `/api/projects/{project_id}/prompt-studio` router."""
    router = APIRouter(
        prefix="/api/projects/{project_id}/prompt-studio",
        dependencies=[Depends(make_auth_dependency(token_auth))],
        tags=["prompt-studio"],
    )

    def _resolve_project_repo(project_id: str) -> tuple[str, Path]:
        valid_id = validate_project_id(project_id)
        with session_factory() as session:
            proj = session.get(models_core.Project, valid_id)
            if proj is None:
                raise NotFoundError(f"project {valid_id} not found")
            repo_str = getattr(proj, "repo_path", getattr(proj, "target_repo_path", ""))
            return valid_id, Path(repo_str)

    @router.post("/compile", response_model=CompiledStudioPrompt)
    async def post_compile(
        project_id: str,
        body: PromptCompileOptions,
    ) -> CompiledStudioPrompt:
        """Compile a 0-token, 3-zone cache-stable prompt using all local optimization engines."""
        valid_id, repo_root = _resolve_project_repo(project_id)
        graph = graph_for(valid_id) if graph_for is not None else None
        cache_dir = dirs.cache / "prompt_studio" / valid_id
        return await asyncio.to_thread(
            compile_studio_prompt,
            repo_root,
            body,
            cache_dir=cache_dir,
            graph=graph,
            global_rules_path=global_rules_path,
        )

    @router.post("/synthesize", response_model=SynthesizePromptResult)
    async def post_synthesize(
        project_id: str,
        body: PromptSynthesizeRequest,
    ) -> SynthesizePromptResult:
        """Compile 0-token context and make 1 single call to synthesize a Master Prompt."""
        valid_id, repo_root = _resolve_project_repo(project_id)
        graph = graph_for(valid_id) if graph_for is not None else None
        cache_dir = dirs.cache / "prompt_studio" / valid_id
        compile_opts = PromptCompileOptions(
            goal=body.goal,
            mode=body.mode,
            token_budget=body.token_budget,
            include_dirty_git=body.include_dirty_git,
            include_rules=body.include_rules,
            include_anti_stub=body.include_anti_stub,
            include_security_checklist=body.include_security_checklist,
            file_overrides=body.file_overrides,
            max_files=body.max_files,
        )
        return await synthesize_master_prompt(
            project_id=valid_id,
            repo_root=repo_root,
            options=compile_opts,
            cache_dir=cache_dir,
            llm_router=llm_router,
            llm_providers=llm_providers,
            graph=graph,
            global_rules_path=global_rules_path,
            provider=body.provider,
            model=body.model,
        )

    @router.post("/verify", response_model=StudioVerifyResult)
    async def post_verify(
        project_id: str,
        body: PromptVerifyRequest,
    ) -> StudioVerifyResult:
        """Run optional 0-token anti-stub, secret scan, and lint verification with Fix Prompt."""
        _valid_id, repo_root = _resolve_project_repo(project_id)
        return await verify_studio_workspace(
            repo_root,
            files=body.files,
            run_autofix=body.run_autofix,
            include_security_scan=body.include_security_scan,
        )

    return router
