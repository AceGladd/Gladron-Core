"""API router for project brain, memory, rules, proposals, ADRs, and context."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Final, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.enums import AdrStatus, ProposalKind, ProposalStatus
from app.core.errors import (
    ConfigError,
    GladronError,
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
logger = logging.getLogger(__name__)


def _has_meaningful_markdown(text: str, empty_headings: frozenset[str]) -> bool:
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("#") and stripped.lstrip("#").strip().lower() in empty_headings:
            continue
        return True
    return False


def _merge_missing_lines(base_text: str, incoming_text: str, empty_headings: frozenset[str]) -> str:
    """Append non-duplicate lines from incoming_text into base_text."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in base_text.splitlines():
        stripped = raw.strip()
        if stripped:
            seen.add(" ".join(stripped.split()))
        result.append(raw.rstrip())

    added = False
    for raw in incoming_text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("#") and stripped.lstrip("#").strip().lower() in empty_headings:
            continue
        key = " ".join(stripped.split())
        if key not in seen:
            seen.add(key)
            result.append(raw.rstrip())
            added = True

    if not added:
        return base_text
    return "\n".join(result).rstrip() + "\n"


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


BrainOperatingProfile = Literal["normal", "economical", "manual"]


class BrainProfileRequest(FrozenModel):
    profile: BrainOperatingProfile


class BrainProfileResponse(FrozenModel):
    profile: BrainOperatingProfile


class BrainLessonCountsView(FrozenModel):
    confirmed: int = 0
    candidates: int = 0
    dormant: int = 0


class BrainUsageSummaryView(FrozenModel):
    injected: int = 0
    cited: int = 0
    ok: int = 0
    wrong: int = 0
    stale: int = 0
    dead_weight: int = 0


class BrainAuditSummaryView(FrozenModel):
    checked_files: int = 0
    contradictions: int = 0
    duplicates: int = 0
    broken_links: int = 0
    findings_count: int = 0
    linked_pairs_skipped: int = 0
    stale_anchors: int = 0
    dead_weight: int = 0


class BrainSelfTestSummaryView(FrozenModel):
    passed: bool = True
    total_cases: int = 0
    passed_cases: int = 0
    controls_missed: int = 0


class BrainHealthResponse(FrozenModel):
    brain_version: str = "3.22.0"
    profile: BrainOperatingProfile = "normal"
    lessons: BrainLessonCountsView = Field(default_factory=BrainLessonCountsView)
    usage: BrainUsageSummaryView = Field(default_factory=BrainUsageSummaryView)
    hygiene_notices: list[str] = Field(default_factory=list)
    indexed_passages: int = 0
    last_audit: BrainAuditSummaryView | None = None
    last_selftest: BrainSelfTestSummaryView | None = None


class BrainSearchRequest(FrozenModel):
    query: str = Field(min_length=1, max_length=2_000)
    also_queries: list[str] = Field(default_factory=list)
    share: Literal["top", "balanced"] = "balanced"
    strip_fillers: bool = True
    abstain_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    max_passages: int = Field(default=5, ge=1, le=20)
    token_budget: int = Field(default=1_200, ge=100, le=16_000)


class BrainRejectLessonRequest(FrozenModel):
    reason: str = Field(default="", max_length=300)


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

    def _repo_path_for(project_id: str) -> Path | None:
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None or not proj.target_repo_path:
                return None
            return Path(proj.target_repo_path)

    def _sync_rules_from_repo(project_id: str, brain: BrainStore) -> None:
        repo = _repo_path_for(project_id)
        if repo is None:
            return
        repo_rules = repo / ".gladron_brain" / "Rules.md"
        if not repo_rules.is_file():
            return
        try:
            repo_text = repo_rules.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        empty_titles = frozenset({"rules", "active rules"})
        if not _has_meaningful_markdown(repo_text, empty_titles):
            return

        internal_text = brain.read_text("Rules.md") if brain.exists("Rules.md") else ""
        if not _has_meaningful_markdown(internal_text, empty_titles):
            try:
                brain.write_protected("Rules.md", repo_text, actor=_actor())
            except (OSError, GladronError) as exc:
                logger.debug("Skipping repo Rules.md import for %s: %s", project_id, exc)
            return

        try:
            internal_path = brain.resolve("Rules.md")
            if internal_path.is_file() and repo_rules.stat().st_mtime > internal_path.stat().st_mtime:
                merged = _merge_missing_lines(internal_text, repo_text, empty_titles)
                if merged != internal_text:
                    brain.write_protected("Rules.md", merged, actor=_actor())
        except (OSError, GladronError) as exc:
            logger.debug("Skipping repo Rules.md merge for %s: %s", project_id, exc)

    def _sync_conventions_from_repo(project_id: str, brain: BrainStore) -> None:
        repo = _repo_path_for(project_id)
        if repo is None:
            return
        repo_conv = repo / ".gladron_brain" / "CONVENTIONS.md"
        if not repo_conv.is_file():
            return
        try:
            repo_text = repo_conv.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        empty_titles = frozenset({"conventions"})
        if not _has_meaningful_markdown(repo_text, empty_titles):
            return
        internal_text = brain.read_text("CONVENTIONS.md") if brain.exists("CONVENTIONS.md") else ""
        if not _has_meaningful_markdown(internal_text, empty_titles):
            try:
                brain.write_text("CONVENTIONS.md", repo_text)
            except (OSError, GladronError) as exc:
                logger.debug("Skipping repo CONVENTIONS.md import for %s: %s", project_id, exc)

    def _mirror_rules_to_repo(project_id: str, brain: BrainStore) -> None:
        repo = _repo_path_for(project_id)
        if repo is None:
            return
        repo_brain_dir = repo / ".gladron_brain"
        if not repo_brain_dir.is_dir() or not brain.exists("Rules.md"):
            return
        try:
            internal_text = brain.read_text("Rules.md")
            BrainStore(repo_brain_dir).write_protected("Rules.md", internal_text, actor=_actor())
        except (OSError, GladronError) as exc:
            logger.debug("Skipping Rules.md mirror to repo for %s: %s", project_id, exc)

    @router.get("/brain/file", response_model=BrainFileResponse)
    async def get_brain_file(project_id: str, path: str = Query(...)) -> BrainFileResponse:
        store = brain_for(project_id)
        if path == "Rules.md":
            _sync_rules_from_repo(project_id, store)
        elif path == "CONVENTIONS.md":
            _sync_conventions_from_repo(project_id, store)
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
        brain = brain_for(project_id)
        _sync_rules_from_repo(project_id, brain)
        store = RulesStore(brain)
        return RulesResponse(
            rules=store.list_active(),
            malformed=store.malformed_lines(),
        )

    @router.post("/brain/rules", response_model=Rule)
    async def add_brain_rule(project_id: str, body: CreateRuleRequest) -> Rule:
        brain = brain_for(project_id)
        _sync_rules_from_repo(project_id, brain)
        store = RulesStore(brain)
        rule = store.add(
            body.text,
            reason=body.reason,
            scope=body.scope,
            source=RuleSource.USER,
            actor=_actor(),
        )
        _mirror_rules_to_repo(project_id, brain)
        return rule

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
        approved = proposals.approve(
            proposal_id,
            actor=_actor(),
            edited_text=body.text,
            edited_scope=body.scope,
        )
        _mirror_rules_to_repo(project_id, brain_for(project_id))
        return approved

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

    def _project_repo_root(project_id: str, brain: BrainStore) -> Path:
        with session_scope(session_factory) as s:
            proj = s.scalar(
                select(models_core.Project).where(models_core.Project.id == project_id)
            )
            if proj is not None and proj.target_repo_path:
                cand = Path(proj.target_repo_path)
                if cand.is_dir():
                    return cand
        return brain.root.parent

    @router.get("/brain/health", response_model=BrainHealthResponse)
    async def get_brain_health(project_id: str) -> BrainHealthResponse:
        """Return V3.22 Brain operating profile, LessonStore counts, usage, hygiene & audit/self-test."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.brain_hygiene import check_brain_hygiene_notices
        from app.memory.brain_selftest import SELFTEST_LAST_FILE
        from app.memory.lesson_store import LessonStore, load_brain_profile
        from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever

        cfg = load_brain_profile(brain)
        store = LessonStore(brain.root, repo_root=repo_root)
        all_lessons = store.list_lessons()
        counts = BrainLessonCountsView(
            confirmed=sum(1 for r in all_lessons if r.status == "confirmed"),
            candidates=sum(1 for r in all_lessons if r.status == "candidate"),
            dormant=sum(1 for r in all_lessons if r.status == "dormant"),
        )
        u_sum = store.usage_summary(window_days=30)
        usage_view = BrainUsageSummaryView(
            injected=u_sum.injected,
            cited=u_sum.cited,
            ok=u_sum.ok,
            wrong=u_sum.wrong,
            stale=u_sum.stale,
            dead_weight=u_sum.dead_weight,
        )
        hygiene_notices = check_brain_hygiene_notices(brain)
        indexed_passages = 0
        if (brain.root / PASSAGE_INDEX_DB).is_file():
            try:
                indexed_passages = PassageRetriever(
                    brain.root / PASSAGE_INDEX_DB, [brain.root]
                ).passage_count()
            except Exception as exc:
                logger.debug("Ignoring passage count error: %s", exc)

        last_audit: BrainAuditSummaryView | None = None
        if brain.exists("audit-last.json"):
            try:
                raw_a = json.loads(brain.read_text("audit-last.json"))
                if isinstance(raw_a, dict):
                    last_audit = BrainAuditSummaryView.model_validate(raw_a)
            except Exception as exc:
                logger.debug("Ignoring corrupt audit-last.json: %s", exc)

        last_st: BrainSelfTestSummaryView | None = None
        if brain.exists(SELFTEST_LAST_FILE):
            try:
                raw_s = json.loads(brain.read_text(SELFTEST_LAST_FILE))
                if isinstance(raw_s, dict):
                    last_st = BrainSelfTestSummaryView(
                        passed=bool(raw_s.get("passed", True)),
                        total_cases=int(raw_s.get("total_cases", 0)),
                        passed_cases=int(raw_s.get("passed_cases", 0)),
                        controls_missed=int(raw_s.get("controls_missed", 0)),
                    )
            except Exception as exc:
                logger.debug("Ignoring corrupt selftest-last.json: %s", exc)

        return BrainHealthResponse(
            brain_version="3.22.0",
            profile=cfg.profile,
            lessons=counts,
            usage=usage_view,
            hygiene_notices=hygiene_notices,
            indexed_passages=indexed_passages,
            last_audit=last_audit,
            last_selftest=last_st,
        )

    @router.put("/brain/profile", response_model=BrainProfileResponse)
    async def put_brain_profile(
        project_id: str,
        body: BrainProfileRequest,
    ) -> BrainProfileResponse:
        """Persist the Brain operating profile (normal / economical / manual)."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        from app.memory.lesson_store import save_brain_profile

        cfg = save_brain_profile(brain, body.profile)
        return BrainProfileResponse(profile=cfg.profile)

    @router.post("/brain/audit", response_model=BrainAuditSummaryView)
    async def post_brain_audit(project_id: str) -> BrainAuditSummaryView:
        """Run deterministic 0-token V3.22 Memory Audit including LessonStore anchors & dead-weight."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.lesson_store import LessonStore
        from app.memory.memory_audit import audit_brain_memory

        store = LessonStore(brain.root, repo_root=repo_root)
        report = audit_brain_memory(repo_root, brain, lesson_store=store)
        summary = BrainAuditSummaryView(
            checked_files=report.files_scanned,
            contradictions=sum(
                1 for f in report.findings if f.kind == "status_contradiction"
            ),
            duplicates=sum(1 for f in report.findings if f.kind == "near_duplicate"),
            broken_links=sum(1 for f in report.findings if f.kind == "broken_reference"),
            findings_count=len(report.findings),
            linked_pairs_skipped=report.linked_pairs_skipped,
            stale_anchors=sum(1 for f in report.findings if f.kind == "stale_anchor"),
            dead_weight=sum(1 for f in report.findings if f.kind == "dead_weight"),
        )
        brain.write_text(
            "audit-last.json",
            json.dumps(summary.model_dump(mode="json"), indent=2) + "\n",
        )
        return summary

    @router.post("/brain/selftest", response_model=BrainSelfTestSummaryView)
    async def post_brain_selftest(project_id: str) -> BrainSelfTestSummaryView:
        """Run deterministic 0-token Brain Retrieval Self-Test with negative controls."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.brain_selftest import run_brain_selftest

        rep = run_brain_selftest(brain=brain, repo_root=repo_root)
        return BrainSelfTestSummaryView(
            passed=rep.passed,
            total_cases=rep.total_cases,
            passed_cases=rep.passed_cases,
            controls_missed=rep.controls_missed,
        )

    @router.get("/brain/lessons")
    async def list_brain_lessons(
        project_id: str,
        status: Literal["candidate", "confirmed", "dormant", "discarded"] | None = None,
    ) -> list[dict[str, object]]:
        """List stored LessonStore records with content-bound confirmation codes (V3.21/V3.22)."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.lesson_store import LessonStore, confirmation_code

        store = LessonStore(brain.root, repo_root=repo_root)
        records = store.list_lessons(status=status)
        out: list[dict[str, object]] = []
        for rec in records:
            dumped = rec.model_dump(mode="json")
            dumped["confirmation_code"] = confirmation_code(rec)
            out.append(dumped)
        return out

    @router.post("/brain/lessons/{lesson_id}/approve")
    async def approve_brain_lesson(project_id: str, lesson_id: str) -> dict[str, object]:
        """Confirm a candidate lesson in LessonStore."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.lesson_store import LessonStore, confirmation_code

        store = LessonStore(brain.root, repo_root=repo_root)
        rec = store.approve_lesson(lesson_id)
        if rec is None:
            raise NotFoundError(f"lesson {lesson_id} not found")
        dumped = rec.model_dump(mode="json")
        dumped["confirmation_code"] = confirmation_code(rec)
        return dumped

    @router.post("/brain/lessons/{lesson_id}/reject")
    async def reject_brain_lesson(
        project_id: str,
        lesson_id: str,
        body: BrainRejectLessonRequest,
    ) -> dict[str, object]:
        """Discard a candidate lesson in LessonStore."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.lesson_store import LessonStore, confirmation_code

        store = LessonStore(brain.root, repo_root=repo_root)
        rec = store.reject_lesson(lesson_id, reason=body.reason)
        if rec is None:
            raise NotFoundError(f"lesson {lesson_id} not found")
        dumped = rec.model_dump(mode="json")
        dumped["confirmation_code"] = confirmation_code(rec)
        return dumped

    @router.post("/brain/search")
    async def search_brain_passages(
        project_id: str,
        body: BrainSearchRequest,
    ) -> dict[str, object]:
        """Run live V3.22 PassageRetriever search with balanced share & bilingual also_queries."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever

        roots = [brain.root]
        repo_brain = repo_root / ".gladron_brain"
        if repo_brain.is_dir() and repo_brain.resolve() != brain.root.resolve():
            roots.append(repo_brain)
        retriever = PassageRetriever(brain.root / PASSAGE_INDEX_DB, roots)
        retriever.ensure_fresh_index()
        res = retriever.retrieve(
            body.query,
            max_passages=body.max_passages,
            token_budget=body.token_budget,
            auto_reindex_stale=True,
            strip_fillers=body.strip_fillers,
            share=body.share,
            also_queries=body.also_queries,
            abstain_coverage=body.abstain_coverage,
        )
        return dict(res.model_dump(mode="json"))

    @router.get("/brain/recap")
    async def get_brain_recap(
        project_id: str,
        days: int = Query(default=1, ge=1, le=30),
    ) -> dict[str, object]:
        """Return deterministic 0-LLM V3.22 Brain recap over the last `days`."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        repo_root = _project_repo_root(project_id, brain)
        from app.memory.recap import generate_brain_recap

        rep = generate_brain_recap(brain, repo_root, days=days)
        return dict(rep.model_dump(mode="json"))

    @router.get("/brain/session-writes")
    async def get_brain_session_writes(
        project_id: str,
        session_id: str | None = None,
        days: int = Query(default=30, ge=1, le=30),
    ) -> list[dict[str, object]]:
        """List non-private Brain writes recorded in `session_writes.jsonl` (V3.20)."""
        validate_project_id(project_id)
        brain = brain_for(project_id)
        from app.memory.checkpoint import list_session_writes

        writes = list_session_writes(brain, session_id=session_id, days=days)
        return [dict(w.model_dump(mode="json")) for w in writes]

    return router
