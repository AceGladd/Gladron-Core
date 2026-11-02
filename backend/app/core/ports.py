"""Port definitions and service bundle protocols for the Gladron run loop.

This module defines Protocols and dataclasses modeling outbound boundaries
between the module lifecycle orchestrator and Gladron subsystems.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapResult
from app.core.config import Settings
from app.core.event_log import EventLog
from app.core.fsm_store import FsmStore
from app.git.completion import CompletionSignal
from app.llm.forensic import ForensicLite, VerifiedForensic
from app.llm.preflight import PreflightReport
from app.llm.prompts import CompiledPrompt, FixReport, Lesson
from app.llm.slicer import SliceProposal
from app.notify.base import Notification
from app.pipeline.gates.g6r_redteam import RedTeamTest
from app.pipeline.report import VerificationOutcome
from app.pipeline.verifier import VerifyRequest
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll

__all__ = [
    "BranchInfo",
    "CompletionPort",
    "CompletionResult",
    "ForensicPort",
    "GitPort",
    "MapPort",
    "MemoryPort",
    "NotifyPort",
    "PreflightPort",
    "PromptPort",
    "PushPort",
    "PushResult",
    "RunServices",
    "SlicePort",
    "VerifierPort",
    "WorkerPort",
]


@dataclass(frozen=True, slots=True)
class BranchInfo:
    """Git branch and worktree metadata for an in-flight module attempt."""

    branch: str
    worktree: Path
    checkpoint_tag: str
    base_sha: str


class PromptPort(Protocol):
    """Port for task and fix prompt compilation."""

    def task_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        preflight_notes: Sequence[str],
    ) -> CompiledPrompt:
        ...

    def fix_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        ladder_level: int,
        report: FixReport,
    ) -> CompiledPrompt:
        ...


class PreflightPort(Protocol):
    """Port for module preflight gate P0 execution."""

    async def run(
        self,
        project_id: str,
        module_id: str,
        *,
        prompt_tokens: int,
    ) -> PreflightReport:
        ...


class GitPort(Protocol):
    """Port for git repository, worktree, hooks, and branching lifecycle."""

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        ...

    def head_of(self, project_id: str, branch: str) -> str:
        ...

    def reset_to_checkpoint(self, project_id: str, module_id: str) -> str:
        ...

    def merge(
        self,
        project_id: str,
        module_id: str,
        *,
        strategy: Literal["ff-only", "squash"],
        message: str,
    ) -> str:
        ...

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        ...

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        ...

    def hooks_ok(self, project_id: str) -> bool:
        ...

    def install_hooks(self, project_id: str) -> None:
        ...

    def commit_brain_files(
        self,
        project_id: str,
        files: Mapping[str, str],
        message: str,
    ) -> str | None:
        ...


class WorkerPort(Protocol):
    """Port for worker dispatch, status polling, and execution cancellation."""

    async def dispatch(self, task: TaskPackage) -> tuple[str, DispatchHandle]:
        ...

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        ...

    async def cancel(self, handle: DispatchHandle) -> None:
        ...


@dataclass(frozen=True, slots=True)
class CompletionResult:
    """Outcome of watching for module completion signals."""

    kind: Literal["signal", "stalled", "cancelled", "timeout"]
    commit_sha: str | None
    signals: tuple[CompletionSignal, ...]


class CompletionPort(Protocol):
    """Port for completion signal monitoring and waiting."""

    def watch(
        self,
        *,
        project_id: str,
        worktree: Path,
        module_order: int,
        attempt: int,
        branch: str,
        baseline_sha: str,
    ) -> None:
        ...

    def unwatch(self, project_id: str) -> None:
        ...

    async def wait(self, project_id: str, *, timeout_s: float) -> CompletionResult:
        ...

    def cancel_wait(self, project_id: str) -> None:
        ...


class VerifierPort(Protocol):
    """Port for verification pipeline gates execution."""

    async def verify(self, request: VerifyRequest) -> VerificationOutcome:
        ...

    async def full_regression(self, project_id: str) -> VerificationOutcome:
        ...


class MapPort(Protocol):
    """Port for code map freshness assurance and post-merge refreshing."""

    async def ensure_fresh(self, project_id: str, *, base_head: str) -> MapResult:
        ...

    async def refresh_after_merge(self, project_id: str, *, new_head: str) -> None:
        ...


class MemoryPort(Protocol):
    """Port for brain store updates, ADRs, telemetry, and forensic archival."""

    def refresh_mirror(self, project_id: str, module_id: str) -> None:
        ...

    def on_module_end(self, project_id: str, module_id: str) -> list[str]:
        ...

    def record_attempt_telemetry(
        self,
        project_id: str,
        module_id: str,
        attempt_number: int,
        *,
        template_version: str,
        ladder_level: int,
        sections: Mapping[str, int],
        adapter: str | None,
    ) -> None:
        ...

    def finalize_telemetry(
        self,
        project_id: str,
        module_id: str,
        *,
        passed: bool,
        attempts_to_pass: int | None,
    ) -> None:
        ...

    def create_adr_draft(
        self,
        project_id: str,
        module_id: str,
        *,
        diff_stat: str,
        findings_summary: Sequence[str],
        new_dependencies: Sequence[str],
    ) -> str:
        ...

    def freeze_contract(self, project_id: str, module_id: str, repo: Path) -> int:
        ...

    def promote_red_team(
        self,
        project_id: str,
        module_id: str,
        tests: Sequence[RedTeamTest],
    ) -> int:
        ...

    def save_forensic(
        self,
        project_id: str,
        module_order: int,
        attempt: int,
        forensic: VerifiedForensic | ForensicLite,
    ) -> None:
        ...

    def load_lessons(self, project_id: str, module_order: int) -> list[Lesson]:
        ...


class ForensicPort(Protocol):
    """Port for automated failure diagnostics and root-cause analysis."""

    async def analyze(
        self,
        project_id: str,
        module_id: str,
        *,
        repo: Path,
        findings_markdown: str,
        test_output_tail: str,
        previous_failed: Sequence[str],
    ) -> VerifiedForensic | None:
        ...


class SlicePort(Protocol):
    """Port for dynamic module decomposition and auto-slicing."""

    async def propose(
        self,
        project_id: str,
        module_id: str,
        reason: str,
    ) -> SliceProposal | None:
        ...

    def apply(
        self,
        project_id: str,
        proposal: SliceProposal,
        *,
        auto: bool,
    ) -> list[str]:
        ...


class NotifyPort(Protocol):
    """Port for system and desktop notifications."""

    def notify(self, notification: Notification) -> None:
        ...


@dataclass(frozen=True, slots=True)
class PushResult:
    """Outcome of pushing passed commits to remote repository with CI tracking."""

    pushed: bool
    ci_status: Literal["success", "failure", "pending", "unknown", "not_checked"]
    message: str


class PushPort(Protocol):
    """Port for pushing passed commits to remote origin."""

    async def push_after_pass(self, project_id: str, module_id: str) -> PushResult:
        ...


@dataclass(frozen=True, slots=True)
class RunServices:
    """Service container bundling all dependencies required by the run loop."""

    session_factory: sessionmaker[Session] | Callable[[], Session]
    fsm: FsmStore
    event_log: EventLog
    settings_for: Callable[[str], Settings]
    prompts: PromptPort
    preflight: PreflightPort
    git: GitPort
    worker: WorkerPort
    completion: CompletionPort
    verifier: VerifierPort
    maps: MapPort
    memory: MemoryPort
    forensic: ForensicPort
    slicer: SlicePort
    notify: NotifyPort
    push: PushPort
    clock: Callable[[], datetime]
    sleep: Callable[[float], Awaitable[None]]
    new_task_id: Callable[[], str]
