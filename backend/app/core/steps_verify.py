"""Verification phase orchestration, outcome decisions, and pass handling.

This module evaluates attempt verification results, calculates tamper streaks,
executes branch merging, updates file ownership, coordinates G2R restoration,
triggers contract freezes, generates ADR drafts, promotes red-team tests,
and determines next-step run loop transitions.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from app.core.enums import ModuleKind, ModuleStatus, Severity
from app.core.errors import ExecError, PolicyViolation
from app.core.event_schema import DecisionRequired, ModuleStatusChanged, emit
from app.core.ladder import policy_halt, tamper_streak
from app.core.ports import BranchInfo, RunServices
from app.core.types import FrozenModel
from app.db import models_core
from app.git.repo import GitError
from app.notify.base import build_notification
from app.pipeline.gates.g6r_redteam import RedTeamTest
from app.pipeline.report import GateOutcome, VerificationOutcome
from app.pipeline.verifier import VerifyRequest

logger = logging.getLogger(__name__)

__all__ = [
    "PassResult",
    "VerifyDecision",
    "handle_pass",
    "run_verification",
]


@dataclass(frozen=True, slots=True)
class VerifyDecision:
    """Decision reached after evaluating verification outputs and attempt policies."""

    kind: Literal["passed", "failed", "policy_halt", "empty_commit", "decision_needed"]
    outcome: VerificationOutcome | None = None
    tamper_streak: int = 0
    message: str = ""


@dataclass(frozen=True, slots=True)
class PassResult:
    """Result of successfully processing a passed verification attempt."""

    new_base_head: str
    dirty_cleared: tuple[str, ...]
    contract_version: int | None
    adr_key: str | None
    next_step: Literal["next_module", "await_approval", "final_regression"]
    notification_sent: bool


def _emit_event(
    services: RunServices,
    project_id: str,
    model: FrozenModel,
) -> None:
    """Helper to append an event to the transactional event log and publish it."""
    try:
        with services.session_factory() as session:
            record = emit(
                services.event_log,
                session,
                project_id=project_id,
                model=model,
            )
            session.commit()
            if hasattr(services.event_log, "publish"):
                services.event_log.publish(record)
    except Exception as exc:
        logger.warning(
            "Failed to emit event %s for project %s: %s",
            type(model).__name__,
            project_id,
            exc,
        )


def _get_gate_outcome(outcome: VerificationOutcome, gate_name: str) -> GateOutcome | None:
    """Retrieve GateOutcome by gate name from outcome.gate_results tuple or dict."""
    results: object = getattr(outcome, "gate_results", ())
    if isinstance(results, Mapping):
        res = results.get(gate_name)
        return res if isinstance(res, GateOutcome) else None

    if isinstance(results, Iterable) and not isinstance(results, (str, bytes)):
        for gr in results:
            if isinstance(gr, GateOutcome):
                val = gr.gate.value if hasattr(gr.gate, "value") else str(gr.gate)
                if val == gate_name:
                    return gr
    return None


async def run_verification(
    services: RunServices,
    project_id: str,
    module_id: str,
    attempt_id: str,
    *,
    commit_sha: str | None,
    branch: BranchInfo,
) -> VerifyDecision:
    """Verify attempt commit through verification pipeline gates and enforce tamper rules."""
    with services.session_factory() as session:
        att = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.id == attempt_id)
            .first()
        )
        if att is None:
            return VerifyDecision(
                kind="failed",
                outcome=None,
                tamper_streak=0,
                message=f"Attempt {attempt_id} not found",
            )
        attempt_number = att.number
        ladder_level = att.ladder_level

        # Baseline SHA calculation
        baseline_sha = branch.base_sha
        is_restart = (ladder_level == 4)
        if attempt_number > 1 and not is_restart:
            prev_att = (
                session.query(models_core.Attempt)
                .filter(
                    models_core.Attempt.module_id == module_id,
                    models_core.Attempt.number < attempt_number,
                    models_core.Attempt.commit_sha.isnot(None),
                )
                .order_by(models_core.Attempt.number.desc())
                .first()
            )
            if prev_att and prev_att.commit_sha:
                baseline_sha = prev_att.commit_sha

    # 1. Empty commit check
    if commit_sha is None or commit_sha == baseline_sha:
        return VerifyDecision(
            kind="empty_commit",
            outcome=None,
            tamper_streak=0,
            message="no new commit produced by worker",
        )

    # 2. Record commit SHA and run verifier
    with services.session_factory() as session:
        a = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.id == attempt_id)
            .first()
        )
        if a is not None:
            a.commit_sha = commit_sha
            session.commit()

    request = VerifyRequest(
        project_id=project_id,
        module_id=module_id,
        attempt_id=attempt_id,
        attempt=attempt_number,
        commit_sha=commit_sha,
        base_ref=branch.checkpoint_tag or branch.base_sha,
        repo_path=branch.worktree,
    )

    try:
        outcome = await services.verifier.verify(request)
    except ExecError as exc:
        fc = str(exc.details.get("failure_class", "")).upper()
        if fc == "INFRA":
            return VerifyDecision(
                kind="decision_needed",
                outcome=None,
                tamper_streak=0,
                message=exc.message or "Infrastructure error during verification",
            )
        raise

    # 3. Tamper streak evaluation across attempts
    with services.session_factory() as session:
        prev_attempts = (
            session.query(models_core.Attempt)
            .filter(
                models_core.Attempt.module_id == module_id,
                models_core.Attempt.number < attempt_number,
            )
            .order_by(models_core.Attempt.number.asc())
            .all()
        )
        per_attempt_rule_ids: list[set[str]] = []
        for prev in prev_attempts:
            gate_res = (
                session.query(models_core.GateResult)
                .filter(models_core.GateResult.attempt_id == prev.id)
                .all()
            )
            rules: set[str] = set()
            for gr in gate_res:
                if gr.findings_json:
                    for f in gr.findings_json:
                        if isinstance(f, dict) and "rule_id" in f:
                            rules.add(str(f["rule_id"]))
                        elif isinstance(f, str):
                            rules.add(f)
            per_attempt_rule_ids.append(rules)

    current_rules: set[str] = {
        getattr(f, "rule_id", str(f))
        for f in (outcome.findings or ())
    }
    per_attempt_rule_ids.append(current_rules)

    streak = tamper_streak(per_attempt_rule_ids)
    if policy_halt(streak):
        return VerifyDecision(
            kind="policy_halt",
            outcome=outcome,
            tamper_streak=streak,
            message=f"Tamper policy violation streak ({streak}) exceeded threshold",
        )

    # 4. Pass / Fail outcome
    if outcome.passed:
        return VerifyDecision(
            kind="passed",
            outcome=outcome,
            tamper_streak=streak,
            message="verification passed",
        )

    return VerifyDecision(
        kind="failed",
        outcome=outcome,
        tamper_streak=streak,
        message="verification failed",
    )


async def handle_pass(
    services: RunServices,
    project_id: str,
    module_id: str,
    attempt_id: str,
    outcome: VerificationOutcome,
    branch: BranchInfo,
    *,
    session_auto_pilot_runs: int,
    override_unacknowledged: bool,
) -> PassResult:
    """Execute post-verification pass pipeline in exact documented order."""
    # 1. Mark attempt passed and finished
    finished_at = services.clock()
    with services.session_factory() as session:
        att = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.id == attempt_id)
            .first()
        )
        if att is not None:
            att.passed = True
            att.finished_at = finished_at
            att.failure_fingerprint = ""
            session.commit()

        mod = (
            session.query(models_core.Module)
            .filter(models_core.Module.id == module_id)
            .first()
        )
        order_index = mod.order_index if mod else 1
        title = mod.title if mod else "Module"
        kind = mod.kind if mod else ModuleKind.FEATURE

    # 2. Git merge with diverged base guard
    settings = services.settings_for(project_id)
    raw_strategy = getattr(settings, "merge_strategy", "ff-only")
    strategy: Literal["ff-only", "squash"] = "squash" if raw_strategy == "squash" else "ff-only"
    merge_message = f"[GLADRON-MOD-{order_index}] {title}"

    try:
        merged = services.git.merge(
            project_id,
            module_id,
            strategy=strategy,
            message=merge_message,
        )
    except (PolicyViolation, GitError) as exc:
        _emit_event(
            services,
            project_id,
            DecisionRequired(
                kind="merge",
                ref_id=module_id,
                summary=f"base branch diverged; resolve manually: {exc}",
            ),
        )
        raise ExecError(
            "base branch diverged; resolve manually",
            details={"failure_class": "DECISION"},
        ) from exc

    # 3. Tag passed commit and update Module status to PASSED
    services.git.tag_passed(project_id, module_id, merged)
    with services.session_factory() as session:
        m = (
            session.query(models_core.Module)
            .filter(models_core.Module.id == module_id)
            .first()
        )
        if m is not None:
            m.status = ModuleStatus.PASSED
            m.passed_ref = merged
            session.commit()

    # 4. Ownership: replace module files with changed paths
    changed = services.git.changed_files(project_id, branch.base_sha, merged)
    with services.session_factory() as session:
        session.query(models_core.ModuleFile).filter(
            models_core.ModuleFile.module_id == module_id
        ).delete()
        for p in changed:
            session.add(
                models_core.ModuleFile(
                    module_id=module_id,
                    path=p,
                    last_commit=merged,
                )
            )
        session.commit()

    # 5. G2R Bookkeeping
    dirty_cleared: list[str] = []
    g2r = _get_gate_outcome(outcome, "G2R")
    if g2r and isinstance(getattr(g2r, "data", None), Mapping):
        restored_raw = g2r.data.get("restored_modules", [])
        restored: list[str] = (
            [str(x) for x in restored_raw]
            if isinstance(restored_raw, Iterable) and not isinstance(restored_raw, (str, bytes))
            else []
        )
        dirty_raw = g2r.data.get("dirty_modules", [])
        dirty: list[str] = (
            [str(x) for x in dirty_raw]
            if isinstance(dirty_raw, Iterable) and not isinstance(dirty_raw, (str, bytes))
            else []
        )
        with services.session_factory() as session:
            for r_id in restored:
                rmod = (
                    session.query(models_core.Module)
                    .filter(models_core.Module.id == r_id)
                    .first()
                )
                if rmod is not None:
                    rmod.status = ModuleStatus.PASSED
                    dirty_cleared.append(r_id)
            for d_id in dirty:
                if d_id not in restored:
                    dmod = (
                        session.query(models_core.Module)
                        .filter(models_core.Module.id == d_id)
                        .first()
                    )
                    if dmod is not None:
                        dmod.status = ModuleStatus.DIRTY
            session.commit()

    # 6. Freeze contract if module kind is contract
    contract_version: int | None = None
    if kind == ModuleKind.CONTRACT:
        new_version = services.memory.freeze_contract(project_id, module_id, branch.worktree)
        with services.session_factory() as session:
            proj_record = (
                session.query(models_core.Project)
                .filter(models_core.Project.id == project_id)
                .first()
            )
            if proj_record is not None:
                proj_record.contract_version = new_version
                session.commit()
        contract_version = new_version

    # 7. Refresh code maps after merge
    try:
        await services.maps.refresh_after_merge(project_id, new_head=merged)
    except Exception as exc:
        logger.warning("Failed to refresh maps after merge for %s: %s", project_id, exc)

    # 8. Create ADR draft
    diff_stat = f"{len(changed)} files changed: " + ", ".join(changed[:5])
    advisory_findings = [
        getattr(f, "message", str(f))
        for f in (outcome.findings or ())
        if getattr(f, "severity", None) in (Severity.INFO, Severity.LOW, Severity.MEDIUM)
    ]
    findings_summary = advisory_findings[:10]

    g0 = _get_gate_outcome(outcome, "G0")
    g0_data = g0.data if (g0 and isinstance(getattr(g0, "data", None), Mapping)) else {}
    dep_diff = g0_data.get("dependency_diff")
    dep_added = dep_diff.get("added", []) if isinstance(dep_diff, Mapping) else []
    new_dependencies = (
        [
            str(d["name"]) if isinstance(d, Mapping) and "name" in d else str(d)
            for d in dep_added
        ]
        if isinstance(dep_added, Iterable) and not isinstance(dep_added, (str, bytes))
        else []
    )

    adr_key: str | None = None
    try:
        adr_key = services.memory.create_adr_draft(
            project_id,
            module_id,
            diff_stat=diff_stat,
            findings_summary=findings_summary,
            new_dependencies=new_dependencies,
        )
    except Exception as exc:
        logger.warning("Failed to create ADR draft for %s: %s", module_id, exc)

    # 9. Promote passed red-team tests
    g6r = _get_gate_outcome(outcome, "G6R")
    if g6r and isinstance(getattr(g6r, "data", None), Mapping):
        promotable_raw = g6r.data.get("promotable", [])
        if isinstance(promotable_raw, Iterable) and not isinstance(promotable_raw, (str, bytes)):
            promotable: list[RedTeamTest] = []
            for item in promotable_raw:
                if isinstance(item, RedTeamTest):
                    promotable.append(item)
                elif isinstance(item, Mapping):
                    try:
                        promotable.append(RedTeamTest.model_validate(item))
                    except Exception as parse_exc:
                        logger.warning("Invalid red team test spec: %s", parse_exc)
            if promotable:
                try:
                    services.memory.promote_red_team(project_id, module_id, promotable)
                except Exception as exc:
                    logger.warning("Failed to promote red team tests for %s: %s", module_id, exc)

    # 10. Memory module end and telemetry finalization
    services.memory.on_module_end(project_id, module_id)
    with services.session_factory() as session:
        attempts_count = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == module_id)
            .count()
        )
    services.memory.finalize_telemetry(
        project_id,
        module_id,
        passed=True,
        attempts_to_pass=attempts_count,
    )

    # 11. User notification and event emission
    notification_sent = False
    try:
        notif = build_notification(
            "module_passed",
            project_id,
            n=order_index,
            title=title,
            module_order=order_index,
        )
        services.notify.notify(notif)
        notification_sent = True
    except Exception as exc:
        logger.warning("Failed to send module_passed notification: %s", exc)

    _emit_event(
        services,
        project_id,
        ModuleStatusChanged(
            module_id=module_id,
            order_index=order_index,
            status=ModuleStatus.PASSED.value,
            code_attempts=mod.code_attempts if mod else 0,
        ),
    )

    # 12. Next step transition decision
    with services.session_factory() as session:
        proj = (
            session.query(models_core.Project)
            .filter(models_core.Project.id == project_id)
            .one()
        )
        all_mods = (
            session.query(models_core.Module)
            .filter(models_core.Module.project_id == project_id)
            .all()
        )

    has_halted = any(m.status == ModuleStatus.HALTED for m in all_mods)
    remaining = [
        m for m in all_mods
        if m.status in (
            ModuleStatus.PENDING,
            ModuleStatus.READY,
            ModuleStatus.DIRTY,
            ModuleStatus.IN_PROGRESS,
        )
    ]

    auto_pilot_cap = getattr(settings, "auto_pilot_max_modules", 3)
    proj_settings = proj.settings_json if isinstance(proj.settings_json, Mapping) else {}
    unlimited_auto_pilot = bool(
        auto_pilot_cap == 0 or proj_settings.get("auto_pilot_unlimited", False)
    )

    if has_halted:
        next_step: Literal["next_module", "await_approval", "final_regression"] = "await_approval"
    elif not remaining:
        next_step = "final_regression" if proj.auto_pilot else "await_approval"
    else:
        within_cap = unlimited_auto_pilot or (session_auto_pilot_runs < auto_pilot_cap)
        is_auto = (
            proj.auto_pilot
            and within_cap
            and (not override_unacknowledged)
        )
        next_step = "next_module" if is_auto else "await_approval"

    return PassResult(
        new_base_head=merged,
        dirty_cleared=tuple(dirty_cleared),
        contract_version=contract_version,
        adr_key=adr_key,
        next_step=next_step,
        notification_sent=notification_sent,
    )
