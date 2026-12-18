"""Preparation phase orchestration for the Gladron module run loop.

This module selects the next executable module, verifies git infrastructure,
prepares branches and checkpoints, synchronizes code maps, compiles audited
task or fix prompts, executes preflight checks, registers attempts, and produces
dispatch-ready TaskPackages.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus
from app.core.errors import ExecError, NotFoundError
from app.core.event_schema import AttemptStarted, MapStatusEvent, PreflightResultEvent, emit
from app.core.ladder import consecutive_repeats, next_ladder_level
from app.core.ports import (
    BranchInfo,
    RunServices,
)
from app.core.types import FrozenModel
from app.db import models_core
from app.git.repo import GitError
from app.llm.preflight import PreflightReport
from app.llm.prompts import CompiledPrompt, FixReport
from app.notify.base import build_notification
from app.workers.base import TaskPackage, extract_cli_worker_from_settings

logger = logging.getLogger(__name__)

__all__ = [
    "PrepareOutcome",
    "prepare_module",
    "select_next_module",
]


@dataclass(frozen=True, slots=True)
class PrepareOutcome:
    """Consolidated outcome of the module preparation phase."""

    kind: Literal["ready", "no_more_modules", "needs_decision", "policy_halt", "blocked"]
    module_id: str | None = None
    branch: BranchInfo | None = None
    task: TaskPackage | None = None
    attempt_id: str | None = None
    prompt: CompiledPrompt | None = None
    preflight: PreflightReport | None = None
    reason: str = ""


def select_next_module(
    session_factory: sessionmaker[Session] | Callable[[], Session],
    project_id: str,
) -> str | None:
    """Select the lowest order_index module eligible for execution in the project.

    Modules in PENDING status whose dependencies are all PASSED are promoted to
    READY in the same transaction. Candidates are modules in READY or IN_PROGRESS
    status whose dependencies are all PASSED and without any DIRTY dependencies.
    """
    with session_factory() as session:
        modules = (
            session.query(models_core.Module)
            .filter(models_core.Module.project_id == project_id)
            .order_by(models_core.Module.order_index.asc())
            .all()
        )
        if not modules:
            return None

        module_ids = [m.id for m in modules]
        dep_rows = (
            session.query(models_core.ModuleDependency)
            .filter(models_core.ModuleDependency.module_id.in_(module_ids))
            .all()
        )

        dep_map: dict[str, list[str]] = {m.id: [] for m in modules}
        for dep in dep_rows:
            if dep.module_id in dep_map:
                dep_map[dep.module_id].append(dep.depends_on_module_id)

        status_by_id: dict[str, ModuleStatus] = {m.id: m.status for m in modules}

        # Promote PENDING to READY if dependencies are all PASSED
        promoted = False
        for m in modules:
            if m.status == ModuleStatus.PENDING:
                deps = dep_map.get(m.id, [])
                if deps:
                    if all(status_by_id.get(d) == ModuleStatus.PASSED for d in deps):
                        m.status = ModuleStatus.READY
                        status_by_id[m.id] = ModuleStatus.READY
                        promoted = True
                else:
                    m.status = ModuleStatus.READY
                    status_by_id[m.id] = ModuleStatus.READY
                    promoted = True

        if promoted:
            session.commit()

        # Identify candidate modules (READY or leftover IN_PROGRESS)
        candidates: list[models_core.Module] = []
        for m in modules:
            if m.status in (ModuleStatus.READY, ModuleStatus.IN_PROGRESS):
                deps = dep_map.get(m.id, [])
                if deps:
                    if not all(status_by_id.get(d) == ModuleStatus.PASSED for d in deps):
                        continue
                    if any(status_by_id.get(d) == ModuleStatus.DIRTY for d in deps):
                        continue
                candidates.append(m)

        if not candidates:
            return None

        candidates.sort(key=lambda mod: (mod.order_index, mod.id))
        return candidates[0].id


def _emit_event(
    services: RunServices,
    project_id: str,
    model: FrozenModel,
) -> None:
    """Helper to append a typed event to the transactional event log and publish it."""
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


async def prepare_module(
    services: RunServices,
    project_id: str,
    *,
    forced_module_id: str | None = None,
) -> PrepareOutcome:
    """Execute the preparation pipeline for a project module in documented order."""
    with services.session_factory() as session:
        if forced_module_id is not None:
            mod = (
                session.query(models_core.Module)
                .filter(
                    models_core.Module.project_id == project_id,
                    models_core.Module.id == forced_module_id,
                )
                .first()
            )
            if mod is None:
                return PrepareOutcome(
                    kind="no_more_modules",
                    reason=f"module {forced_module_id} not found",
                )
            selected_module_id = mod.id
        else:
            selected_id = select_next_module(services.session_factory, project_id)
            if selected_id is None:
                return PrepareOutcome(
                    kind="no_more_modules",
                    reason="no eligible modules",
                )
            selected_module_id = selected_id

    # Validate project and module existence; check frozen-contract policy halt
    with services.session_factory() as session:
        project = (
            session.query(models_core.Project)
            .filter(models_core.Project.id == project_id)
            .first()
        )
        module = (
            session.query(models_core.Module)
            .filter(models_core.Module.id == selected_module_id)
            .first()
        )
        if project is None or module is None:
            return PrepareOutcome(
                kind="no_more_modules",
                reason="project or module not found",
            )

        # Frozen contract policy check
        if module.kind != ModuleKind.CONTRACT and project.contract_version == 0:
            contract_mod = (
                session.query(models_core.Module)
                .filter(
                    models_core.Module.project_id == project_id,
                    models_core.Module.kind == ModuleKind.CONTRACT,
                    models_core.Module.status != ModuleStatus.PASSED,
                )
                .first()
            )
            if contract_mod is not None:
                return PrepareOutcome(
                    kind="needs_decision",
                    module_id=module.id,
                    reason=(
                        f"frozen contract dependency inconsistency: module {contract_mod.order_index} "
                        "is a contract module and is not PASSED while contract_version is 0"
                    ),
                )

        module.status = ModuleStatus.IN_PROGRESS
        project.current_module_id = module.id
        session.commit()

        module_order = module.order_index

    try:
        if not services.git.hooks_ok(project_id):
            services.git.install_hooks(project_id)
            if not services.git.hooks_ok(project_id):
                return PrepareOutcome(
                    kind="blocked",
                    module_id=selected_module_id,
                    reason="git hooks are not installed",
                )

        branch = services.git.prepare_branch(project_id, selected_module_id)
    except (GitError, ExecError, NotFoundError, OSError) as exc:
        return PrepareOutcome(
            kind="blocked",
            module_id=selected_module_id,
            reason=f"git repository not ready: {exc}",
        )
    with services.session_factory() as session:
        mod = (
            session.query(models_core.Module)
            .filter(models_core.Module.id == selected_module_id)
            .first()
        )
        if mod is not None:
            mod.branch_name = branch.branch
            mod.checkpoint_ref = branch.checkpoint_tag
            session.commit()

    # Step 5: Code map freshness check (failures never block)
    try:
        map_res = await services.maps.ensure_fresh(project_id, base_head=branch.base_sha)
        if map_res.ok and map_res.out_dir is not None:
            publisher = getattr(services.maps, "publish_to_worktree", None)
            if callable(publisher):
                try:
                    maybe_awaitable = publisher(
                        project_id,
                        worktree=branch.worktree,
                        trusted_dir=map_res.out_dir,
                    )
                    if inspect.isawaitable(maybe_awaitable):
                        await maybe_awaitable
                except Exception as pub_exc:
                    logger.warning(
                        "Failed to publish code map into worktree %s: %s",
                        branch.worktree,
                        pub_exc,
                    )
        map_payload: dict[str, object] = {
            "module_id": selected_module_id,
            "ok": map_res.ok,
            "provider": map_res.provider,
            "degraded": map_res.degraded,
            "commit": map_res.commit or "",
            "message": map_res.message,
        }
    except Exception as exc:
        map_payload = {
            "module_id": selected_module_id,
            "ok": False,
            "provider": "unknown",
            "degraded": True,
            "commit": branch.base_sha,
            "message": str(exc),
        }

    _emit_event(
        services,
        project_id,
        MapStatusEvent(
            provider=str(map_payload.get("provider", "unknown")),
            degraded=bool(map_payload.get("degraded", False)),
            commit=str(map_payload.get("commit", branch.base_sha)),
            message=str(map_payload.get("message", "")),
        ),
    )

    services.memory.refresh_mirror(project_id, selected_module_id)

    with services.session_factory() as session:
        proj = (
            session.query(models_core.Project)
            .filter(models_core.Project.id == project_id)
            .first()
        )
        settings_dict = dict(proj.settings_json) if (proj and proj.settings_json) else {}
        forced_level_raw = settings_dict.pop("forced_level", None)
        forced_level = int(forced_level_raw) if forced_level_raw is not None else None
        first_after_resume = bool(settings_dict.pop("first_after_resume", False))
        whisper_raw = settings_dict.pop("whisper", None)
        whisper = str(whisper_raw) if whisper_raw is not None else None

        if proj is not None and (
            forced_level_raw is not None or first_after_resume or whisper_raw is not None
        ):
            proj.settings_json = settings_dict
            session.commit()

        mod = (
            session.query(models_core.Module)
            .filter(models_core.Module.id == selected_module_id)
            .first()
        )
        code_attempts = mod.code_attempts if mod else 0

        prior_attempts = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == selected_module_id)
            .order_by(models_core.Attempt.number.asc())
            .all()
        )

    open_attempt = next(
        (att for att in prior_attempts if att.finished_at is None and not att.commit_sha),
        None,
    )
    if open_attempt is not None:
        attempt_number = open_attempt.number
    else:
        attempt_number = max((att.number for att in prior_attempts), default=0) + 1

    is_fix = (
        forced_level is not None
        or first_after_resume
        or whisper is not None
        or code_attempts > 0
    )

    if is_fix:
        fingerprints = [
            att.failure_fingerprint for att in prior_attempts if att.failure_fingerprint
        ]
        repeated_fps = consecutive_repeats(fingerprints)
        ladder_level = next_ladder_level(
            code_attempts=code_attempts,
            repeated_fingerprints=repeated_fps,
            forced_level=forced_level,
            first_after_resume=first_after_resume,
        )
        lessons = services.memory.load_lessons(project_id, module_order)

        findings_md = ""
        output_tail = ""
        latest_failed = next(
            (
                att
                for att in reversed(prior_attempts)
                if att.passed is False or att.failure_fingerprint
            ),
            None,
        )
        if latest_failed is not None:
            with services.session_factory() as session:
                gate_res = (
                    session.query(models_core.GateResult)
                    .filter(models_core.GateResult.attempt_id == latest_failed.id)
                    .all()
                )
                if gate_res:
                    lines: list[str] = []
                    for gr in gate_res:
                        if gr.findings_json:
                            lines.append(f"### {gr.gate}:")
                            lines.extend(f"- {f}" for f in gr.findings_json)
                        if gr.output_excerpt:
                            output_tail = gr.output_excerpt
                    findings_md = "\n".join(lines)

        report = FixReport(
            findings_markdown=findings_md,
            test_output_tail=output_tail,
            forensic=None,
            lessons=tuple(lessons),
            do_not=(),
            whisper=whisper,
            preserve_note=None,
        )
        prompt = services.prompts.fix_prompt(
            project_id,
            selected_module_id,
            attempt=attempt_number,
            ladder_level=ladder_level,
            report=report,
        )
    else:
        ladder_level = 1
        prompt = services.prompts.task_prompt(
            project_id,
            selected_module_id,
            attempt=attempt_number,
            preflight_notes=(),
        )

    preflight = await services.preflight.run(
        project_id,
        selected_module_id,
        prompt_tokens=prompt.tokens,
    )
    if not preflight.passed:
        with services.session_factory() as session:
            mod = (
                session.query(models_core.Module)
                .filter(models_core.Module.id == selected_module_id)
                .first()
            )
            if mod is not None:
                mod.status = ModuleStatus.READY
                session.commit()

        _emit_event(
            services,
            project_id,
            PreflightResultEvent(
                module_id=selected_module_id,
                passed=False,
                findings_count=len(preflight.findings),
                advisory_notes=list(preflight.advisory_notes),
            ),
        )
        notif = build_notification(
            "decision_needed",
            project_id,
            what=f"preflight check failed for module {module_order}",
            module_order=module_order,
        )
        services.notify.notify(notif)
        return PrepareOutcome(
            kind="needs_decision",
            module_id=selected_module_id,
            branch=branch,
            prompt=prompt,
            preflight=preflight,
            reason="preflight checks failed",
        )

    # Step 9: Re-compile prompt with advisory notes when any exist
    if preflight.advisory_notes and not is_fix:
        prompt = services.prompts.task_prompt(
            project_id,
            selected_module_id,
            attempt=attempt_number,
            preflight_notes=preflight.advisory_notes,
        )

    started_at = services.clock()
    cli_tool_id: str | None = None
    cli_model_id: str | None = None
    with services.session_factory() as session:
        proj_row = session.get(models_core.Project, project_id)
        if proj_row is not None:
            cli_tool_id, cli_model_id = extract_cli_worker_from_settings(proj_row.settings_json)
        if open_attempt is not None:
            attempt_row = (
                session.query(models_core.Attempt)
                .filter(models_core.Attempt.id == open_attempt.id)
                .first()
            )
            if attempt_row is not None:
                attempt_row.ladder_level = ladder_level
                attempt_row.prompt_text = prompt.text
                attempt_row.context_sha256 = prompt.sha256
                if attempt_row.started_at is None:
                    attempt_row.started_at = started_at
                session.commit()
                actual_attempt_id = attempt_row.id
                actual_attempt_num = attempt_row.number
            else:
                actual_attempt_id = open_attempt.id
                actual_attempt_num = open_attempt.number
        else:
            max_num = (
                session.query(func.max(models_core.Attempt.number))
                .filter(models_core.Attempt.module_id == selected_module_id)
                .scalar()
            )
            next_num = 1 if max_num is None else max_num + 1
            new_att = models_core.Attempt(
                module_id=selected_module_id,
                number=next_num,
                ladder_level=ladder_level,
                prompt_text=prompt.text,
                context_sha256=prompt.sha256,
                started_at=started_at,
            )
            session.add(new_att)
            session.commit()
            session.refresh(new_att)
            actual_attempt_id = new_att.id
            actual_attempt_num = new_att.number

    settings = services.settings_for(project_id)
    timeout_minutes = getattr(settings, "module_timeout_minutes", 60)
    timeout_s = float(timeout_minutes * 60)

    prompt_path = branch.worktree / ".gladron" / "current_task.md"
    handoff_path = branch.worktree / ".gladron" / "handoff" / f"mod-{module_order}.json"

    try:
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(prompt.text, encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write task prompt to %s: %s", prompt_path, exc)

    task = TaskPackage(
        task_id=services.new_task_id(),
        project_id=project_id,
        module_id=selected_module_id,
        module_order=module_order,
        attempt=actual_attempt_num,
        prompt_text=prompt.text,
        prompt_path=prompt_path,
        cwd=branch.worktree,
        timeout_s=timeout_s,
        handoff_path=handoff_path,
        context_sha256=prompt.sha256,
        branch=branch.branch,
        tool_id=cli_tool_id,
        model=cli_model_id,
    )

    sections_map = {s.name: s.tokens for s in (prompt.sections or ())}
    services.memory.record_attempt_telemetry(
        project_id,
        selected_module_id,
        actual_attempt_num,
        template_version=prompt.template_version,
        ladder_level=ladder_level,
        sections=sections_map,
        adapter=getattr(settings, "worker_adapter", None),
    )

    _emit_event(
        services,
        project_id,
        AttemptStarted(
            module_id=selected_module_id,
            attempt_number=actual_attempt_num,
            ladder_level=ladder_level,
            adapter=getattr(settings, "worker_adapter", None),
        ),
    )

    return PrepareOutcome(
        kind="ready",
        module_id=selected_module_id,
        branch=branch,
        task=task,
        attempt_id=actual_attempt_id,
        prompt=prompt,
        preflight=preflight,
        reason="",
    )
