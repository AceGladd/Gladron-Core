"""API router for Global + Project Rules Hub and Zero-to-Done Autonomous Project Builder."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.config import DataDirs
from app.core.errors import NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.project_builder import (
    BuilderSessionState,
    PacingMode,
    ProjectBuilderService,
)
from app.core.types import FrozenModel
from app.db import models_core
from app.db.session import session_scope
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage
from app.memory.brain_store import BrainStore, validate_project_id
from app.memory.global_rules import (
    append_rule_deduplicated,
    format_rule_text_deterministic,
    global_rules_path,
    merge_global_and_project_rules,
    read_rules_file,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BuilderInitRequest",
    "BuilderPacingRequest",
    "BuilderQueuePathRequest",
    "BuilderQueueTextRequest",
    "BuilderRunRequest",
    "FormatAndSaveRuleRequest",
    "FormatAndSaveRuleResponse",
    "RulesOverviewResponse",
    "build_builder_router",
]


class RulesOverviewResponse(FrozenModel):
    """Live Global, Project, and Merged Rules.md previews."""

    global_path: str
    project_id: str | None = None
    global_markdown: str
    project_markdown: str
    merged_markdown: str


class FormatAndSaveRuleRequest(FrozenModel):
    """Payload to normalize, format, deduplicate, and save a rule to Global or Project scope."""

    target: str = Field(default="global", min_length=1)
    raw_text: str = Field(min_length=1, max_length=2_000)
    category: str | None = Field(default=None, max_length=48)


class FormatAndSaveRuleResponse(FrozenModel):
    """Result of formatting and persisting a new rule bullet."""

    target: str
    formatted_rule: str
    added: bool
    used_llm: bool
    global_markdown: str
    project_markdown: str
    merged_markdown: str


class BuilderInitRequest(FrozenModel):
    """Step 1 request: project name, description, and target folder."""

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4_000)
    folder_path: str = Field(min_length=1)


class BuilderQueueTextRequest(FrozenModel):
    """Step 3a request: direct text or markdown containing 1..N prompts."""

    text: str = Field(min_length=1, max_length=500_000)


class BuilderQueuePathRequest(FrozenModel):
    """Step 3b request: local file (.md/.txt) or folder of ordered prompt files."""

    path: str = Field(min_length=1)


class BuilderPacingRequest(FrozenModel):
    """Switch builder pacing mode."""

    pacing_mode: PacingMode


class BuilderRunRequest(FrozenModel):
    """Step 4 execution trigger."""

    action: Literal["next", "next_5", "all_until_quota", "retry_current"] = "next"
    pacing_mode: PacingMode | None = None


async def _format_rule_with_llm_fallback(
    *,
    llm_router: LLMRouter | None,
    project_id: str | None,
    raw_text: str,
    category: str | None,
) -> tuple[str, bool]:
    """Format raw text into a single concise non-conflicting rule bullet via LLM or fallback."""
    fallback = format_rule_text_deterministic(raw_text, category=category)
    if llm_router is None or not fallback:
        return fallback, False

    pid = project_id or "default"
    prompt_msgs = [
        LLMMessage(
            role="system",
            content=(
                "Convert the user's raw instruction into ONE concise, unambiguous markdown "
                "rule bullet starting with '- '. Keep it under 180 characters, preserve any "
                "[tag] prefix, and do not contradict mandatory output length limits. "
                "Output ONLY the single bullet line."
            ),
        ),
        LLMMessage(
            role="user",
            content=f"Category: {category or 'general'}\nRaw rule: {raw_text.strip()}",
        ),
    ]
    try:
        resp = await llm_router.complete(
            pid,
            "summarize",
            prompt_msgs,
            max_tokens=120,
            timeout_s=12.0,
        )
        candidate_lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
        if candidate_lines:
            first = candidate_lines[0]
            formatted = format_rule_text_deterministic(first, category=category)
            if formatted:
                return formatted, True
    except Exception as exc:
        logger.debug("Falling back to deterministic rule formatter: %s", exc)
    return fallback, False


def build_builder_router(
    *,
    token_auth: TokenAuth,
    dirs: DataDirs,
    session_factory: sessionmaker[Session],
    brain_for: Callable[[str], BrainStore],
    builder_service: ProjectBuilderService,
    llm_router: LLMRouter | None = None,
) -> APIRouter:
    """Build authenticated router for Global/Project Rules Hub and Zero-to-Done Project Builder."""
    router = APIRouter(
        dependencies=[Depends(make_auth_dependency(token_auth))],
        tags=["builder", "rules"],
    )

    @router.get("/api/rules/overview", response_model=RulesOverviewResponse)
    async def get_rules_overview(
        project_id: str | None = Query(default=None),
    ) -> RulesOverviewResponse:
        valid_pid = validate_project_id(project_id) if project_id else None
        preview = await asyncio.to_thread(builder_service.get_rules_preview, valid_pid)
        return RulesOverviewResponse(
            global_path=str(preview["global_path"] or ""),
            project_id=valid_pid,
            global_markdown=str(preview["global_markdown"] or ""),
            project_markdown=str(preview["project_markdown"] or ""),
            merged_markdown=str(preview["merged_markdown"] or ""),
        )

    @router.post("/api/rules/format-and-save", response_model=FormatAndSaveRuleResponse)
    async def format_and_save_rule(
        body: FormatAndSaveRuleRequest,
    ) -> FormatAndSaveRuleResponse:
        target = body.target.strip()
        is_global = target.lower() == "global"
        valid_pid: str | None = None
        repo_path: Path | None = None

        if not is_global:
            valid_pid = validate_project_id(target)
            with session_scope(session_factory) as session:
                proj = session.get(models_core.Project, valid_pid)
                if proj is None:
                    raise NotFoundError(f"project '{valid_pid}' not found")
                repo_path = Path(proj.target_repo_path) if proj.target_repo_path else None

        formatted_rule, used_llm = await _format_rule_with_llm_fallback(
            llm_router=llm_router,
            project_id=valid_pid,
            raw_text=body.raw_text,
            category=body.category,
        )
        if not formatted_rule:
            raise ValidationFailure("Rule text must not be empty")

        g_path = global_rules_path(dirs.root)
        if is_global:
            added, g_md = await asyncio.to_thread(append_rule_deduplicated, g_path, formatted_rule)
            p_md = ""
        else:
            if valid_pid is None:
                raise ValidationFailure("Project target requires a valid project_id")
            brain = brain_for(valid_pid)
            brain.scaffold()
            internal_rules_path = brain.root / "Rules.md"
            added_internal, p_md = await asyncio.to_thread(
                append_rule_deduplicated, internal_rules_path, formatted_rule
            )
            added = added_internal
            if repo_path is not None and repo_path.is_dir():
                repo_rules_path = repo_path / ".gladron_brain" / "Rules.md"
                added_repo, _ = await asyncio.to_thread(
                    append_rule_deduplicated, repo_rules_path, formatted_rule
                )
                added = added or added_repo
            g_md = read_rules_file(g_path)

        merged = merge_global_and_project_rules(g_md, p_md)
        return FormatAndSaveRuleResponse(
            target="global" if is_global else str(valid_pid),
            formatted_rule=formatted_rule,
            added=added,
            used_llm=used_llm,
            global_markdown=g_md,
            project_markdown=p_md,
            merged_markdown=merged,
        )

    @router.get("/api/builder/state", response_model=BuilderSessionState)
    async def get_builder_state() -> BuilderSessionState:
        return await asyncio.to_thread(builder_service.load_state)

    @router.post("/api/builder/init", response_model=BuilderSessionState)
    async def init_builder_project(body: BuilderInitRequest) -> BuilderSessionState:
        return await builder_service.init_project(
            name=body.name,
            description=body.description,
            folder_path=body.folder_path,
        )

    @router.post("/api/builder/confirm-rules", response_model=BuilderSessionState)
    async def confirm_builder_rules() -> BuilderSessionState:
        return await asyncio.to_thread(builder_service.confirm_rules)

    @router.post("/api/builder/queue/parse", response_model=BuilderSessionState)
    async def parse_builder_queue(body: BuilderQueueTextRequest) -> BuilderSessionState:
        return await asyncio.to_thread(builder_service.set_prompts_from_text, body.text)

    @router.post("/api/builder/queue/load-path", response_model=BuilderSessionState)
    async def load_builder_queue_path(body: BuilderQueuePathRequest) -> BuilderSessionState:
        return await asyncio.to_thread(builder_service.set_prompts_from_path, body.path)

    @router.post("/api/builder/pacing", response_model=BuilderSessionState)
    async def set_builder_pacing(body: BuilderPacingRequest) -> BuilderSessionState:
        return await asyncio.to_thread(builder_service.set_pacing_mode, body.pacing_mode)

    @router.post("/api/builder/run", response_model=BuilderSessionState)
    async def run_builder_batch(body: BuilderRunRequest) -> BuilderSessionState:
        return await builder_service.execute_batch(
            action=body.action,
            pacing_mode=body.pacing_mode,
        )

    @router.post("/api/builder/stop", response_model=BuilderSessionState)
    async def stop_builder_batch() -> BuilderSessionState:
        return await asyncio.to_thread(builder_service.request_stop)

    @router.post("/api/builder/handoff")
    async def handoff_builder_project() -> dict[str, object]:
        return await builder_service.handoff_and_reset()

    @router.post("/api/builder/reset", response_model=BuilderSessionState)
    async def reset_builder() -> BuilderSessionState:
        return await asyncio.to_thread(builder_service.reset)

    return router
