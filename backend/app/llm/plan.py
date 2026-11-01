"""Architecture plan data models, validation, topological ordering, persistence, and lifecycle transitions."""

from __future__ import annotations

import heapq
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus
from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import new_id
from app.core.types import FrozenModel
from app.db.models_core import Module, ModuleDependency, Project
from app.memory.actor import UserActor, require_user
from app.memory.brain_store import validate_project_id

ALLOWED_RISK_TAGS: Final[frozenset[str]] = frozenset(
    {"security", "logic", "frontend", "db", "api", "infra", "docs", "maint"}
)

SECURITY_KEYWORDS: Final[tuple[str, ...]] = (
    "auth",
    "password",
    "secret",
    "token",
    "crypto",
    "encrypt",
    "session",
    "vault",
    "permission",
    "oauth",
    "jwt",
)

TESTABLE_WORDS: Final[frozenset[str]] = frozenset(
    {
        "returns",
        "raises",
        "rejects",
        "accepts",
        "stores",
        "creates",
        "deletes",
        "updates",
        "emits",
        "logs",
        "renders",
        "displays",
        "validates",
        "fails",
        "passes",
        "exits",
        "responds",
        "contains",
        "equals",
        "writes",
        "reads",
        "blocks",
        "allows",
    }
)

ALLOWED_EDIT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "title",
        "description",
        "acceptance_criteria",
        "allowed_paths",
        "allowed_dependencies",
        "depends_on",
        "risk_tags",
        "kind",
        "complexity",
    }
)


@dataclass(frozen=True, slots=True)
class ModuleView:
    """Canonical read-only module projection for downstream agent coordination."""

    id: str
    order_index: int
    title: str
    kind: ModuleKind
    description: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    allowed_dependencies: tuple[str, ...] = ()
    risk_tags: tuple[str, ...] = ()


def module_view_from(row: Module) -> ModuleView:
    """Project a database Module row into an immutable ModuleView."""
    kind_val = row.kind if isinstance(row.kind, ModuleKind) else ModuleKind(str(row.kind))
    return ModuleView(
        id=row.id,
        order_index=row.order_index,
        title=row.title,
        kind=kind_val,
        description=row.description or "",
        acceptance_criteria=tuple(row.acceptance_criteria or ()),
        allowed_paths=tuple(row.allowed_paths or ()),
        allowed_dependencies=tuple(row.allowed_dependencies or ()),
        risk_tags=tuple(row.risk_tags or ()),
    )


class PlanModule(FrozenModel):
    """Specification of an individual module within an architectural plan."""

    title: str = Field(min_length=3, max_length=300)
    description: str = Field(min_length=10, max_length=4000)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=12)
    allowed_paths: list[str] = Field(min_length=1, max_length=30)
    allowed_dependencies: list[str] = Field(default_factory=list)
    depends_on: list[int] = Field(default_factory=list)
    risk_tags: list[str] = Field(default_factory=list)
    kind: ModuleKind = ModuleKind.FEATURE
    complexity: Literal["S", "M", "L"] = "M"

    @field_validator("acceptance_criteria")
    @classmethod
    def validate_criteria(cls, v: list[str]) -> list[str]:
        for idx, crit in enumerate(v):
            if not isinstance(crit, str) or not (15 <= len(crit) <= 400):
                raise ValueError(
                    f"Acceptance criterion at index {idx} must be 15..400 characters"
                )
        return v

    @field_validator("allowed_paths")
    @classmethod
    def validate_allowed_paths(cls, v: list[str]) -> list[str]:
        for idx, path_glob in enumerate(v):
            if not isinstance(path_glob, str) or not path_glob.strip():
                raise ValueError(f"Path glob at index {idx} must not be empty")
            normalized = path_glob.replace("\\", "/")
            parts = normalized.split("/")
            if ".." in parts:
                raise ValueError(
                    f"Path glob {path_glob!r} at index {idx} contains forbidden '..'"
                )
            if path_glob.startswith(("/", "\\")):
                raise ValueError(
                    f"Path glob {path_glob!r} at index {idx} must not be absolute"
                )
            if re.match(r"^[a-zA-Z]:", path_glob):
                raise ValueError(
                    f"Path glob {path_glob!r} at index {idx} must not contain drive letters"
                )
        return v

    @field_validator("risk_tags")
    @classmethod
    def validate_risk_tags(cls, v: list[str]) -> list[str]:
        for tag in v:
            if not isinstance(tag, str) or tag != tag.lower() or tag not in ALLOWED_RISK_TAGS:
                raise ValueError(
                    f"Invalid risk tag {tag!r}. Must be lowercase and in {sorted(ALLOWED_RISK_TAGS)}"
                )
        return v


class Plan(FrozenModel):
    """Collection of modules comprising a decomposed project roadmap."""

    modules: list[PlanModule] = Field(min_length=1, max_length=60)


@dataclass(frozen=True, slots=True)
class PlanProblem:
    """Diagnostics indicating a validation issue within a plan."""

    module_index: int | None
    code: str
    message: str


def _path_overlaps(nc_path: str, c_path: str) -> bool:
    """Determine whether a non-contract path glob equals or encompasses a contract path glob."""
    if nc_path == c_path or c_path in nc_path:
        return True
    nc_clean = nc_path.rstrip("/*")
    c_clean = c_path.rstrip("/*")
    return c_clean.startswith(nc_clean) or nc_clean.startswith(c_clean)


def _find_cycle(adj: list[list[int]]) -> list[int] | None:
    """Find and return a directed cycle in an adjacency list using depth-first search."""
    n = len(adj)
    color = [0] * n  # 0 = unvisited, 1 = visiting, 2 = visited
    stack: list[tuple[int, int]] = []

    for start in range(n):
        if color[start] != 0:
            continue
        stack.append((start, 0))
        color[start] = 1

        while stack:
            u, edge_idx = stack[-1]
            if edge_idx < len(adj[u]):
                v = adj[u][edge_idx]
                stack[-1] = (u, edge_idx + 1)
                if color[v] == 1:
                    cycle: list[int] = [v]
                    for node, _ in reversed(stack):
                        cycle.append(node)
                        if node == v:
                            break
                    cycle.reverse()
                    return cycle
                if color[v] == 0:
                    color[v] = 1
                    stack.append((v, 0))
            else:
                color[u] = 2
                stack.pop()

    return None


def validate_plan(
    plan: Plan,
    *,
    known_dependencies: Collection[str],
    max_l_modules: int = 6,
) -> list[PlanProblem]:
    """Validate plan constraints and return diagnostic problems."""
    problems: list[PlanProblem] = []
    num_modules = len(plan.modules)

    # 1. NO_CONTRACT_FIRST
    if num_modules == 0 or plan.modules[0].kind != ModuleKind.CONTRACT:
        problems.append(
            PlanProblem(
                module_index=0 if num_modules > 0 else None,
                code="NO_CONTRACT_FIRST",
                message="Module 0 must be of kind 'contract'",
            )
        )

    # 2. MULTIPLE_CONTRACT_AFTER_FEATURE
    for i in range(1, num_modules):
        m = plan.modules[i]
        if m.kind == ModuleKind.CONTRACT:
            has_earlier_non_contract = any(
                plan.modules[j].kind != ModuleKind.CONTRACT for j in range(i)
            )
            if has_earlier_non_contract and (i - 1) not in m.depends_on:
                problems.append(
                    PlanProblem(
                        module_index=i,
                        code="MULTIPLE_CONTRACT_AFTER_FEATURE",
                        message=(
                            f"Contract module at index {i} follows a non-contract module "
                            f"without depending on predecessor {i - 1}"
                        ),
                    )
                )

    # 3. BAD_DEPENDENCY_INDEX
    adj: list[list[int]] = [[] for _ in range(num_modules)]
    for i, m in enumerate(plan.modules):
        for dep in m.depends_on:
            if dep < 0 or dep >= num_modules or dep == i:
                problems.append(
                    PlanProblem(
                        module_index=i,
                        code="BAD_DEPENDENCY_INDEX",
                        message=f"Invalid dependency index {dep} for module {i}",
                    )
                )
            else:
                adj[dep].append(i)

    # 4. CYCLE
    cycle = _find_cycle(adj)
    if cycle is not None:
        problems.append(
            PlanProblem(
                module_index=cycle[0],
                code="CYCLE",
                message=f"Dependency cycle detected: {cycle}",
            )
        )

    # 5. TOO_MANY_LARGE
    large_count = sum(1 for m in plan.modules if m.complexity == "L")
    if large_count > max_l_modules:
        problems.append(
            PlanProblem(
                module_index=None,
                code="TOO_MANY_LARGE",
                message=f"Count of 'L' complexity modules ({large_count}) exceeds limit {max_l_modules}",
            )
        )

    # 6. UNTESTABLE_CRITERION
    for i, m in enumerate(plan.modules):
        for crit in m.acceptance_criteria:
            words = set(re.findall(r"\b[a-z]+\b", crit.lower()))
            if not (words & TESTABLE_WORDS):
                problems.append(
                    PlanProblem(
                        module_index=i,
                        code="UNTESTABLE_CRITERION",
                        message=f"Criterion {crit!r} lacks any testable action verb",
                    )
                )

    # 7. SECURITY_UNTAGGED
    for i, m in enumerate(plan.modules):
        text = f"{m.title} {m.description}".lower()
        words = set(re.findall(r"\b[a-z0-9_-]+\b", text))
        for kw in SECURITY_KEYWORDS:
            if kw in words and "security" not in m.risk_tags:
                problems.append(
                    PlanProblem(
                        module_index=i,
                        code="SECURITY_UNTAGGED",
                        message=f"Module references security keyword {kw!r} but lacks 'security' tag",
                    )
                )
                break

    # 8. UNKNOWN_DEPENDENCY
    norm_known = {d.strip().lower().replace("_", "-") for d in known_dependencies}
    for i, m in enumerate(plan.modules):
        problems.extend(
            PlanProblem(
                module_index=i,
                code="UNKNOWN_DEPENDENCY",
                message=f"Unknown dependency: {dep_name!r}",
            )
            for dep_name in m.allowed_dependencies
            if dep_name.strip().lower().replace("_", "-") not in norm_known
        )

    # 9. PATH_OVERLAP_WITH_CONTRACT
    contract_paths: list[str] = [
        p for m in plan.modules if m.kind == ModuleKind.CONTRACT for p in m.allowed_paths
    ]
    for i, m in enumerate(plan.modules):
        if m.kind != ModuleKind.CONTRACT:
            for nc_path in m.allowed_paths:
                for c_path in contract_paths:
                    if _path_overlaps(nc_path, c_path):
                        problems.append(
                            PlanProblem(
                                module_index=i,
                                code="PATH_OVERLAP_WITH_CONTRACT",
                                message=f"Path glob {nc_path!r} overlaps with contract path {c_path!r}",
                            )
                        )
                        break

    # 10. DUPLICATE_TITLE
    seen_titles: dict[str, int] = {}
    for i, m in enumerate(plan.modules):
        clean_title = m.title.strip().lower()
        if clean_title in seen_titles:
            problems.append(
                PlanProblem(
                    module_index=i,
                    code="DUPLICATE_TITLE",
                    message=f"Duplicate module title: {m.title!r}",
                )
            )
        else:
            seen_titles[clean_title] = i

    return problems


def topological_order(plan: Plan) -> list[int]:
    """Return module indexes ordered topologically using stable Kahn algorithm."""
    n = len(plan.modules)
    in_degree = [0] * n
    adj: list[list[int]] = [[] for _ in range(n)]

    for i, m in enumerate(plan.modules):
        for dep in m.depends_on:
            if 0 <= dep < n:
                adj[dep].append(i)
                in_degree[i] += 1

    ready = [i for i in range(n) if in_degree[i] == 0]
    heapq.heapify(ready)

    order: list[int] = []
    while ready:
        curr = heapq.heappop(ready)
        order.append(curr)
        for nxt in sorted(adj[curr]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heapq.heappush(ready, nxt)

    if len(order) < n:
        raise ValidationFailure("Dependency cycle detected in plan")

    return order


def persist_plan(
    session_factory: sessionmaker[Session], project_id: str, plan: Plan
) -> list[str]:
    """Persist plan modules and dependencies, replacing any prior proposed plan."""
    valid_id = validate_project_id(project_id)
    top_order = topological_order(plan)

    with session_factory() as session:
        proj = session.get(Project, valid_id)
        if proj is None:
            raise NotFoundError(
                f"Project {valid_id!r} not found", details={"project_id": valid_id}
            )

        # 1. Clean up existing PENDING modules from an earlier proposal
        stmt = select(Module).where(
            Module.project_id == valid_id,
            Module.status == ModuleStatus.PENDING,
        )
        pending_modules = session.scalars(stmt).all()
        pending_ids = [m.id for m in pending_modules]

        if pending_ids:
            session.execute(
                delete(ModuleDependency).where(
                    (ModuleDependency.module_id.in_(pending_ids))
                    | (ModuleDependency.depends_on_module_id.in_(pending_ids))
                )
            )
            session.execute(
                delete(Module).where(Module.id.in_(pending_ids))
            )
            session.flush()

        # 2. Insert new modules in plan order
        idx_to_id: dict[int, str] = {}
        ordered_module_ids: list[str] = []

        for idx, pm in enumerate(plan.modules):
            m_id = new_id()
            idx_to_id[idx] = m_id
            ordered_module_ids.append(m_id)
            order_idx = top_order.index(idx) + 1

            new_mod = Module(
                id=m_id,
                project_id=valid_id,
                kind=pm.kind,
                order_index=order_idx,
                title=pm.title,
                description=pm.description,
                acceptance_criteria=list(pm.acceptance_criteria),
                allowed_paths=list(pm.allowed_paths),
                allowed_dependencies=list(pm.allowed_dependencies),
                risk_tags=list(pm.risk_tags),
                status=ModuleStatus.PENDING,
            )
            session.add(new_mod)

        session.flush()

        # 3. Insert dependency rows
        for idx, pm in enumerate(plan.modules):
            for dep_idx in pm.depends_on:
                if dep_idx in idx_to_id:
                    session.add(
                        ModuleDependency(
                            module_id=idx_to_id[idx],
                            depends_on_module_id=idx_to_id[dep_idx],
                        )
                    )

        # 4. Update project settings
        s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
        s_json["plan"] = {
            "state": "proposed",
            "module_ids": ordered_module_ids,
        }
        proj.settings_json = s_json
        session.commit()

        return ordered_module_ids


def approve_plan(
    session_factory: sessionmaker[Session], project_id: str, *, actor: UserActor
) -> int:
    """Approve a proposed plan, transitioning modules with no unmet dependencies to READY."""
    require_user(actor)
    valid_id = validate_project_id(project_id)

    with session_factory() as session:
        proj = session.get(Project, valid_id)
        if proj is None:
            raise NotFoundError(
                f"Project {valid_id!r} not found", details={"project_id": valid_id}
            )

        s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
        plan_cfg = s_json.get("plan", {}) if isinstance(s_json, dict) else {}
        state = plan_cfg.get("state")
        if state != "proposed":
            raise ValidationFailure(
                f"Plan must be in 'proposed' state to approve, got {state!r}"
            )

        # Refuse if any unresolved error-severity problems exist
        problems = plan_cfg.get("problems", [])
        if isinstance(problems, list):
            for p in problems:
                if isinstance(p, dict):
                    sev = str(p.get("severity", "")).lower()
                    code = str(p.get("code", ""))
                    if sev == "error" or (not sev and code != "MULTIPLE_CONTRACT_AFTER_FEATURE"):
                        raise ValidationFailure(
                            f"Cannot approve plan with unresolved error-level problem: {code or p}",
                            details={"problem": p},
                        )

        # Query all modules and dependencies for the project
        all_mods = session.scalars(select(Module).where(Module.project_id == valid_id)).all()
        mod_map = {m.id: m for m in all_mods}

        all_deps = session.scalars(
            select(ModuleDependency)
            .join(Module, Module.id == ModuleDependency.module_id)
            .where(Module.project_id == valid_id)
        ).all()

        prereqs_by_module: dict[str, list[str]] = {m.id: [] for m in all_mods}
        for dep in all_deps:
            if dep.module_id in prereqs_by_module:
                prereqs_by_module[dep.module_id].append(dep.depends_on_module_id)

        ready_count = 0
        for m in all_mods:
            if m.status == ModuleStatus.PENDING:
                prereqs = prereqs_by_module.get(m.id, [])
                unmet = [
                    pid
                    for pid in prereqs
                    if pid not in mod_map or mod_map[pid].status != ModuleStatus.PASSED
                ]
                if not unmet:
                    m.status = ModuleStatus.READY
                    ready_count += 1

        new_s_json = dict(s_json)
        new_plan_cfg = dict(plan_cfg)
        new_plan_cfg["state"] = "approved"
        new_s_json["plan"] = new_plan_cfg
        proj.settings_json = new_s_json
        session.commit()

        return ready_count


def edit_module(
    session_factory: sessionmaker[Session],
    module_id: str,
    patch: Mapping[str, object],
    *,
    actor: UserActor,
) -> None:
    """Update fields on a PENDING or HALTED module after PlanModule validation."""
    require_user(actor)

    for field_name in patch:
        if field_name not in ALLOWED_EDIT_FIELDS:
            raise ValidationFailure(
                f"Unknown field in module edit patch: {field_name!r}",
                details={"field": field_name},
            )

    with session_factory() as session:
        mod = session.get(Module, module_id)
        if mod is None:
            raise NotFoundError(
                f"Module {module_id!r} not found", details={"module_id": module_id}
            )

        if mod.status not in (ModuleStatus.PENDING, ModuleStatus.HALTED):
            raise ValidationFailure(
                f"Cannot edit module in status {mod.status!r}; only PENDING or HALTED allowed",
                details={"module_id": module_id, "status": mod.status},
            )

        merged: dict[str, Any] = {
            "title": mod.title,
            "description": mod.description,
            "acceptance_criteria": list(mod.acceptance_criteria or []),
            "allowed_paths": list(mod.allowed_paths or []),
            "allowed_dependencies": list(mod.allowed_dependencies or []),
            "depends_on": [],
            "risk_tags": list(mod.risk_tags or []),
            "kind": mod.kind,
            "complexity": "M",
        }
        merged.update(patch)

        try:
            validated = PlanModule.model_validate(merged)
        except Exception as exc:
            raise ValidationFailure(
                f"Invalid module edit: {exc}", details={"error": str(exc)}
            ) from exc

        if "title" in patch:
            mod.title = validated.title
        if "description" in patch:
            mod.description = validated.description
        if "acceptance_criteria" in patch:
            mod.acceptance_criteria = list(validated.acceptance_criteria)
        if "allowed_paths" in patch:
            mod.allowed_paths = list(validated.allowed_paths)
        if "allowed_dependencies" in patch:
            mod.allowed_dependencies = list(validated.allowed_dependencies)
        if "risk_tags" in patch:
            mod.risk_tags = list(validated.risk_tags)
        if "kind" in patch:
            mod.kind = validated.kind

        session.commit()
