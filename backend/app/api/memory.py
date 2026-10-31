"""API router for project brain, memory, rules, proposals, ADRs, and context."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.enums import AdrStatus, ProposalKind, ProposalStatus
from app.core.errors import (
    ConfigError,
    NotFoundError,
    ValidationFailure,
)
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.db import models_core
from app.db.session import session_scope
from app.memory.actor import UserActor
from app.memory.adr import AdrDoc, AdrService, render_adr
from app.memory.brain_store import BrainStore, validate_project_id
from app.memory.context_builder import ContextBuilder, ContextRequest
from app.memory.hook_engine import HookEngine
from app.memory.proposals import ProposalService, ProposalView
from app.memory.rules import Rule, RuleSource, RulesStore
from app.memory.telemetry import TelemetryStore

MAX_FILE_PREVIEW_BYTES: Final[int] = 200 * 1024


def _actor() -> UserActor:
    # A UserActor is constructed only inside route handlers after the auth dependency has passed.
    return UserActor(name="local-user", channel="api")


class BrainTreeResponse(FrozenModel):
    files: list[str]


class BrainFileResponse(FrozenModel):
    path: str
    content: str
    truncated: bool


class RulesResponse(FrozenModel):
    rules: list[Rule]
    malformed: list[str]


class CreateRuleRequest(FrozenModel):
    text: str
    reason: str = ""
    scope: str = "all"


class ApproveProposalRequest(FrozenModel):
    text: str | None = None
    scope: str | None = None


class RejectProposalRequest(FrozenModel):
    note: str = ""


class ProposeArchiveRequest(FrozenModel):
    count: int


class CorrectionRequest(FrozenModel):
    text: str
    source_event: str


class CorrectionHitModel(FrozenModel):
    kind: str
    language: str
    statement: str


class CorrectionResponse(FrozenModel):
    status: str
    proposal_id: str | None = None
    rule_id: str | None = None
    hit: CorrectionHitModel | None = None


class AdrDetail(AdrDoc):
    markdown: str


class SectionReportModel(FrozenModel):
    name: str
    priority: int
    tokens: int
    truncated: bool
    dropped: bool


class ContextResponse(FrozenModel):
    text: str
    sha256: str
    tokens: int
    sections: list[SectionReportModel]
    over_budget: bool


class TemplateStatsModel(FrozenModel):
    template_version: str
    modules: int
    passed_modules: int
    mean_attempts_to_pass: float | None
    mean_tokens: float


class LadderStatsModel(FrozenModel):
    ladder_level: int
    attempts: int
    passes: int
    pass_rate: float


class TelemetrySummaryResponse(FrozenModel):
    by_template: list[TemplateStatsModel]
    by_ladder_level: list[LadderStatsModel]


def build_memory_router(
    *,
    token_auth: TokenAuth,
    brain_for: Callable[[str], BrainStore],
    proposals: ProposalService,
    adrs: AdrService,
    context_builder: ContextBuilder,
    session_factory: sessionmaker[Session],
    hooks: HookEngine | None = None,
    telemetry: TelemetryStore | None = None,
) -> APIRouter:
    """Build and return configured FastAPI router for memory, rules, ADRs, and context."""

    def _verify_project(project_id: str) -> str:
        valid_id = validate_project_id(project_id)
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, valid_id)
            if proj is None:
                raise NotFoundError(f"project {valid_id} not found")
        return valid_id

    router = APIRouter(
        prefix="/api/projects/{project_id}",
        dependencies=[
            Depends(make_auth_dependency(token_auth)),
            Depends(_verify_project),
        ],
    )

    @router.get("/brain/tree", response_model=BrainTreeResponse)
    async def get_brain_tree(project_id: str) -> BrainTreeResponse:
        store = brain_for(project_id)
        return BrainTreeResponse(files=store.tree())

    @router.get("/brain/file", response_model=BrainFileResponse)
    async def get_brain_file(project_id: str, path: str = Query(...)) -> BrainFileResponse:
        store = brain_for(project_id)
        p = store.resolve(path)
        if not p.is_file():
            raise NotFoundError(f"file not found: {path}")
        raw = p.read_bytes()
        if len(raw) > MAX_FILE_PREVIEW_BYTES:
            content = raw[:MAX_FILE_PREVIEW_BYTES].decode("utf-8", errors="replace")
            truncated = True
        else:
            content = raw.decode("utf-8", errors="replace")
            truncated = False
        return BrainFileResponse(path=path, content=content, truncated=truncated)

    @router.get("/brain/rules", response_model=RulesResponse)
    async def get_brain_rules(project_id: str) -> RulesResponse:
        store = RulesStore(brain_for(project_id))
        return RulesResponse(
            rules=store.list_active(),
            malformed=store.malformed_lines(),
        )

    @router.post("/brain/rules", response_model=Rule)
    async def add_brain_rule(project_id: str, body: CreateRuleRequest) -> Rule:
        store = RulesStore(brain_for(project_id))
        return store.add(
            body.text,
            reason=body.reason,
            scope=body.scope,
            source=RuleSource.USER,
            actor=_actor(),
        )

    @router.get("/proposals", response_model=list[ProposalView])
    async def list_proposals(
        project_id: str,
        status: str | None = None,
        kind: str | None = None,
    ) -> list[ProposalView]:
        p_status: ProposalStatus | None = None
        if status:
            try:
                p_status = ProposalStatus(status.upper())
            except ValueError as err:
                raise ValidationFailure(f"invalid proposal status: {status}") from err
        p_kind: ProposalKind | None = None
        if kind:
            try:
                p_kind = ProposalKind(kind.upper())
            except ValueError as err:
                raise ValidationFailure(f"invalid proposal kind: {kind}") from err
        return proposals.list(project_id, status=p_status, kind=p_kind)

    @router.post("/proposals/{proposal_id}/approve", response_model=ProposalView)
    async def approve_proposal(
        project_id: str,
        proposal_id: str,
        body: ApproveProposalRequest,
    ) -> ProposalView:
        existing = proposals.get(proposal_id)
        if existing.project_id != project_id:
            raise NotFoundError(f"proposal {proposal_id} not found in project {project_id}")
        return proposals.approve(
            proposal_id,
            actor=_actor(),
            edited_text=body.text,
            edited_scope=body.scope,
        )

    @router.post("/proposals/{proposal_id}/reject", response_model=ProposalView)
    async def reject_proposal(
        project_id: str,
        proposal_id: str,
        body: RejectProposalRequest,
    ) -> ProposalView:
        existing = proposals.get(proposal_id)
        if existing.project_id != project_id:
            raise NotFoundError(f"proposal {proposal_id} not found in project {project_id}")
        return proposals.reject(
            proposal_id,
            actor=_actor(),
            note=body.note,
        )

    @router.post("/proposals/propose-archive", response_model=ProposalView | None)
    async def propose_archive(
        project_id: str,
        body: ProposeArchiveRequest,
    ) -> ProposalView | None:
        if body.count < 1 or body.count > 30:
            raise ValidationFailure("count must be between 1 and 30")
        return proposals.propose_archive(project_id, count=body.count)

    if hooks is not None:

        @router.post("/corrections", response_model=CorrectionResponse)
        async def post_correction(
            project_id: str,
            body: CorrectionRequest,
        ) -> CorrectionResponse:
            outcome = hooks.on_user_correction(
                project_id=project_id,
                text=body.text,
                origin="user_chat",
                source_event=body.source_event,
                actor=None,
                save_as_rule=False,
            )
            hit_model = (
                CorrectionHitModel(
                    kind=outcome.hit.kind.value,
                    language=outcome.hit.language,
                    statement=outcome.hit.statement,
                )
                if outcome.hit is not None
                else None
            )
            return CorrectionResponse(
                status=outcome.status,
                proposal_id=outcome.proposal_id,
                rule_id=outcome.rule_id,
                hit=hit_model,
            )

    @router.get("/adrs", response_model=list[AdrDoc])
    async def list_adrs(
        project_id: str,
        status: str | None = None,
    ) -> list[AdrDoc]:
        a_status: AdrStatus | None = None
        if status:
            try:
                a_status = AdrStatus(status.upper())
            except ValueError as err:
                raise ValidationFailure(f"invalid ADR status: {status}") from err
        return adrs.list(project_id, status=a_status)

    @router.get("/adrs/{adr_key}", response_model=AdrDetail)
    async def get_adr(project_id: str, adr_key: str) -> AdrDetail:
        doc = adrs.get(project_id, adr_key)
        return AdrDetail(
            key=doc.key,
            title=doc.title,
            status=doc.status,
            date=doc.date,
            supersedes=doc.supersedes,
            enforce=doc.enforce,
            body_markdown=doc.body_markdown,
            markdown=render_adr(doc),
        )

    @router.post("/adrs/{adr_key}/accept", response_model=AdrDetail)
    async def accept_adr(project_id: str, adr_key: str) -> AdrDetail:
        doc = adrs.accept(project_id, adr_key, actor=_actor())
        return AdrDetail(
            key=doc.key,
            title=doc.title,
            status=doc.status,
            date=doc.date,
            supersedes=doc.supersedes,
            enforce=doc.enforce,
            body_markdown=doc.body_markdown,
            markdown=render_adr(doc),
        )

    @router.post("/adrs/{adr_key}/reject", response_model=AdrDetail)
    async def reject_adr(project_id: str, adr_key: str) -> AdrDetail:
        doc = adrs.reject(project_id, adr_key, actor=_actor())
        return AdrDetail(
            key=doc.key,
            title=doc.title,
            status=doc.status,
            date=doc.date,
            supersedes=doc.supersedes,
            enforce=doc.enforce,
            body_markdown=doc.body_markdown,
            markdown=render_adr(doc),
        )

    @router.get("/context", response_model=ContextResponse)
    async def get_context(
        project_id: str,
        module_id: str = Query(...),
        purpose: str = Query(default="preview"),
        budget_tokens: int = Query(default=24000),
    ) -> ContextResponse:
        if budget_tokens < 100 or budget_tokens > 200_000:
            raise ValidationFailure("budget_tokens must be between 100 and 200000")
        if not purpose or len(purpose) > 20:
            raise ValidationFailure("purpose must be a non-empty string of at most 20 characters")

        with session_scope(session_factory) as s:
            mod = s.scalar(
                select(models_core.Module).where(
                    models_core.Module.id == module_id,
                    models_core.Module.project_id == project_id,
                )
            )
            if mod is None:
                raise NotFoundError(f"module {module_id} not found in project {project_id}")

        req = ContextRequest(
            project_id=project_id,
            module_id=module_id,
            purpose=purpose,
            budget_tokens=budget_tokens,
        )
        built = context_builder.build(req)
        return ContextResponse(
            text=built.text,
            sha256=built.sha256,
            tokens=built.tokens,
            sections=[
                SectionReportModel(
                    name=s.name,
                    priority=s.priority,
                    tokens=s.tokens,
                    truncated=s.truncated,
                    dropped=s.dropped,
                )
                for s in built.sections
            ],
            over_budget=built.over_budget,
        )

    if telemetry is not None:

        @router.get("/telemetry/summary", response_model=TelemetrySummaryResponse)
        async def get_telemetry_summary(project_id: str) -> TelemetrySummaryResponse:
            if telemetry is None:
                raise ConfigError("telemetry is not configured")
            bt = telemetry.by_template(project_id)
            bl = telemetry.by_ladder_level(project_id)
            return TelemetrySummaryResponse(
                by_template=[
                    TemplateStatsModel(
                        template_version=t.template_version,
                        modules=t.modules,
                        passed_modules=t.passed_modules,
                        mean_attempts_to_pass=t.mean_attempts_to_pass,
                        mean_tokens=t.mean_tokens,
                    )
                    for t in bt
                ],
                by_ladder_level=[
                    LadderStatsModel(
                        ladder_level=lvl.ladder_level,
                        attempts=lvl.attempts,
                        passes=lvl.passes,
                        pass_rate=lvl.pass_rate,
                    )
                    for lvl in bl
                ],
            )

    return router
