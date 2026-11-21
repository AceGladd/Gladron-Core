"""API router for technology inception, decomposition planning, ARRs, slicing, and prompts."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.autobuild import AutoBuildStartRequest, AutoBuildStatus, AutonomousBuildService
from app.core.enums import ArrStatus, AutonomyMode, ModuleKind, ModuleStatus
from app.core.errors import NotFoundError, ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.types import FrozenModel
from app.db import models_core
from app.db.session import session_scope
from app.llm.contract_tests import (
    ContractTestGenerator,
    Stack,
    detect_stack,
)
from app.llm.contracts import ArrService, ArrView
from app.llm.decomposer import Decomposer
from app.llm.inception import (
    FootprintReport,
    InceptionPipeline,
)
from app.llm.inception_interview import Answer, Fork
from app.llm.inception_stack import StackChallengeReport
from app.llm.plan import (
    Plan,
    PlanModule,
    approve_plan,
    edit_module,
    module_view_from,
    persist_plan,
)
from app.llm.prompts import FixReport, PromptCompiler
from app.llm.slicer import SliceProposal, Slicer
from app.memory.actor import UserActor
from app.memory.brain_store import validate_project_id

__all__ = [
    "ArrActionRequest",
    "ContractTestFileModel",
    "ContractTestGenRequest",
    "ContractTestsResponse",
    "CreateArrRequest",
    "DecomposeResponse",
    "InceptionAnswerRequest",
    "InceptionResultResponse",
    "InceptionStartRequest",
    "InceptionStatusResponse",
    "ModulePatchRequest",
    "PlanDependencySummary",
    "PlanModuleSummary",
    "PlanProblemModel",
    "PlanStatusResponse",
    "PreviewPromptResponse",
    "SliceApplyRequest",
    "SliceApplyResponse",
    "SliceProposalResponse",
    "SliceProposeRequest",
    "build_planning_router",
]


def _actor() -> UserActor:
    """Construct UserActor for authorized user action routes."""
    return UserActor(name="local-user", channel="api")


class InceptionStartRequest(FrozenModel):
    """Payload to initiate technology inception analysis on a specification."""

    spec: str
    mode: AutonomyMode = AutonomyMode.COLLABORATIVE_PARTNER
    deep: bool = False


class InceptionResultResponse(FrozenModel):
    """Summary of inception pipeline execution output."""

    status: str
    report: StackChallengeReport | None = None
    pending_forks: list[Fork] = Field(default_factory=list)
    footprint: FootprintReport | None = None
    adr_keys: list[str] = Field(default_factory=list)
    lock_path: str | None = None
    notes: list[str] = Field(default_factory=list)


class InceptionStatusResponse(FrozenModel):
    """Saved inception state including challenge report, interview forks, and decisions."""

    report: StackChallengeReport | None = None
    forks: list[Fork] = Field(default_factory=list)
    answers: list[Answer] = Field(default_factory=list)


class InceptionAnswerRequest(FrozenModel):
    """User decision payload resolving an architectural interview question."""

    fork_id: str
    option_id: str
    note: str = ""


class PlanProblemModel(FrozenModel):
    """Diagnostic problem report detected during plan validation."""

    module_index: int | None
    code: str
    message: str


class DecomposeResponse(FrozenModel):
    """Result of specification decomposition into an architectural plan."""

    plan: Plan
    problems: list[PlanProblemModel] = Field(default_factory=list)


class PlanModuleSummary(FrozenModel):
    """Projected summary view of a planned module."""

    id: str
    order_index: int
    title: str
    kind: ModuleKind
    status: ModuleStatus
    description: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(default_factory=list)
    allowed_dependencies: list[str] = Field(default_factory=list)
    risk_tags: list[str] = Field(default_factory=list)


class PlanDependencySummary(FrozenModel):
    """Directed dependency link between two planned modules."""

    module_id: str
    depends_on_module_id: str


class PlanStatusResponse(FrozenModel):
    """Current state of modules, dependencies, and validation diagnostics for a project."""

    modules: list[PlanModuleSummary] = Field(default_factory=list)
    dependencies: list[PlanDependencySummary] = Field(default_factory=list)
    state: str | None = None
    problems: list[PlanProblemModel] = Field(default_factory=list)


class ModulePatchRequest(FrozenModel):
    """Editable field patch for a pending or halted module."""

    title: str | None = None
    description: str | None = None
    acceptance_criteria: list[str] | None = None
    allowed_paths: list[str] | None = None
    allowed_dependencies: list[str] | None = None
    risk_tags: list[str] | None = None
    kind: ModuleKind | None = None
    complexity: Literal["S", "M", "L"] | None = None


class CreateArrRequest(FrozenModel):
    """Payload to open a new Architecture Revision Request."""

    kind: Literal["contract", "adr"]
    target: str
    title: str
    justification: str
    proposed_diff: str
    module_id: str | None = None


class ArrActionRequest(FrozenModel):
    """Optional note accompanying an ARR approval or rejection."""

    note: str = ""


class SliceProposeRequest(FrozenModel):
    """Reason triggering a request for LLM-driven module decomposition."""

    reason: str


class SliceProposalResponse(FrozenModel):
    """Structured proposal splitting a parent module into children."""

    parent_id: str
    children: list[PlanModule]
    reasons: list[str] = Field(default_factory=list)


class SliceApplyRequest(FrozenModel):
    """Proposal payload to apply to the database DAG."""

    parent_id: str | None = None
    children: list[PlanModule]
    reasons: list[str] = Field(default_factory=list)


class SliceApplyResponse(FrozenModel):
    """List of newly created child module identifiers."""

    module_ids: list[str] = Field(default_factory=list)


class PreviewPromptResponse(FrozenModel):
    """Compiled prompt text and token/digest metrics for inspection."""

    text: str
    sha256: str
    tokens: int
    truncated_sections: list[str] = Field(default_factory=list)


class ContractTestFileModel(FrozenModel):
    """Contract test file relative path and source content."""

    path: str
    content: str


class ContractTestsResponse(FrozenModel):
    """Contract test set for a module."""

    files: list[ContractTestFileModel] = Field(default_factory=list)
    module_order: int


class ContractTestGenRequest(FrozenModel):
    """Optional target test runner stack specification."""

    stack: Stack | None = None


def build_planning_router(
    *,
    token_auth: TokenAuth,
    pipeline: InceptionPipeline,
    decomposer: Decomposer,
    arr: ArrService,
    slicer: Slicer,
    compiler: PromptCompiler,
    contract_tests: ContractTestGenerator,
    session_factory: sessionmaker[Session],
    known_dependencies_for: Callable[[str], Sequence[str]],
    autobuild: AutonomousBuildService | None = None,
) -> APIRouter:
    """Build and return configured FastAPI router for inception, planning, ARRs, slicing, and prompts."""

    def _verify_project(project_id: str) -> str:
        valid_id = validate_project_id(project_id)
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, valid_id)
            if proj is None:
                raise NotFoundError(f"project {valid_id} not found", details={"project_id": valid_id})
        return valid_id

    router = APIRouter(
        prefix="/api/projects/{project_id}",
        dependencies=[
            Depends(make_auth_dependency(token_auth)),
            Depends(_verify_project),
        ],
    )

    @router.post("/inception/start", response_model=InceptionResultResponse)
    async def inception_start(
        project_id: str,
        body: InceptionStartRequest,
    ) -> InceptionResultResponse:
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            proj.spec_markdown = body.spec
            s.commit()

        res = await pipeline.run(project_id, body.spec, mode=body.mode, deep=body.deep)
        return InceptionResultResponse(
            status=res.status,
            report=res.report,
            pending_forks=list(res.pending_forks),
            footprint=res.footprint,
            adr_keys=list(res.adr_keys),
            lock_path=str(res.lock_path) if res.lock_path is not None else None,
            notes=list(res.notes),
        )

    @router.get("/inception/status", response_model=InceptionStatusResponse)
    async def inception_status(project_id: str) -> InceptionStatusResponse:
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            inc = s_json.get("inception", {}) if isinstance(s_json, dict) else {}
            raw_rep = inc.get("report")
            rep: StackChallengeReport | None = None
            if raw_rep is not None:
                try:
                    rep = StackChallengeReport.model_validate(raw_rep)
                except Exception:
                    rep = None

        forks = pipeline.decisions.load_forks(project_id)
        answers = pipeline.decisions.load_answers(project_id)
        return InceptionStatusResponse(
            report=rep,
            forks=forks,
            answers=answers,
        )

    @router.post("/inception/answer")
    async def inception_answer(
        project_id: str,
        body: InceptionAnswerRequest,
    ) -> dict[str, str]:
        actor = _actor()
        pipeline.answer(
            project_id,
            body.fork_id,
            body.option_id,
            actor=actor,
            note=body.note,
        )
        return {"status": "ok"}

    @router.post("/decompose", response_model=DecomposeResponse)
    async def decompose_plan(project_id: str) -> DecomposeResponse:
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            spec = proj.spec_markdown or ""

        known_deps = known_dependencies_for(project_id)
        res = await decomposer.decompose(project_id, spec, known_dependencies=known_deps)
        persist_plan(session_factory, project_id, res.plan)

        problems_data = [
            {"module_index": p.module_index, "code": p.code, "message": p.message}
            for p in res.problems
        ]
        with session_scope(session_factory) as s:
            p = s.get(models_core.Project, project_id)
            if p is not None:
                s_json = dict(p.settings_json) if isinstance(p.settings_json, dict) else {}
                plan_cfg = dict(s_json.get("plan", {}))
                plan_cfg["problems"] = problems_data
                s_json["plan"] = plan_cfg
                p.settings_json = s_json
                s.commit()

        return DecomposeResponse(
            plan=res.plan,
            problems=[
                PlanProblemModel(module_index=p.module_index, code=p.code, message=p.message)
                for p in res.problems
            ],
        )

    @router.get("/plan", response_model=PlanStatusResponse)
    async def get_plan(project_id: str) -> PlanStatusResponse:
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")

            mods = s.scalars(
                select(models_core.Module)
                .where(models_core.Module.project_id == project_id)
                .order_by(models_core.Module.order_index)
            ).all()

            deps = s.scalars(
                select(models_core.ModuleDependency)
                .join(
                    models_core.Module,
                    models_core.Module.id == models_core.ModuleDependency.module_id,
                )
                .where(models_core.Module.project_id == project_id)
            ).all()

            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            plan_cfg = s_json.get("plan", {}) if isinstance(s_json, dict) else {}
            state = plan_cfg.get("state")
            raw_probs = plan_cfg.get("problems", [])
            probs: list[PlanProblemModel] = [
                PlanProblemModel(
                    module_index=rp.get("module_index"),
                    code=str(rp.get("code", "")),
                    message=str(rp.get("message", "")),
                )
                for rp in raw_probs
                if isinstance(rp, dict)
            ]

            return PlanStatusResponse(
                modules=[
                    PlanModuleSummary(
                        id=m.id,
                        order_index=m.order_index,
                        title=m.title,
                        kind=m.kind,
                        status=m.status,
                        description=m.description or "",
                        acceptance_criteria=list(m.acceptance_criteria or []),
                        allowed_paths=list(m.allowed_paths or []),
                        allowed_dependencies=list(m.allowed_dependencies or []),
                        risk_tags=list(m.risk_tags or []),
                    )
                    for m in mods
                ],
                dependencies=[
                    PlanDependencySummary(
                        module_id=d.module_id,
                        depends_on_module_id=d.depends_on_module_id,
                    )
                    for d in deps
                ],
                state=state,
                problems=probs,
            )

    @router.put("/plan/modules/{module_id}")
    async def put_plan_module(
        project_id: str,
        module_id: str,
        body: ModulePatchRequest,
    ) -> dict[str, str]:
        actor = _actor()
        with session_scope(session_factory) as s:
            mod = s.get(models_core.Module, module_id)
            if mod is None or mod.project_id != project_id:
                raise NotFoundError(f"module {module_id} not found in project {project_id}")

        patch = body.model_dump(exclude_unset=True)
        edit_module(session_factory, module_id, patch, actor=actor)
        return {"status": "ok"}

    @router.post("/plan/approve")
    async def post_plan_approve(project_id: str) -> dict[str, int]:
        actor = _actor()
        ready_count = approve_plan(session_factory, project_id, actor=actor)
        return {"ready_count": ready_count}

    @router.get("/arrs", response_model=list[ArrView])
    async def get_arrs(
        project_id: str,
        status: ArrStatus | None = None,
    ) -> list[ArrView]:
        return arr.list(project_id, status=status)

    @router.post("/arrs", response_model=ArrView)
    async def create_arr(
        project_id: str,
        body: CreateArrRequest,
    ) -> ArrView:
        arr_id = arr.open(
            project_id,
            kind=body.kind,
            target=body.target,
            title=body.title,
            justification=body.justification,
            proposed_diff=body.proposed_diff,
            module_id=body.module_id,
        )
        return arr.get(arr_id)

    @router.post("/arrs/{arr_id}/approve", response_model=ArrView)
    async def approve_arr(
        project_id: str,
        arr_id: str,
        body: ArrActionRequest | None = None,
    ) -> ArrView:
        actor = _actor()
        note = body.note if body is not None else ""
        return arr.approve(arr_id, actor=actor, note=note)

    @router.post("/arrs/{arr_id}/reject", response_model=ArrView)
    async def reject_arr(
        project_id: str,
        arr_id: str,
        body: ArrActionRequest | None = None,
    ) -> ArrView:
        actor = _actor()
        note = body.note if body is not None else ""
        return arr.reject(arr_id, actor=actor, note=note)

    @router.post("/modules/{module_id}/slice/propose", response_model=SliceProposalResponse)
    async def slice_propose(
        project_id: str,
        module_id: str,
        body: SliceProposeRequest,
    ) -> SliceProposalResponse:
        prop = await slicer.propose(project_id, module_id, reason=body.reason)
        return SliceProposalResponse(
            parent_id=prop.parent_id,
            children=list(prop.children),
            reasons=list(prop.reasons),
        )

    @router.post("/slice/apply", response_model=SliceApplyResponse)
    @router.post("/modules/{module_id}/slice/apply", response_model=SliceApplyResponse)
    async def slice_apply(
        project_id: str,
        body: SliceApplyRequest,
        module_id: str | None = None,
    ) -> SliceApplyResponse:
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            auto_slice_enabled = bool(s_json.get("auto_slice", False))

        target_parent = module_id or body.parent_id
        if not target_parent:
            raise ValidationFailure("parent_id must be provided in URL or request body")

        proposal = SliceProposal(
            parent_id=target_parent,
            children=body.children,
            reasons=body.reasons,
        )

        actor = None if auto_slice_enabled else _actor()
        res_ids = slicer.apply(
            project_id,
            proposal,
            actor=actor,
            auto_slice=auto_slice_enabled,
        )
        return SliceApplyResponse(module_ids=res_ids)

    @router.get("/modules/{module_id}/preview-prompt", response_model=PreviewPromptResponse)
    async def preview_prompt(
        project_id: str,
        module_id: str,
        attempt: int = 1,
        level: int = 1,
    ) -> PreviewPromptResponse:
        if level < 1 or level > 5:
            raise ValidationFailure(
                f"level must be between 1 and 5, got {level}",
                details={"level": level},
            )
        if attempt < 1:
            raise ValidationFailure(
                f"attempt must be >= 1, got {attempt}",
                details={"attempt": attempt},
            )

        if level == 1:
            compiled = compiler.build_task_prompt(project_id, module_id, attempt=attempt)
        else:
            canned_report = FixReport(
                findings_markdown="[PREVIEW] No actual failures detected; preview mode.",
                test_output_tail="[PREVIEW] Test runner output tail.",
                forensic=None,
                lessons=(),
                do_not=(),
                whisper=None,
                preserve_note="[PREVIEW] Backward compatibility note.",
            )
            compiled = compiler.build_fix_prompt(
                project_id,
                module_id,
                attempt=attempt,
                ladder_level=level,
                report=canned_report,
            )

        return PreviewPromptResponse(
            text=compiled.text,
            sha256=compiled.sha256,
            tokens=compiled.tokens,
            truncated_sections=list(compiled.truncated_sections),
        )

    @router.get("/modules/{module_id}/contract-tests", response_model=ContractTestsResponse)
    async def get_contract_tests(
        project_id: str,
        module_id: str,
    ) -> ContractTestsResponse:
        with session_scope(session_factory) as s:
            mod = s.get(models_core.Module, module_id)
            if mod is None or mod.project_id != project_id:
                raise NotFoundError(f"module {module_id} not found in project {project_id}")
            order_idx = mod.order_index

        brain = contract_tests.brain_for(project_id)
        test_set = contract_tests.load(brain, order_idx)
        files = (
            [ContractTestFileModel(path=f.path, content=f.content) for f in test_set.files]
            if test_set is not None
            else []
        )
        return ContractTestsResponse(files=files, module_order=order_idx)

    @router.post(
        "/modules/{module_id}/contract-tests/generate",
        response_model=ContractTestsResponse,
    )
    async def generate_contract_tests(
        project_id: str,
        module_id: str,
        body: ContractTestGenRequest | None = None,
    ) -> ContractTestsResponse:
        with session_scope(session_factory) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            mod = s.get(models_core.Module, module_id)
            if mod is None or mod.project_id != project_id:
                raise NotFoundError(f"module {module_id} not found in project {project_id}")
            target_repo = Path(proj.target_repo_path)
            mod_view = module_view_from(mod)

        target_stack: Stack
        if body is not None and body.stack is not None:
            target_stack = body.stack
        else:
            detected = detect_stack(target_repo)
            target_stack = detected if detected is not None else "python-pytest"

        test_set = await contract_tests.generate(project_id, mod_view, stack=target_stack)
        return ContractTestsResponse(
            files=[ContractTestFileModel(path=f.path, content=f.content) for f in test_set.files],
            module_order=test_set.module_order,
        )

    if autobuild is not None:
        ab_svc = autobuild

        @router.post("/autobuild/start", response_model=AutoBuildStatus)
        async def autobuild_start(
            project_id: str,
            body: AutoBuildStartRequest,
        ) -> AutoBuildStatus:
            return await ab_svc.start_autonomous_build(
                project_id,
                body.spec,
                autonomy_mode=body.autonomy_mode,
                unlimited_modules=body.unlimited_modules,
                actor=_actor(),
            )

        @router.get("/autobuild/status", response_model=AutoBuildStatus)
        async def autobuild_status(project_id: str) -> AutoBuildStatus:
            return ab_svc.get_autobuild_status(project_id)

        @router.post("/autobuild/pause")
        async def autobuild_pause(project_id: str) -> dict[str, object]:
            res = ab_svc.pause(project_id, actor=_actor())
            return {"ok": res.ok, "state": res.state.value, "message": res.message}

        @router.post("/autobuild/resume")
        async def autobuild_resume(project_id: str) -> dict[str, object]:
            res = ab_svc.resume(project_id, actor=_actor())
            return {"ok": res.ok, "state": res.state.value, "message": res.message}

        @router.post("/autobuild/abort")
        async def autobuild_abort(project_id: str) -> dict[str, object]:
            res = ab_svc.abort(project_id, actor=_actor())
            return {"ok": res.ok, "state": res.state.value, "message": res.message}

    return router
