"""Work phase execution and worker monitoring for the Gladron run loop.

This module manages worker dispatch, infrastructure retry backoffs, quota pause
handling, concurrent completion signal monitoring, adapter polling, probe fallbacks,
and stall retry handling.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final, Literal

from app.core.enums import FailureClass
from app.core.errors import ExecError
from app.core.ports import BranchInfo, RunServices
from app.db import models_core
from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerPoll,
    WorkerState,
    extract_cli_worker_from_settings,
)

logger = logging.getLogger(__name__)

__all__ = [
    "WorkOutcome",
    "run_work",
]

BACKOFF_DELAYS: Final[tuple[float, ...]] = (1.0, 2.0, 4.0)


@dataclass(frozen=True, slots=True)
class WorkOutcome:
    """Consolidated outcome of dispatching, polling, and watching a module task."""

    kind: Literal[
        "completed",
        "infra_blocked",
        "quota_paused",
        "stalled",
        "cancelled",
        "worker_failed",
    ]
    commit_sha: str | None = None
    adapter: str | None = None
    detail: str = ""
    resume_at: datetime | None = None
    infra_failures: int = 0


def _parse_resume_at(
    clock: Callable[[], datetime],
    details: Mapping[str, object],
) -> datetime:
    """Calculate the resume datetime based on retry_after_s, capped at 24 hours."""
    raw = details.get("retry_after_s")
    delay_s = 15.0 * 60.0  # default 15 minutes
    if raw is not None:
        try:
            delay_s = float(raw)  # type: ignore[arg-type]  # type check workaround
        except (ValueError, TypeError):
            delay_s = 15.0 * 60.0

    # Cap between 0 and 24 hours (86400 seconds)
    delay_s = max(0.0, min(86400.0, delay_s))
    return clock() + timedelta(seconds=delay_s)


def _record_worker_adapter(
    services: RunServices,
    module_id: str,
    attempt_number: int,
    adapter: str,
) -> None:
    """Record the worker adapter used on the corresponding Attempt row."""
    try:
        with services.session_factory() as session:
            att = (
                session.query(models_core.Attempt)
                .filter(
                    models_core.Attempt.module_id == module_id,
                    models_core.Attempt.number == attempt_number,
                )
                .first()
            )
            if att is not None:
                att.worker_adapter = adapter
                session.commit()
    except Exception as exc:
        logger.warning(
            "Failed to record worker adapter on attempt %s for module %s: %s",
            attempt_number,
            module_id,
            exc,
        )


async def run_work(
    services: RunServices,
    project_id: str,
    module_id: str,
    task: TaskPackage,
    branch: BranchInfo,
    *,
    attempt_number: int,
    max_infra_retries: int = 3,
    stall_retries: int = 1,
    on_dispatched: Callable[[str, DispatchHandle], Awaitable[None] | None] | None = None,
    wait_only: tuple[str, DispatchHandle] | None = None,
) -> WorkOutcome:
    """Execute and monitor worker execution for an attempt within the run loop."""
    # 1. Determine baseline SHA and register completion watch
    baseline_sha = branch.base_sha
    try:
        with services.session_factory() as session:
            current_attempt = (
                session.query(models_core.Attempt)
                .filter(
                    models_core.Attempt.module_id == module_id,
                    models_core.Attempt.number == attempt_number,
                )
                .first()
            )
            is_restart = bool(current_attempt and current_attempt.ladder_level == 4)
            if task.tool_id is None or task.model is None:
                proj_row = session.get(models_core.Project, project_id)
                if proj_row is not None:
                    cfg_tool, cfg_model = extract_cli_worker_from_settings(proj_row.settings_json)
                    next_tool = task.tool_id if task.tool_id is not None else cfg_tool
                    next_model = task.model if task.model is not None else cfg_model
                    if next_tool != task.tool_id or next_model != task.model:
                        task = replace(task, tool_id=next_tool, model=next_model)
            if attempt_number > 1 and not is_restart:
                prev_attempt = (
                    session.query(models_core.Attempt)
                    .filter(
                        models_core.Attempt.module_id == module_id,
                        models_core.Attempt.number < attempt_number,
                        models_core.Attempt.commit_sha.isnot(None),
                    )
                    .order_by(models_core.Attempt.number.desc())
                    .first()
                )
                if prev_attempt and prev_attempt.commit_sha:
                    baseline_sha = prev_attempt.commit_sha
    except Exception as exc:
        logger.warning(
            "Error determining baseline_sha for module %s attempt %s: %s",
            module_id,
            attempt_number,
            exc,
        )

    services.completion.watch(
        project_id=project_id,
        worktree=branch.worktree,
        module_order=task.module_order,
        attempt=attempt_number,
        branch=branch.branch,
        baseline_sha=baseline_sha,
    )

    try:
        infra_failures = 0
        stall_count = 0

        while True:
            # 2. Dispatch phase
            adapter: str | None = None
            handle: DispatchHandle | None = None

            if wait_only is not None:
                adapter, handle = wait_only
                # Clear wait_only so any subsequent retry dispatches cleanly
                wait_only = None
            else:
                dispatch_success = False
                while not dispatch_success:
                    try:
                        adapter, handle = await services.worker.dispatch(task)
                        _record_worker_adapter(services, module_id, attempt_number, adapter)
                        if on_dispatched is not None:
                            res = on_dispatched(adapter, handle)
                            if inspect.isawaitable(res):
                                await res
                        dispatch_success = True
                    except ExecError as exc:
                        fc = str(exc.details.get("failure_class", "")).upper()
                        adapter_name = str(exc.details.get("adapter", "")) or getattr(
                            services.settings_for(project_id), "worker_adapter", None
                        )
                        if adapter_name:
                            _record_worker_adapter(
                                services, module_id, attempt_number, adapter_name
                            )

                        if fc == FailureClass.QUOTA.value:
                            resume_at = _parse_resume_at(services.clock, exc.details)
                            return WorkOutcome(
                                kind="quota_paused",
                                commit_sha=None,
                                adapter=adapter_name,
                                detail=exc.message,
                                resume_at=resume_at,
                                infra_failures=infra_failures,
                            )

                        infra_failures += 1
                        if infra_failures <= max_infra_retries:
                            backoff_idx = infra_failures - 1
                            delay = (
                                BACKOFF_DELAYS[backoff_idx]
                                if backoff_idx < len(BACKOFF_DELAYS)
                                else 4.0
                            )
                            await services.sleep(delay)
                        else:
                            return WorkOutcome(
                                kind="infra_blocked",
                                commit_sha=None,
                                adapter=adapter_name,
                                detail=exc.message,
                                resume_at=None,
                                infra_failures=infra_failures,
                            )
                    except Exception as exc:
                        adapter_name = getattr(
                            services.settings_for(project_id), "worker_adapter", None
                        )
                        if adapter_name:
                            _record_worker_adapter(
                                services, module_id, attempt_number, adapter_name
                            )

                        infra_failures += 1
                        if infra_failures <= max_infra_retries:
                            backoff_idx = infra_failures - 1
                            delay = (
                                BACKOFF_DELAYS[backoff_idx]
                                if backoff_idx < len(BACKOFF_DELAYS)
                                else 4.0
                            )
                            await services.sleep(delay)
                        else:
                            return WorkOutcome(
                                kind="infra_blocked",
                                commit_sha=None,
                                adapter=adapter_name,
                                detail=str(exc),
                                resume_at=None,
                                infra_failures=infra_failures,
                            )

            if handle is None:
                return WorkOutcome(
                    kind="infra_blocked",
                    commit_sha=None,
                    adapter=adapter,
                    detail="Worker dispatch produced no handle",
                    infra_failures=infra_failures,
                )

            # 3. Wait and polling loop
            timeout_s = task.timeout_s
            wait_task = asyncio.create_task(
                services.completion.wait(project_id, timeout_s=timeout_s)
            )

            # Fast path: signal already ready
            await asyncio.sleep(0)
            if wait_task.done():
                completion_result = wait_task.result()
            else:
                async def poll_runner(h: DispatchHandle) -> WorkerPoll:
                    while True:
                        await services.sleep(10.0)
                        await asyncio.sleep(0)
                        poll_res = await services.worker.poll(h)
                        if poll_res.state in (WorkerState.FAILED, WorkerState.FINISHED):
                            return poll_res

                poll_task = asyncio.create_task(poll_runner(handle))

                done, _ = await asyncio.wait(
                    [wait_task, poll_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )

                # Poller finished first
                if poll_task in done:
                    poll_res = poll_task.result()

                    if poll_res.state == WorkerState.FAILED:
                        services.completion.cancel_wait(project_id)
                        wait_task.cancel()
                        try:
                            await wait_task
                        except (asyncio.CancelledError, Exception) as exc:
                            logger.debug("wait_task cancelled during failure cleanup: %s", exc)

                        await services.worker.cancel(handle)

                        if poll_res.failure_class == FailureClass.QUOTA:
                            resume_at = _parse_resume_at(services.clock, {"retry_after_s": 900})
                            return WorkOutcome(
                                kind="quota_paused",
                                commit_sha=None,
                                adapter=adapter,
                                detail=poll_res.detail,
                                resume_at=resume_at,
                                infra_failures=infra_failures,
                            )

                        if poll_res.failure_class == FailureClass.INFRA:
                            infra_failures += 1
                            if infra_failures <= max_infra_retries:
                                backoff_idx = infra_failures - 1
                                delay = (
                                    BACKOFF_DELAYS[backoff_idx]
                                    if backoff_idx < len(BACKOFF_DELAYS)
                                    else 4.0
                                )
                                await services.sleep(delay)
                                continue
                            return WorkOutcome(
                                kind="infra_blocked",
                                commit_sha=None,
                                adapter=adapter,
                                detail=poll_res.detail,
                                resume_at=None,
                                infra_failures=infra_failures,
                            )

                        return WorkOutcome(
                            kind="worker_failed",
                            commit_sha=None,
                            adapter=adapter,
                            detail=poll_res.detail,
                            resume_at=None,
                            infra_failures=infra_failures,
                        )

                    if poll_res.state == WorkerState.FINISHED:
                        # Allow 60s for completion signal to arrive
                        if not wait_task.done():
                            await services.sleep(60.0)

                        if wait_task.done():
                            completion_result = wait_task.result()
                        else:
                            # Probe branch head
                            current_head = services.git.head_of(project_id, branch.branch)
                            if current_head and current_head != baseline_sha:
                                services.completion.cancel_wait(project_id)
                                wait_task.cancel()
                                try:
                                    await wait_task
                                except (asyncio.CancelledError, Exception) as exc:
                                    logger.debug("wait_task cancelled after probe: %s", exc)
                                return WorkOutcome(
                                    kind="completed",
                                    commit_sha=current_head,
                                    adapter=adapter,
                                    detail="probe found new commit",
                                    resume_at=None,
                                    infra_failures=infra_failures,
                                )
                            # Probe did not find a new commit; wait until completion timeout
                            completion_result = await wait_task
                else:
                    # wait_task finished first
                    poll_task.cancel()
                    try:
                        await poll_task
                    except (asyncio.CancelledError, Exception) as exc:
                        logger.debug("poll_task cancelled: %s", exc)
                    completion_result = wait_task.result()

            # 4. Handle completion result
            if completion_result.kind == "signal":
                commit_sha = completion_result.commit_sha
                if not commit_sha:
                    for sig in completion_result.signals:
                        if sig.commit_sha:
                            commit_sha = sig.commit_sha
                            break

                if not commit_sha:
                    head = services.git.head_of(project_id, branch.branch)
                    if head and head != baseline_sha:
                        commit_sha = head

                # Handoff-only signal without a commit
                if not commit_sha:
                    await services.sleep(30.0)
                    head = services.git.head_of(project_id, branch.branch)
                    if head and head != baseline_sha:
                        return WorkOutcome(
                            kind="completed",
                            commit_sha=head,
                            adapter=adapter,
                            detail="commit detected during grace",
                            resume_at=None,
                            infra_failures=infra_failures,
                        )
                    return WorkOutcome(
                        kind="completed",
                        commit_sha=None,
                        adapter=adapter,
                        detail="handoff without commit",
                        resume_at=None,
                        infra_failures=infra_failures,
                    )

                return WorkOutcome(
                    kind="completed",
                    commit_sha=commit_sha,
                    adapter=adapter,
                    detail="completion signal received",
                    resume_at=None,
                    infra_failures=infra_failures,
                )

            # 5. Stalled or timeout
            if completion_result.kind in ("stalled", "timeout"):
                await services.worker.cancel(handle)
                if stall_count < stall_retries:
                    stall_count += 1
                    continue
                return WorkOutcome(
                    kind="stalled",
                    commit_sha=None,
                    adapter=adapter,
                    detail="module stalled / timed out",
                    resume_at=None,
                    infra_failures=infra_failures,
                )

            # 6. Cancelled by user or orchestrator
            if completion_result.kind == "cancelled":
                await services.worker.cancel(handle)
                return WorkOutcome(
                    kind="cancelled",
                    commit_sha=None,
                    adapter=adapter,
                    detail="wait cancelled",
                    resume_at=None,
                    infra_failures=infra_failures,
                )

            # Fallback for unexpected outcome
            return WorkOutcome(
                kind="worker_failed",
                commit_sha=None,
                adapter=adapter,
                detail=f"unexpected completion outcome: {completion_result.kind}",
                resume_at=None,
                infra_failures=infra_failures,
            )
    finally:
        services.completion.unwatch(project_id)
