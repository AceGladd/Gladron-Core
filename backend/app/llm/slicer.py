"""Dynamic module slicer for decomposing large, stalled, or failing modules.

Provides signals, triggers, validation, LLM-driven proposal, and atomic DAG rewiring.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus
from app.core.errors import AuthError, NotFoundError, PolicyViolation, ValidationFailure
from app.core.ids import new_id
from app.core.types import FrozenModel
from app.db.models_core import Module, ModuleDependency
from app.llm.plan import ModuleView, PlanModule, module_view_from
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage
from app.memory.actor import UserActor, require_user
from app.memory.context_builder import fence_untrusted

SLICE_SYSTEM: Final[str] = (
    "You are an architectural decomposition assistant for Gladron.\n"
    "Split the given module into 2-4 child modules.\n"
    "Children together must cover EVERY acceptance criterion of the parent "
    "(copy criteria verbatim into exactly one child each, or split compound criteria "
    "without weakening them).\n"
    "Each child has its own allowed_paths subset of the parent's allowed paths.\n"
    "Allowed dependencies of each child must be a subset of the parent's allowed dependencies.\n"
    "The first child contains models/interfaces, later children logic/endpoints.\n"
    "Children must have unique titles distinct from the parent's title.\n"
    "No child may have kind='contract'.\n"
    "Return JSON only conforming to the SlicePlan schema."
)


@dataclass(frozen=True, slots=True)
class SliceSignals:
    """Signals captured during worker execution indicating whether slicing is warranted."""

    diff_lines: int
    elapsed_fraction: float
    stub_findings_repeated: bool
    handoff_reports_truncation: bool
    fingerprint_repeats: int
    attempt: int


def should_slice(
    signals: SliceSignals,
    *,
    diff_threshold: int = 800,
) -> tuple[bool, tuple[str, ...]]:
    """Determine whether a module should be sliced based on execution signals.

    Never true when attempt >= 5.
    """
    if signals.attempt >= 5:
        return False, ()

    reasons: list[str] = []
    if signals.diff_lines > diff_threshold:
        reasons.append(f"diff size exceeds threshold ({signals.diff_lines} > {diff_threshold})")
    if signals.elapsed_fraction >= 0.6:
        reasons.append(
            f"elapsed time fraction exceeds threshold ({signals.elapsed_fraction:.2f} >= 0.6)"
        )
    if signals.stub_findings_repeated:
        reasons.append("stub findings repeated")
    if signals.handoff_reports_truncation:
        reasons.append("worker handoff reports truncation")
    if signals.fingerprint_repeats >= 2:
        reasons.append(f"failure fingerprint repeated ({signals.fingerprint_repeats} >= 2)")

    if not reasons:
        return False, ()
    return True, tuple(reasons)


class SlicePlan(FrozenModel):
    """Structured response model for an architectural slice proposal."""

    children: list[PlanModule] = Field(min_length=2, max_length=4)


def _normalize_text(text: str) -> str:
    """Lower-case and collapse whitespace."""
    return " ".join(text.lower().split())


def _is_path_allowed(child_p: str, parent_patterns: Collection[str]) -> bool:
    """Check if child_p matches parent patterns by equality, fnmatch, or glob directory prefix."""
    cp = child_p.replace("\\", "/").strip()
    for pp in parent_patterns:
        pp_norm = pp.replace("\\", "/").strip()
        if cp == pp_norm or fnmatch.fnmatch(cp, pp_norm):
            return True
        prefix = pp_norm
        while prefix.endswith(("/*", "/**", "*")):
            if prefix.endswith("/**"):
                prefix = prefix[:-3]
            elif prefix.endswith("/*"):
                prefix = prefix[:-2]
            elif prefix.endswith("*"):
                prefix = prefix[:-1]
        prefix = prefix.rstrip("/")
        if not prefix:
            return True
        if cp == prefix or cp.startswith(prefix + "/"):
            return True
    return False


def validate_slice(parent: ModuleView, plan: SlicePlan) -> list[str]:
    """Validate that a proposed slice plan preserves parent invariants and rules."""
    problems: list[str] = []

    if not (2 <= len(plan.children) <= 4):
        problems.append("SlicePlan must contain between 2 and 4 children")

    # 1. Title uniqueness and distinctness from parent
    parent_title_norm = _normalize_text(parent.title)
    seen_titles: set[str] = set()
    for child in plan.children:
        title_norm = _normalize_text(child.title)
        if title_norm == parent_title_norm:
            problems.append(f"Child module title {child.title!r} must be distinct from parent title")
        if title_norm in seen_titles:
            problems.append(f"Duplicate child module title {child.title!r}")
        seen_titles.add(title_norm)

    # 2. No child may have kind=contract
    problems.extend(
        f"Child module {child.title!r} has forbidden kind 'contract'"
        for child in plan.children
        if child.kind == ModuleKind.CONTRACT or str(child.kind).lower() == "contract"
    )

    # 3. allowed_dependencies must be subset of parent's
    parent_deps = set(parent.allowed_dependencies)
    problems.extend(
        f"Child module {child.title!r} introduces dependency {dep!r} not in parent allowed_dependencies"
        for child in plan.children
        for dep in child.allowed_dependencies
        if dep not in parent_deps
    )

    # 4. allowed_paths union must be subset of parent's
    problems.extend(
        f"Child module {child.title!r} has widened path {p!r} not covered by parent allowed_paths"
        for child in plan.children
        for p in child.allowed_paths
        if not _is_path_allowed(p, parent.allowed_paths)
    )

    # 5. Acceptance criteria rules
    parent_criteria_norm = [_normalize_text(c) for c in parent.acceptance_criteria]
    all_children_norm = [
        _normalize_text(crit)
        for child in plan.children
        for crit in child.acceptance_criteria
    ]

    # Every child criterion must be a substring of some parent criterion OR equal to a parent criterion
    for child in plan.children:
        for crit in child.acceptance_criteria:
            crit_norm = _normalize_text(crit)
            is_valid = any(crit_norm in p_norm for p_norm in parent_criteria_norm)
            if not is_valid:
                problems.append(
                    f"Child module {child.title!r} criterion {crit!r} is neither verbatim nor a substring "
                    "of any parent criterion"
                )

    # Every parent criterion must appear as a substring of some child or be covered by compound fragments
    connectors = {"and", "or", "with", "then", "also", "plus", "as", "well", "both"}
    for p_crit, p_norm in zip(parent.acceptance_criteria, parent_criteria_norm, strict=False):
        if any(p_norm in ch_norm for ch_norm in all_children_norm):
            continue

        fragments = [ch_norm for ch_norm in all_children_norm if ch_norm in p_norm]
        if not fragments:
            problems.append(
                f"Parent acceptance criterion {p_crit!r} is dropped or missing from all child modules"
            )
            continue

        rem = p_norm
        for f in sorted(fragments, key=len, reverse=True):
            rem = rem.replace(f, "")
        rem_words = set(re.findall(r"\w+", rem))
        if not rem_words.issubset(connectors):
            problems.append(
                f"Parent acceptance criterion {p_crit!r} is only partially covered by fragments; "
                f"missing: {rem.strip()!r}"
            )

    return problems


@dataclass(frozen=True, slots=True)
class SliceProposal:
    """Immutable proposal for decomposing a parent module into children."""

    parent_id: str
    children: tuple[PlanModule, ...]
    reasons: tuple[str, ...]

    def __init__(
        self,
        parent_id: str,
        children: Sequence[PlanModule],
        reasons: Sequence[str] | str,
    ) -> None:
        object.__setattr__(self, "parent_id", parent_id)
        object.__setattr__(self, "children", tuple(children))
        if isinstance(reasons, str):
            object.__setattr__(self, "reasons", (reasons,))
        else:
            object.__setattr__(self, "reasons", tuple(reasons))


class Slicer:
    """Proposes module slice plans via LLM and applies them to the database DAG."""

    def __init__(
        self,
        router: LLMRouter,
        session_factory: sessionmaker[Session],
    ) -> None:
        self.router = router
        self.session_factory = session_factory

    async def propose(
        self,
        project_id: str,
        module_id: str,
        reason: str,
    ) -> SliceProposal:
        """Propose slicing a module into 2-4 children using LLM decomposition."""
        with self.session_factory() as session:
            stmt = select(Module).where(
                Module.project_id == project_id,
                Module.id == module_id,
            )
            module_row = session.scalars(stmt).first()
            if module_row is None:
                raise NotFoundError(f"module {module_id!r} not found in project {project_id!r}")

            if module_row.code_attempts >= 5:
                raise PolicyViolation("cannot slice module with 5 or more code attempts")

            # Check ancestor chain depth >= 1 or superseded
            depth = 0
            curr_parent_id = module_row.parent_id
            while curr_parent_id is not None:
                depth += 1
                ancestor = session.scalars(
                    select(Module).where(
                        Module.project_id == project_id,
                        Module.id == curr_parent_id,
                    )
                ).first()
                if ancestor is None or depth >= 10:
                    break
                curr_parent_id = ancestor.parent_id

            if depth >= 1 or module_row.parent_id is not None or module_row.status == ModuleStatus.SUPERSEDED:
                raise PolicyViolation("a module is sliced at most once")

            child_check = session.scalars(
                select(Module.id).where(
                    Module.project_id == project_id,
                    Module.parent_id == module_id,
                )
            ).first()
            if child_check is not None:
                raise PolicyViolation("a module is sliced at most once")

            parent_view = module_view_from(module_row)

        parent_spec_text = (
            f"Module {parent_view.order_index}: {parent_view.title}\n"
            f"Description: {parent_view.description}\n"
            "Acceptance criteria:\n" + "\n".join(f"- {c}" for c in parent_view.acceptance_criteria) + "\n"
            "Allowed paths:\n" + "\n".join(f"- {p}" for p in parent_view.allowed_paths) + "\n"
            "Allowed dependencies:\n" + "\n".join(f"- {d}" for d in parent_view.allowed_dependencies) + "\n"
            f"Risk tags: {', '.join(parent_view.risk_tags)}\n"
        )
        user_prompt = (
            f"Propose a slice plan for module {parent_view.order_index}: {parent_view.title}\n"
            f"Reason for slicing: {reason}\n\n"
            f"{fence_untrusted('parent-module-spec', parent_spec_text)}\n"
        )

        resp: SlicePlan = await self.router.complete_structured(
            project_id,
            "decompose",
            [
                LLMMessage(role="system", content=SLICE_SYSTEM),
                LLMMessage(role="user", content=user_prompt),
            ],
            SlicePlan,
        )

        problems = validate_slice(parent_view, resp)
        if problems:
            repair_prompt = (
                "The proposed slice plan failed validation:\n"
                + "\n".join(f"- {p}" for p in problems)
                + "\n\nFix all problems and return a corrected SlicePlan."
            )
            repair_resp: SlicePlan = await self.router.complete_structured(
                project_id,
                "decompose",
                [
                    LLMMessage(role="system", content=SLICE_SYSTEM),
                    LLMMessage(role="user", content=user_prompt),
                    LLMMessage(
                        role="assistant",
                        content=json.dumps({"children": [c.model_dump() for c in resp.children]}),
                    ),
                    LLMMessage(role="user", content=repair_prompt),
                ],
                SlicePlan,
            )
            resp = repair_resp
            problems = validate_slice(parent_view, resp)
            if problems:
                raise ValidationFailure(
                    f"Slice plan invalid after repair: {', '.join(problems)}",
                    details={"problems": problems},
                )

        return SliceProposal(
            parent_id=module_id,
            children=tuple(resp.children),
            reasons=(reason,),
        )

    def apply(
        self,
        project_id: str,
        proposal: SliceProposal,
        *,
        actor: UserActor | None,
        auto_slice: bool,
    ) -> list[str]:
        """Apply an approved slice proposal into the project module DAG within a single transaction."""
        if not auto_slice:
            if actor is None:
                raise AuthError("apply requires an authenticated user actor unless auto_slice is True")
            require_user(actor)
        elif actor is not None:
            require_user(actor)

        if len(proposal.children) < 2:
            raise ValidationFailure("a slice proposal must contain at least 2 children")

        with self.session_factory() as session:
            with session.begin():
                parent = session.scalars(
                    select(Module).where(
                        Module.project_id == project_id,
                        Module.id == proposal.parent_id,
                    )
                ).first()
                if parent is None:
                    raise NotFoundError(
                        f"parent module {proposal.parent_id!r} not found in project {project_id!r}"
                    )
                if parent.status == ModuleStatus.SUPERSEDED or parent.parent_id is not None:
                    raise PolicyViolation("a module is sliced at most once")

                num_children = len(proposal.children)

                # Shift later modules
                later_modules = session.scalars(
                    select(Module)
                    .where(
                        Module.project_id == project_id,
                        Module.order_index > parent.order_index,
                    )
                    .order_by(Module.order_index.desc())
                ).all()
                for m in later_modules:
                    m.order_index += num_children
                session.flush()

                # Insert child modules
                child_ids: list[str] = []
                child_rows: list[Module] = []
                for idx, child_spec in enumerate(proposal.children):
                    cid = new_id()
                    child_ids.append(cid)
                    child_row = Module(
                        id=cid,
                        project_id=project_id,
                        kind=ModuleKind.SLICE,
                        parent_id=parent.id,
                        order_index=parent.order_index + 1 + idx,
                        title=child_spec.title,
                        description=child_spec.description,
                        acceptance_criteria=list(child_spec.acceptance_criteria),
                        allowed_paths=list(child_spec.allowed_paths),
                        allowed_dependencies=list(child_spec.allowed_dependencies),
                        risk_tags=list(child_spec.risk_tags),
                        status=ModuleStatus.READY,
                        code_attempts=0,
                        human_resume_budget=0,
                        manual_override=False,
                    )
                    session.add(child_row)
                    child_rows.append(child_row)
                session.flush()

                # Dependencies:
                # 1. First child depends on parent's dependencies
                parent_dep_ids = session.scalars(
                    select(ModuleDependency.depends_on_module_id).where(
                        ModuleDependency.module_id == parent.id
                    )
                ).all()
                for dep_id in parent_dep_ids:
                    session.add(
                        ModuleDependency(
                            module_id=child_rows[0].id,
                            depends_on_module_id=dep_id,
                        )
                    )

                # 2. Each later child depends on its predecessor
                for i in range(1, len(child_rows)):
                    session.add(
                        ModuleDependency(
                            module_id=child_rows[i].id,
                            depends_on_module_id=child_rows[i - 1].id,
                        )
                    )

                # 3. Modules that depended on parent now depend on the LAST child
                last_child = child_rows[-1]
                downstream_deps = session.scalars(
                    select(ModuleDependency).where(
                        ModuleDependency.depends_on_module_id == parent.id
                    )
                ).all()
                downstream_module_ids = [d.module_id for d in downstream_deps]
                for d in downstream_deps:
                    session.delete(d)
                session.flush()

                for downstream_id in downstream_module_ids:
                    session.add(
                        ModuleDependency(
                            module_id=downstream_id,
                            depends_on_module_id=last_child.id,
                        )
                    )

                # Mark parent SUPERSEDED
                parent.status = ModuleStatus.SUPERSEDED

            return child_ids
