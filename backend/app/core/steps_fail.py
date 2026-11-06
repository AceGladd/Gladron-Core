"""Failure phase orchestration, retry ladder progression, diagnostics, and recovery planning.

This module coordinates the recovery workflow following a verification failure:
updating code attempt counters and attempt failure classifications, evaluating
circuit breaker halt limits, computing progress heuristics, checking for architectural
slice signals, running deterministic and LLM forensics, distilling lessons across attempts,
compiling fix prompts, executing checkpoint branch resets at ladder level 4, and
registering next attempt records.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from app.core.enums import FailureClass, GateId, ModuleStatus, Severity
from app.core.ladder import (
    AttemptSummary,
    consecutive_repeats,
    distill_lessons,
    next_ladder_level,
    should_halt,
)
from app.core.ports import BranchInfo, RunServices
from app.core.types import Finding
from app.db import models_core
from app.llm.forensic import ForensicLite, VerifiedForensic, classify_failure, forensic_lite
from app.llm.prompts import CompiledPrompt, FixReport, Lesson
from app.llm.slicer import SliceSignals, should_slice
from app.notify.base import build_notification
from app.pipeline.report import (
    ProgressInfo,
    VerificationOutcome,
    blocking,
    compare_attempts,
    render_findings_markdown,
)

logger = logging.getLogger(__name__)

__all__ = [
    "FailPlan",
    "plan_after_failure",
]


@dataclass(frozen=True, slots=True)
class FailPlan:
    """Action plan derived following verification failure analysis."""

    kind: Literal["retry", "halt_max_attempts"]
    ladder_level: int
    prompt: CompiledPrompt | None
    reset_branch: bool
    code_attempts: int
    fingerprint: str
    progress: ProgressInfo | None
    slice_proposed: bool
    message: str


def _emit_event(
    services: RunServices,
    project_id: str,
    event_type: str,
    payload: Mapping[str, object],
) -> None:
    """Helper to append an event to the transactional event log and publish it."""
    try:
        with services.session_factory() as session:
            record = services.event_log.append(
                session,
                project_id=project_id,
                type=event_type,
                payload=payload,
            )
            session.commit()
            if hasattr(services.event_log, "publish"):
                services.event_log.publish(record)
    except Exception as exc:
        logger.warning(
            "Failed to emit event %s for project %s: %s",
            event_type,
            project_id,
            exc,
        )


async def plan_after_failure(
    services: RunServices,
    project_id: str,
    module_id: str,
    attempt_id: str,
    outcome: VerificationOutcome | None,
    *,
    branch: BranchInfo,
    empty_commit: bool = False,
    forced_level: int | None = None,
    first_after_resume: bool = False,
    elapsed_fraction: float = 0.0,
    diff_lines: int = 0,
) -> FailPlan:
    """Analyze a failed attempt and determine next retry, slice, or halt actions.

    Steps in order:
    1. Record failure: atomic code_attempts increment, attempt completion, failure classification.
    2. Circuit breaker check: halt at max attempts (5) with telemetry finalization.
    3. Progress evaluation: consecutive repeats and attempt-to-attempt progress comparison.
    4. Ladder progression: determine next ladder level (2..5).
    5. Slicing signals evaluation: trigger non-blocking slice proposal / auto-slice.
    6. Diagnostics & Forensics: compute forensic lite/deep, distill historical lessons.
    7. Backward compatibility notes: summarize G2R regression findings.
    8. Prompt compilation: construct FixReport, consume whisper once, compile prompt.
    9. Checkpoint reset & next attempt creation: reset worktree at level 4, create Attempt row.
    """
    now = (
        services.clock()
        if hasattr(services, "clock") and callable(services.clock)
        else datetime.now(UTC)
    )

    # 1. Determine effective findings, fingerprint, and failure class
    if empty_commit:
        synthetic = Finding(
            gate=GateId.G0,
            severity=Severity.HIGH,
            rule_id="WORKER_NO_COMMIT",
            message="Worker produced no new commit",
            fingerprint=hashlib.sha256(b"WORKER_NO_COMMIT").hexdigest()[:16],
        )
        effective_findings: Sequence[Finding] = [synthetic]
        effective_fingerprint = synthetic.fingerprint
        failure_class = FailureClass.CODE
    else:
        effective_findings = outcome.findings if outcome and outcome.findings else ()
        effective_fingerprint = outcome.fingerprint if outcome and outcome.fingerprint else ""
        f_kind = classify_failure(effective_findings)
        failure_class = FailureClass.POLICY if f_kind == "POLICY" else FailureClass.CODE

    with services.session_factory() as session:
        att = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.id == attempt_id)
            .one()
        )
        mod = (
            session.query(models_core.Module)
            .filter(models_core.Module.id == module_id)
            .one()
        )

        already_failed = att.passed is False and att.finished_at is not None
        if not already_failed:
            session.query(models_core.Module).filter(
                models_core.Module.id == module_id
            ).update(
                {models_core.Module.code_attempts: models_core.Module.code_attempts + 1}
            )
            att.passed = False
            att.finished_at = now
            att.failure_fingerprint = effective_fingerprint
            att.failure_class = failure_class
            session.commit()
            session.refresh(mod)
            session.refresh(att)

        code_attempts = mod.code_attempts
        module_order = mod.order_index
        attempt_number = att.number
        handoff_json = att.handoff_json

    # 2. Circuit breaker halt check
    if should_halt(code_attempts):
        with services.session_factory() as session:
            m = (
                session.query(models_core.Module)
                .filter(models_core.Module.id == module_id)
                .one()
            )
            m.status = ModuleStatus.HALTED
            session.commit()

        services.memory.finalize_telemetry(
            project_id,
            module_id,
            passed=False,
            attempts_to_pass=None,
        )
        return FailPlan(
            kind="halt_max_attempts",
            ladder_level=5,
            prompt=None,
            reset_branch=False,
            code_attempts=code_attempts,
            fingerprint=effective_fingerprint,
            progress=None,
            slice_proposed=False,
            message="maximum code attempts exceeded",
        )

    # 3. Progress evaluation across attempts
    with services.session_factory() as session:
        all_atts = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == module_id)
            .order_by(models_core.Attempt.number.asc())
            .all()
        )
        all_fps = [a.failure_fingerprint for a in all_atts if a.failure_fingerprint]
        repeated = consecutive_repeats(all_fps)

        prev_atts = [a for a in all_atts if a.number < attempt_number]
        prev_blocking_fps: list[str] = []
        prev_has_stub = False
        if prev_atts:
            prev_att = prev_atts[-1]
            prev_grs = (
                session.query(models_core.GateResult)
                .filter(models_core.GateResult.attempt_id == prev_att.id)
                .all()
            )
            for gr_prev in prev_grs:
                if isinstance(gr_prev.findings_json, list):
                    for f in gr_prev.findings_json:
                        if isinstance(f, dict):
                            sev = str(f.get("severity", ""))
                            if sev in ("HIGH", "CRITICAL", Severity.HIGH.value, Severity.CRITICAL.value):
                                fp = f.get("fingerprint")
                                if fp:
                                    prev_blocking_fps.append(str(fp))
                            rule_str = str(f.get("rule_id", ""))
                            if rule_str.startswith("G0_STUB_"):
                                prev_has_stub = True
            if not prev_blocking_fps and prev_att.failure_fingerprint:
                prev_blocking_fps = [prev_att.failure_fingerprint]

    progress = compare_attempts(prev_blocking_fps, effective_findings)

    # 4. Determine next ladder level
    level = next_ladder_level(
        code_attempts=code_attempts,
        repeated_fingerprints=repeated,
        forced_level=forced_level,
        first_after_resume=first_after_resume,
    )

    # 5. Slicing signals and proposal check
    current_has_stub = any(
        (getattr(f, "rule_id", "").startswith("G0_STUB_")) for f in effective_findings
    )
    stub_findings_repeated = bool(current_has_stub and prev_has_stub)

    handoff_reports_truncation = False
    if isinstance(handoff_json, dict):
        q_text = str(handoff_json.get("open_questions", ""))
        s_text = str(handoff_json.get("summary", ""))
        combined_text = f"{q_text} {s_text}".lower()
        if "truncat" in combined_text or "context" in combined_text:
            handoff_reports_truncation = True

    signals = SliceSignals(
        diff_lines=diff_lines,
        elapsed_fraction=elapsed_fraction,
        stub_findings_repeated=stub_findings_repeated,
        handoff_reports_truncation=handoff_reports_truncation,
        fingerprint_repeats=repeated,
        attempt=code_attempts,
    )

    slice_needed, reasons = should_slice(signals)
    slice_proposed = False

    if slice_needed:
        reason_str = "; ".join(reasons) if reasons else "execution signals threshold exceeded"
        proposal = await services.slicer.propose(project_id, module_id, reason=reason_str)
        if proposal is not None:
            slice_proposed = True
            settings = services.settings_for(project_id)
            if getattr(settings, "auto_slice", False):
                services.slicer.apply(project_id, proposal, auto=True)
                return FailPlan(
                    kind="retry",
                    ladder_level=level,
                    prompt=None,
                    reset_branch=False,
                    code_attempts=code_attempts,
                    fingerprint=effective_fingerprint,
                    progress=progress,
                    slice_proposed=True,
                    message="module sliced",
                )

            try:
                notif = build_notification(
                    "decision_needed",
                    project_id,
                    what=f"module {module_order} proposed for slicing",
                    module_order=module_order,
                )
                services.notify.notify(notif)
            except Exception as exc:
                logger.warning("Failed to send slice decision notification: %s", exc)

    # 6. Forensic computation and lesson distillation
    with services.session_factory() as session:
        mod_files = session.query(models_core.ModuleFile).all()
        file_to_mod = {mf.path: mf.module_id for mf in mod_files}

    lite = forensic_lite(effective_findings, file_to_module=file_to_mod)
    forensic_result: VerifiedForensic | ForensicLite = lite

    test_output_tail = ""
    if outcome and outcome.gate_results:
        for gate_out in outcome.gate_results:
            val = gate_out.gate.value if hasattr(gate_out.gate, "value") else str(gate_out.gate)
            if val == "G2":
                test_output_tail = gate_out.output_excerpt[-2000:] if gate_out.output_excerpt else ""
                break

    if level == 3:
        findings_md = render_findings_markdown(blocking(effective_findings))
        prev_failed_fps = [a.failure_fingerprint for a in prev_atts if a.failure_fingerprint]
        try:
            analyzed = await services.forensic.analyze(
                project_id,
                module_id,
                repo=branch.worktree,
                findings_markdown=findings_md,
                test_output_tail=test_output_tail,
                previous_failed=prev_failed_fps,
            )
            if analyzed is not None:
                forensic_result = analyzed
        except Exception as exc:
            logger.warning("Forensic analysis failed, using lite summary: %s", exc)

    services.memory.save_forensic(project_id, module_order, attempt_number, forensic_result)

    lessons: tuple[Lesson, ...] = ()
    if level >= 4:
        with services.session_factory() as session:
            all_module_attempts = (
                session.query(models_core.Attempt)
                .filter(models_core.Attempt.module_id == module_id)
                .order_by(models_core.Attempt.number.asc())
                .all()
            )
            summaries: list[AttemptSummary] = []
            for a in all_module_attempts:
                gr_list = (
                    session.query(models_core.GateResult)
                    .filter(models_core.GateResult.attempt_id == a.id)
                    .all()
                )
                r_ids: list[str] = []
                f_paths: list[str] = []
                for gr_obj in gr_list:
                    if isinstance(gr_obj.findings_json, list):
                        for f_dict in gr_obj.findings_json:
                            if isinstance(f_dict, dict):
                                rule_code = f_dict.get("rule_id")
                                if rule_code and str(rule_code) not in r_ids:
                                    r_ids.append(str(rule_code))
                                f_file = f_dict.get("file")
                                if f_file and str(f_file) not in f_paths:
                                    f_paths.append(str(f_file))
                rc: str | None = None
                if isinstance(a.handoff_json, dict):
                    rc = a.handoff_json.get("summary") or a.handoff_json.get("root_cause")
                summaries.append(
                    AttemptSummary(
                        number=a.number,
                        top_rule_ids=tuple(r_ids[:3]),
                        top_files=tuple(f_paths[:3]),
                        root_cause=str(rc) if rc else None,
                    )
                )

        distilled = distill_lessons(summaries)
        try:
            loaded = services.memory.load_lessons(project_id, module_order)
        except Exception as exc:
            logger.warning("Failed to load lessons from memory: %s", exc)
            loaded = []
        lessons = tuple(distilled + loaded)

    # 7. Regression note for backward compatibility
    g2r_findings = [
        f for f in effective_findings
        if (
            getattr(f, "rule_id", "") == "G2R_REGRESSION"
            or getattr(f, "rule_id", "").startswith("G2R_REGRESSION")
        )
    ]
    preserve_note: str | None = None
    if g2r_findings:
        msg_joined = " | ".join(getattr(f, "message", str(f)) for f in g2r_findings)
        preserve_note = "Backward compatibility: " + msg_joined
        if len(preserve_note) > 800:
            preserve_note = preserve_note[:800]

    # 8. Whisper consumption, guidance, and fix prompt compilation
    whisper: str | None = None
    with services.session_factory() as session:
        proj = (
            session.query(models_core.Project)
            .filter(models_core.Project.id == project_id)
            .first()
        )
        if (
            proj is not None
            and isinstance(proj.settings_json, dict)
            and "whisper" in proj.settings_json
        ):
            w_val = proj.settings_json.get("whisper")
            if w_val is not None:
                whisper = str(w_val)
                new_settings = dict(proj.settings_json)
                new_settings.pop("whisper", None)
                proj.settings_json = new_settings
                session.commit()

    do_not_items: list[str] = []
    for a in prev_atts:
        if isinstance(a.handoff_json, dict):
            fd = a.handoff_json.get("fix_directive") or a.handoff_json.get("root_cause")
            if fd and str(fd) not in do_not_items:
                do_not_items.append(str(fd))
    if lessons:
        do_not_items.append("approaches listed in lessons")

    next_attempt_number = attempt_number + 1

    fix_report = FixReport(
        findings_markdown=render_findings_markdown(blocking(effective_findings)),
        test_output_tail=test_output_tail,
        forensic=forensic_result,
        lessons=lessons,
        do_not=tuple(do_not_items),
        whisper=whisper,
        preserve_note=preserve_note,
    )

    prompt = services.prompts.fix_prompt(
        project_id,
        module_id,
        attempt=next_attempt_number,
        ladder_level=level,
        report=fix_report,
    )

    # Reset branch AFTER prompt compilation at level 4
    reset_branch = False
    reset_message = ""
    if level >= 4:
        reset_branch = True
        try:
            services.git.reset_to_checkpoint(project_id, module_id)
        except Exception as exc:
            logger.warning("Failed to reset to checkpoint for %s: %s", module_id, exc)
            reset_branch = False
            reset_message = f"checkpoint reset failed: {exc}"

    # 9. Create next Attempt row, telemetry, and event
    next_attempt_id = uuid4().hex
    with services.session_factory() as session:
        existing_att = (
            session.query(models_core.Attempt)
            .filter(
                models_core.Attempt.module_id == module_id,
                models_core.Attempt.number == next_attempt_number,
            )
            .first()
        )
        if existing_att is None:
            next_att = models_core.Attempt(
                id=next_attempt_id,
                module_id=module_id,
                number=next_attempt_number,
                ladder_level=level,
                prompt_text=prompt.text,
                context_sha256=prompt.sha256,
                started_at=now,
            )
            session.add(next_att)
            session.commit()
        else:
            next_attempt_id = existing_att.id
            existing_att.ladder_level = level
            existing_att.prompt_text = prompt.text
            existing_att.context_sha256 = prompt.sha256
            session.commit()

    sections_map = {s.name: s.tokens for s in (prompt.sections or ())}
    try:
        services.memory.record_attempt_telemetry(
            project_id,
            module_id,
            next_attempt_number,
            template_version=prompt.template_version,
            ladder_level=level,
            sections=sections_map,
            adapter=None,
        )
    except Exception as exc:
        logger.warning("Failed to record attempt telemetry: %s", exc)

    _emit_event(
        services,
        project_id,
        "attempt_started",
        {
            "module_id": module_id,
            "attempt_id": next_attempt_id,
            "attempt_number": next_attempt_number,
            "ladder_level": level,
            "prompt_tokens": prompt.tokens,
        },
    )

    final_message = (
        reset_message
        if reset_message
        else ("retry planned with slice proposed" if slice_proposed else "retry planned")
    )

    return FailPlan(
        kind="retry",
        ladder_level=level,
        prompt=prompt,
        reset_branch=reset_branch,
        code_attempts=code_attempts,
        fingerprint=effective_fingerprint,
        progress=progress,
        slice_proposed=slice_proposed,
        message=final_message,
    )
