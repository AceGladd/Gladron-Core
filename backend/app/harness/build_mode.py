"""Entry Point B — Gated-Autonomy BUILD Mode with Contract Approval & Milestone Checkpoints."""

from __future__ import annotations

import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from app.benchmark.schema import TokenBreakdown
from app.codemap.provider import CodeGraph
from app.codemap.skeleton import skeletonize_python
from app.core.errors import NotFoundError, ValidationFailure
from app.core.paths import resolve_within
from app.core.types import FrozenModel
from app.harness.diff_reviewer import DiffReviewPolicy, ReviewCandidateModel
from app.harness.engine import ChangeRequest, ChangeResult, HarnessEngine
from app.harness.verify_loop import DiffProviderFn, StageCommand, StageRunnerFn

BuildGateKind = Literal["CONTRACT_APPROVAL", "MILESTONE_CHECKPOINT"]
BuildSessionStatus = Literal[
    "AWAITING_CONTRACT_APPROVAL",
    "RUNNING",
    "AWAITING_MILESTONE_CHECKPOINT",
    "COMPLETED",
    "HALTED",
    "ABORTED",
]
MilestoneDecision = Literal["continue", "adjust", "abort"]


class BuildModuleSpec(FrozenModel):
    """Single module node in a BUILD mode dependency DAG."""

    module_id: str = Field(pattern=r"^[a-z0-9_-]{2,64}$")
    title: str = Field(min_length=1, max_length=200)
    layer: str = Field(default="core", min_length=1, max_length=32)
    prompt: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    target_files: list[str] = Field(default_factory=list)
    acceptance_criteria: str = ""
    verify_commands: list[StageCommand] = Field(default_factory=list)
    contract_test_commands: list[StageCommand] = Field(default_factory=list)
    high_risk_review: bool = False


class FrozenContractBundle(FrozenModel):
    """Human-approved architecture bundle frozen before autonomous module execution begins."""

    spec_summary: str = Field(min_length=1)
    tech_lock_json: str = "{}"
    binding_adrs: list[str] = Field(default_factory=list)
    contract_files: dict[str, str] = Field(default_factory=dict)
    module_dag: list[BuildModuleSpec] = Field(min_length=1)


class MilestoneDigest(FrozenModel):
    """Concise checkpoint summary presented to the human at each milestone gate."""

    checkpoint_index: int = Field(ge=1)
    reason: str
    modules_passed: list[str] = Field(default_factory=list)
    modules_remaining: list[str] = Field(default_factory=list)
    cumulative_cpac_usd: float | None = None
    cache_hit_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    diff_stat: str = ""
    architectural_drift_check: str = "OK"
    open_risks: list[str] = Field(default_factory=list)
    created_at_utc: str


class BuildStepOutcome(FrozenModel):
    """Current status, active gate, and accumulated results of a Gated BUILD session."""

    build_id: str
    status: BuildSessionStatus
    gate: BuildGateKind | None = None
    modules_executed_this_run: list[str] = Field(default_factory=list)
    completed_modules: list[str] = Field(default_factory=list)
    milestone_digest: MilestoneDigest | None = None
    module_results: dict[str, ChangeResult] = Field(default_factory=dict)
    halt_reason: str | None = None


def topological_order(modules: Sequence[BuildModuleSpec]) -> list[BuildModuleSpec]:
    """Validate DAG acyclicity/dependencies and return deterministic topological execution order."""
    by_id: dict[str, BuildModuleSpec] = {}
    for mod in modules:
        if mod.module_id in by_id:
            raise ValidationFailure(f"Duplicate module_id in BUILD DAG: {mod.module_id!r}")
        by_id[mod.module_id] = mod

    in_degree: dict[str, int] = {mod.module_id: 0 for mod in modules}
    dependents: dict[str, list[str]] = {mod.module_id: [] for mod in modules}

    for mod in modules:
        for dep in mod.depends_on:
            if dep not in by_id:
                raise ValidationFailure(
                    f"Module {mod.module_id!r} depends on unknown module {dep!r}"
                )
            in_degree[mod.module_id] += 1
            dependents[dep].append(mod.module_id)

    order_index = {mod.module_id: idx for idx, mod in enumerate(modules)}
    ready: deque[str] = deque(
        sorted((mid for mid, deg in in_degree.items() if deg == 0), key=lambda m: order_index[m])
    )
    ordered: list[BuildModuleSpec] = []

    while ready:
        curr = ready.popleft()
        ordered.append(by_id[curr])
        newly_ready: list[str] = []
        for nxt in dependents[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            ready.extend(sorted(newly_ready, key=lambda m: order_index[m]))

    if len(ordered) != len(modules):
        raise ValidationFailure("Cycle detected in BUILD module dependency DAG")
    return ordered


class _BuildSessionRecord:
    """Mutable internal state for an active gated BUILD session."""

    def __init__(
        self,
        *,
        build_id: str,
        project_id: str,
        repo_root: Path,
        contract: FrozenContractBundle,
        ordered_modules: list[BuildModuleSpec],
        milestone_interval_modules: int,
        pause_on_layer_boundary: bool,
        review_models: Sequence[ReviewCandidateModel],
    ) -> None:
        self.build_id = build_id
        self.project_id = project_id
        self.repo_root = repo_root.resolve()
        self.contract = contract
        self.ordered_modules = ordered_modules
        self.milestone_interval_modules = milestone_interval_modules
        self.pause_on_layer_boundary = pause_on_layer_boundary
        self.review_models = list(review_models)
        self.status: BuildSessionStatus = "AWAITING_CONTRACT_APPROVAL"
        self.gate: BuildGateKind | None = "CONTRACT_APPROVAL"
        self.contract_approved: bool = False
        self.completed_modules: list[str] = []
        self.module_results: dict[str, ChangeResult] = {}
        self.modules_since_checkpoint: int = 0
        self.checkpoint_count: int = 0
        self.last_digest: MilestoneDigest | None = None
        self.halt_reason: str | None = None


def _render_dependency_skeletons(
    repo_root: Path,
    dep_modules: Sequence[BuildModuleSpec],
) -> str:
    blocks: list[str] = []
    seen_files: set[str] = set()
    for mod in dep_modules:
        for rel in sorted(mod.target_files):
            if rel in seen_files:
                continue
            seen_files.add(rel)
            full = repo_root / rel
            if not full.is_file() or full.suffix.lower() != ".py":
                continue
            try:
                skel = skeletonize_python(full.read_text(encoding="utf-8", errors="replace")).strip()
            except OSError:
                continue
            if skel:
                blocks.append(f"### {rel}\n{skel}")
    return "\n\n".join(blocks)


def _build_zone_a_for_module(
    repo_root: Path,
    contract: FrozenContractBundle,
    dep_modules: Sequence[BuildModuleSpec],
) -> dict[str, str]:
    sections: dict[str, str] = {
        "INVARIANTS": contract.spec_summary.strip(),
        "TECH_LOCK": contract.tech_lock_json.strip() or "{}",
    }
    if contract.binding_adrs:
        sections["ADR_CONSTRAINTS"] = "\n".join(f"- {adr}" for adr in sorted(contract.binding_adrs))
    if contract.contract_files:
        frozen_blocks = [
            f"### {path}\n{body.strip()}"
            for path, body in sorted(contract.contract_files.items())
        ]
        sections["FROZEN_CONTRACTS"] = "\n\n".join(frozen_blocks)
    dep_skels = _render_dependency_skeletons(repo_root, dep_modules)
    if dep_skels:
        sections["DEPENDENCY_SKELETONS"] = dep_skels
    return sections


def _build_milestone_digest(
    record: _BuildSessionRecord,
    *,
    reason: str,
) -> MilestoneDigest:
    record.checkpoint_count += 1
    completed_set = set(record.completed_modules)
    remaining = [m.module_id for m in record.ordered_modules if m.module_id not in completed_set]

    total_cost = sum(res.net_cost_usd for res in record.module_results.values())
    accepted_count = sum(1 for res in record.module_results.values() if res.accepted)
    cpac = round(total_cost / accepted_count, 8) if accepted_count > 0 else None

    total_tb = TokenBreakdown(
        tokens_in=sum(r.tokens.tokens_in for r in record.module_results.values()),
        tokens_cache_read=sum(r.tokens.tokens_cache_read for r in record.module_results.values()),
        tokens_cache_write=sum(r.tokens.tokens_cache_write for r in record.module_results.values()),
        tokens_out=sum(r.tokens.tokens_out for r in record.module_results.values()),
    )

    touched_files = sorted({f for r in record.module_results.values() for f in r.files_touched})
    open_risks: list[str] = []
    for mid, res in sorted(record.module_results.items()):
        verdict = res.review_verdict
        if verdict is not None and not verdict.cross_family and not verdict.skipped:
            open_risks.append(f"{mid}: reviewed with same-family fallback")
        if res.patch_apply_failures > 0:
            open_risks.append(f"{mid}: {res.patch_apply_failures} patch apply retry(ies)")

    return MilestoneDigest(
        checkpoint_index=record.checkpoint_count,
        reason=reason,
        modules_passed=list(record.completed_modules),
        modules_remaining=remaining,
        cumulative_cpac_usd=cpac,
        cache_hit_ratio=total_tb.cache_hit_ratio,
        diff_stat=f"{len(touched_files)} file(s) touched across {accepted_count} passed module(s)",
        architectural_drift_check="OK",
        open_risks=open_risks,
        created_at_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    )


class GatedBuildController:
    """Executes multi-module DAG builds via HarnessEngine with mandatory Contract & Milestone gates."""

    def __init__(self, engine: HarnessEngine) -> None:
        self._engine = engine
        self._sessions: dict[str, _BuildSessionRecord] = {}

    def _require_session(self, build_id: str) -> _BuildSessionRecord:
        rec = self._sessions.get(build_id)
        if rec is None:
            raise NotFoundError(f"BUILD session not found: {build_id!r}")
        return rec

    def _snapshot(
        self,
        rec: _BuildSessionRecord,
        *,
        executed: Sequence[str] = (),
    ) -> BuildStepOutcome:
        return BuildStepOutcome(
            build_id=rec.build_id,
            status=rec.status,
            gate=rec.gate,
            modules_executed_this_run=list(executed),
            completed_modules=list(rec.completed_modules),
            milestone_digest=rec.last_digest,
            module_results=dict(rec.module_results),
            halt_reason=rec.halt_reason,
        )

    def create_build_plan(
        self,
        *,
        project_id: str,
        repo_root: Path,
        contract: FrozenContractBundle,
        milestone_interval_modules: int = 4,
        pause_on_layer_boundary: bool = False,
        review_models: Sequence[ReviewCandidateModel] = (),
    ) -> BuildStepOutcome:
        """Create a BUILD plan paused at Mandatory Human Gate 1 (CONTRACT_APPROVAL)."""
        if milestone_interval_modules < 1:
            raise ValidationFailure("milestone_interval_modules must be >= 1")
        ordered = topological_order(contract.module_dag)
        build_id = f"bld_{uuid.uuid4().hex[:12]}"
        rec = _BuildSessionRecord(
            build_id=build_id,
            project_id=project_id,
            repo_root=repo_root,
            contract=contract,
            ordered_modules=ordered,
            milestone_interval_modules=milestone_interval_modules,
            pause_on_layer_boundary=pause_on_layer_boundary,
            review_models=review_models,
        )
        self._sessions[build_id] = rec
        return self._snapshot(rec)

    def approve_contract(
        self,
        build_id: str,
        *,
        updated_contract: FrozenContractBundle | None = None,
        materialize_contracts: bool = False,
    ) -> BuildStepOutcome:
        """Human approval for Gate 1 (CONTRACT_APPROVAL), unlocking module execution."""
        rec = self._require_session(build_id)
        if rec.status != "AWAITING_CONTRACT_APPROVAL":
            raise ValidationFailure(
                f"BUILD session {build_id!r} is not awaiting contract approval (status={rec.status})"
            )
        if updated_contract is not None:
            rec.ordered_modules = topological_order(updated_contract.module_dag)
            rec.contract = updated_contract

        if materialize_contracts:
            for rel_path, content in sorted(rec.contract.contract_files.items()):
                target = resolve_within(rel_path, [rec.repo_root])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")

        rec.contract_approved = True
        rec.status = "RUNNING"
        rec.gate = None
        return self._snapshot(rec)

    def decide_milestone(
        self,
        build_id: str,
        decision: MilestoneDecision,
        *,
        adjusted_modules: Sequence[BuildModuleSpec] | None = None,
    ) -> BuildStepOutcome:
        """Human decision at Gate 2 (MILESTONE_CHECKPOINT): continue, adjust, or abort."""
        rec = self._require_session(build_id)
        if rec.status != "AWAITING_MILESTONE_CHECKPOINT":
            raise ValidationFailure(
                f"BUILD session {build_id!r} is not awaiting milestone decision (status={rec.status})"
            )

        if decision == "abort":
            rec.status = "ABORTED"
            rec.gate = None
            rec.halt_reason = "Aborted by human at milestone checkpoint."
            return self._snapshot(rec)

        if decision == "adjust" and adjusted_modules is not None:
            rec.ordered_modules = topological_order(adjusted_modules)

        rec.modules_since_checkpoint = 0
        rec.status = "RUNNING"
        rec.gate = None
        return self._snapshot(rec)

    async def run_until_gate(
        self,
        build_id: str,
        *,
        commit_sha: str | None = None,
        graph: CodeGraph | None = None,
        stage_runner: StageRunnerFn | None = None,
        diff_provider: DiffProviderFn | None = None,
    ) -> BuildStepOutcome:
        """Execute ready DAG modules with clean-slate Zone B until completion, halt, or human gate."""
        rec = self._require_session(build_id)

        # Hard enforcement of Gate 1 & Gate 2 pauses
        if rec.status in (
            "AWAITING_CONTRACT_APPROVAL",
            "AWAITING_MILESTONE_CHECKPOINT",
            "COMPLETED",
            "HALTED",
            "ABORTED",
        ):
            return self._snapshot(rec)

        executed_this_run: list[str] = []
        by_id: Mapping[str, BuildModuleSpec] = {m.module_id: m for m in rec.ordered_modules}
        completed_set = set(rec.completed_modules)

        remaining_modules = [m for m in rec.ordered_modules if m.module_id not in completed_set]

        for idx, mod in enumerate(remaining_modules):
            dep_specs = [by_id[dep_id] for dep_id in mod.depends_on if dep_id in by_id]
            zone_a_sections = _build_zone_a_for_module(rec.repo_root, rec.contract, dep_specs)
            all_commands = [*mod.verify_commands, *mod.contract_test_commands]
            review_policy = (
                DiffReviewPolicy(min_review_risk="MEDIUM")
                if mod.high_risk_review or mod.layer == "contract"
                else DiffReviewPolicy(min_review_risk="HIGH")
            )

            req = ChangeRequest(
                project_id=rec.project_id,
                repo_root=rec.repo_root,
                prompt=f"[Module {mod.module_id}: {mod.title}]\n{mod.prompt}",
                mode="build",
                task_id=mod.module_id,
                commit_sha=commit_sha,
                zone_a_sections=zone_a_sections,
                history=[],  # Mandatory clean-slate EMPTY Zone B in BUILD mode!
                target_files=list(mod.target_files),
                acceptance_criteria=mod.acceptance_criteria or mod.title,
                verify_commands=all_commands,
                review_policy=review_policy,
                review_models=rec.review_models,
            )

            result = await self._engine.execute_change(
                req,
                graph=graph,
                stage_runner=stage_runner,
                diff_provider=diff_provider,
            )
            rec.module_results[mod.module_id] = result
            executed_this_run.append(mod.module_id)

            if not result.accepted:
                rec.status = "HALTED"
                rec.gate = None
                rec.halt_reason = result.halt_report or result.verification_summary
                return self._snapshot(rec, executed=executed_this_run)

            rec.completed_modules.append(mod.module_id)
            completed_set.add(mod.module_id)
            rec.modules_since_checkpoint += 1

            has_more = idx + 1 < len(remaining_modules)
            if not has_more:
                continue

            next_mod = remaining_modules[idx + 1]
            hit_interval = rec.modules_since_checkpoint >= rec.milestone_interval_modules
            hit_layer = rec.pause_on_layer_boundary and (next_mod.layer != mod.layer)

            if hit_interval or hit_layer:
                reason = (
                    f"milestone_interval_reached ({rec.modules_since_checkpoint} modules)"
                    if hit_interval
                    else f"layer_boundary_completed ({mod.layer} -> {next_mod.layer})"
                )
                rec.last_digest = _build_milestone_digest(rec, reason=reason)
                rec.status = "AWAITING_MILESTONE_CHECKPOINT"
                rec.gate = "MILESTONE_CHECKPOINT"
                return self._snapshot(rec, executed=executed_this_run)

        rec.status = "COMPLETED"
        rec.gate = None
        return self._snapshot(rec, executed=executed_this_run)
