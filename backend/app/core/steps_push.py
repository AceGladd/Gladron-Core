"""Push phase orchestration, workflow synchronization, upstream pushing, and CI tracking.

This module coordinates post-pass remote repository updates:
evaluating push settings and remote availability, rendering and committing
hardened GitHub Actions CI workflows, safely pushing base branches via GladronPusher
with token protection, polling CI checks, and raising followup notifications on failure.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Literal

from app.core.config import Settings
from app.core.errors import PolicyViolation, ValidationFailure
from app.core.ports import PushPort, PushResult
from app.core.redactor import get_redactor
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.notify.base import Notification, build_notification
from app.pipeline.outer_loop import WorkflowSpec, pinned_actions, render_workflow
from app.techintel.tech_lock import TechLock

logger = logging.getLogger(__name__)

__all__ = [
    "GitPushAdapter",
    "ci_failure_followup",
]


class GitPushAdapter(PushPort):
    """Adapter implementing PushPort to push passed commits and monitor CI."""

    def __init__(
        self,
        *,
        repo_for: Callable[[str], GitRepo],
        pusher_for: Callable[[GitRepo], GladronPusher],
        settings_for: Callable[[str], Settings],
        tech_lock_for: Callable[[str], TechLock | None],
        workflow_spec_for: Callable[[str], WorkflowSpec | None],
        ci_status: Callable[
            [str, str], Awaitable[Literal["success", "failure", "pending", "unknown"]]
        ]
        | None,
        brain_commit: Callable[[str, Mapping[str, str], str], str | None],
        base_branch_for: Callable[[str], str],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        ci_poll_s: float = 20.0,
        ci_wait_s: float = 600.0,
    ) -> None:
        self._repo_for = repo_for
        self._pusher_for = pusher_for
        self._settings_for = settings_for
        self._tech_lock_for = tech_lock_for
        self._workflow_spec_for = workflow_spec_for
        self._ci_status = ci_status
        self._brain_commit = brain_commit
        self._base_branch_for = base_branch_for
        self._sleep = sleep
        self._ci_poll_s = ci_poll_s
        self._ci_wait_s = ci_wait_s

    async def push_after_pass(self, project_id: str, module_id: str) -> PushResult:
        """Execute post-pass git push workflow and monitor CI outcome."""
        # 1. Check whether push after pass is enabled
        settings = self._settings_for(project_id)
        if not getattr(settings, "push_after_pass", False):
            return PushResult(
                pushed=False,
                ci_status="not_checked",
                message="push disabled",
            )

        # 2. Check if a remote is configured
        repo = self._repo_for(project_id)
        remotes = repo.remotes()
        if not remotes:
            return PushResult(
                pushed=False,
                ci_status="not_checked",
                message="no remote configured",
            )

        base_branch = self._base_branch_for(project_id)
        if base_branch.startswith("gladron/"):
            raise PolicyViolation(
                f"Cannot push module branch '{base_branch}' as base branch"
            )

        # 3. Outer-loop workflow: render, diff, and commit if needed
        workflow_note = ""
        if getattr(settings, "outer_loop_ci", False):
            spec = self._workflow_spec_for(project_id)
            lock = self._tech_lock_for(project_id)
            if spec is not None and lock is not None:
                try:
                    workflow_content = render_workflow(spec, pinned_actions(lock))
                except ValidationFailure as exc:
                    workflow_note = f"workflow skipped: {exc}"
                else:
                    show_res = repo.run(
                        "show", f"{base_branch}:.github/workflows/gladron-ci.yml", check=False
                    )
                    current_content = show_res.stdout if show_res.returncode == 0 else None
                    content_matches = (
                        current_content is not None
                        and current_content.replace("\r\n", "\n")
                        == workflow_content.replace("\r\n", "\n")
                    )
                    if not content_matches:
                        self._brain_commit(
                            project_id,
                            {".github/workflows/gladron-ci.yml": workflow_content},
                            "[GLADRON-CI] update workflow",
                        )

        # 4. Push base branch using GladronPusher
        pusher = self._pusher_for(repo)
        try:
            pusher.push(base_branch)
        except Exception as exc:
            redacted = get_redactor().redact(str(exc))
            err_msg = f"push failed: {redacted}"
            full_msg = f"{workflow_note}; {err_msg}" if workflow_note else err_msg
            return PushResult(
                pushed=False,
                ci_status="not_checked",
                message=full_msg,
            )

        # 5. CI monitoring
        commit_sha = repo.rev_parse(base_branch)
        final_ci: Literal["success", "failure", "pending", "unknown", "not_checked"] = (
            "not_checked"
        )

        if self._ci_status is not None:
            elapsed = 0.0
            final_ci = "pending"
            while elapsed < self._ci_wait_s:
                try:
                    st = await self._ci_status(project_id, commit_sha)
                except Exception as exc:
                    logger.warning(
                        "CI status check failed for project %s: %s", project_id, exc
                    )
                    st = "unknown"

                if st in ("success", "failure"):
                    final_ci = st
                    break

                await self._sleep(self._ci_poll_s)
                elapsed += self._ci_poll_s

            if final_ci not in ("success", "failure"):
                final_ci = "pending"

        base_msg = f"pushed {base_branch}"
        if final_ci != "not_checked":
            base_msg = f"{base_msg} (CI: {final_ci})"

        msg = f"{workflow_note}; {base_msg}" if workflow_note else base_msg
        return PushResult(
            pushed=True,
            ci_status=final_ci,
            message=msg,
        )


def ci_failure_followup(
    project_id: str,
    module_id: str,
    result: PushResult,
) -> Notification | None:
    """Return a decision_needed notification if CI failed after push, otherwise None."""
    if result.ci_status == "failure":
        return build_notification(
            "decision_needed",
            project_id,
            what="CI failed after push; review the run and create a maintenance module if needed",
        )
    return None
