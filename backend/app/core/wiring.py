"""Wiring adapters connecting core run loop ports to concrete Gladron subsystems.

This module provides production adapters implementing the Protocols defined in
app.core.ports, wrapping PromptCompiler, preflight verification, RepoOps/Git hooks,
AdapterRegistry, CompletionDetector, Verifier/RegressionGate, MapManager,
BrainStore/ADRs/Telemetry, ForensicEngine, Slicer, and Notifier.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapManager, MapResult, publish_worker_map
from app.codemap.provider import CodeGraph
from app.core.config import Settings
from app.core.enums import ArrStatus, ModuleStatus
from app.core.errors import ExecError, NotFoundError
from app.core.event_log import EventLog
from app.core.fsm_store import FsmStore
from app.core.ids import new_id
from app.core.ports import (
    BranchInfo,
    CompletionPort,
    CompletionResult,
    ForensicPort,
    GitPort,
    MapPort,
    MemoryPort,
    NotifyPort,
    PreflightPort,
    PromptPort,
    PushPort,
    PushResult,
    RunServices,
    SlicePort,
    VerifierPort,
    WorkerPort,
)
from app.core.steps_push import GitPushAdapter
from app.db import models_core
from app.db.models_ext import Arr
from app.git.completion import CompletionDetector, CompletionSignal, drain_spool
from app.git.hooks import hook_status, install_hooks
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.git.webhook import GitEvent, ReplayCache
from app.git.worktree import RepoOps
from app.llm.contract_tests import ContractTestSet, load_contract_tests
from app.llm.contracts import current_freeze, freeze_contract
from app.llm.forensic import ForensicEngine, ForensicLite, VerifiedForensic
from app.llm.plan import module_view_from
from app.llm.preflight import AmbiguityChecker, PreflightReport, run_preflight
from app.llm.prompts import CompiledPrompt, FixReport, Lesson, PromptCompiler
from app.llm.slicer import SliceProposal, Slicer
from app.memory.adr import AdrService, draft_from_facts
from app.memory.brain_store import BrainStore
from app.memory.hook_engine import HookEngine
from app.memory.mirror import MirrorWriter
from app.memory.telemetry import TelemetryStore
from app.notify.base import CompositeNotifier, Notification, Notifier
from app.pipeline.gates.base import GateContext
from app.pipeline.gates.g2r_regression import RegressionCache, RegressionGate
from app.pipeline.gates.g6r_redteam import RedTeamPromoter, RedTeamTest
from app.pipeline.outer_loop import WorkflowSpec
from app.pipeline.report import VerificationOutcome, merge_outcomes
from app.pipeline.stack import detect_stack
from app.pipeline.verifier import Verifier, VerifyRequest
from app.techintel.tech_lock import TechLock
from app.workers.base import DispatchHandle, TaskPackage, WorkerPoll
from app.workers.registry import AdapterRegistry

logger = logging.getLogger(__name__)

__all__ = [
    "RealCompletionPort",
    "RealForensicPort",
    "RealGitPort",
    "RealMapPort",
    "RealMemoryPort",
    "RealNotifyPort",
    "RealPreflightPort",
    "RealPromptPort",
    "RealSlicePort",
    "RealVerifierPort",
    "RealWorkerPort",
    "build_run_services",
    "create_wired_completion_port",
]


class RealPromptPort(PromptPort):
    """Adapter delegating task and fix prompt compilation to PromptCompiler."""

    def __init__(self, compiler: PromptCompiler) -> None:
        self._compiler = compiler

    def task_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        preflight_notes: Sequence[str],
    ) -> CompiledPrompt:
        return self._compiler.build_task_prompt(
            project_id=project_id,
            module_id=module_id,
            attempt=attempt,
            preflight_notes=preflight_notes,
        )

    def fix_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        ladder_level: int,
        report: FixReport,
    ) -> CompiledPrompt:
        return self._compiler.build_fix_prompt(
            project_id=project_id,
            module_id=module_id,
            attempt=attempt,
            ladder_level=ladder_level,
            report=report,
        )


class RealPreflightPort(PreflightPort):
    """Adapter collecting project state and executing preflight gate P0."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        repo_for: Callable[[str], Path],
        brain_for: Callable[[str], BrainStore] | None = None,
        graph_for: Callable[[str], CodeGraph | None] = lambda _: None,
        tech_lock_for: Callable[[str], TechLock | None] = lambda _: None,
        contract_loader: Callable[[BrainStore, int], ContractTestSet | None] = load_contract_tests,
        ambiguity_checker: AmbiguityChecker | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._repo_for = repo_for
        self._brain_for = brain_for
        self._graph_for = graph_for
        self._tech_lock_for = tech_lock_for
        self._contract_loader = contract_loader
        self._ambiguity_checker = ambiguity_checker

    async def run(
        self,
        project_id: str,
        module_id: str,
        *,
        prompt_tokens: int,
    ) -> PreflightReport:
        with self._session_factory() as session:
            mod_row = session.get(models_core.Module, module_id)
            if mod_row is None:
                raise NotFoundError(f"Module {module_id} not found")
            mod_view = module_view_from(mod_row)
            mod_order = mod_row.order_index

            dep_links = (
                session.query(models_core.ModuleDependency)
                .filter(models_core.ModuleDependency.module_id == module_id)
                .all()
            )
            dep_ids = [d.depends_on_module_id for d in dep_links]
            dep_mods = (
                session.query(models_core.Module)
                .filter(models_core.Module.id.in_(dep_ids))
                .all()
            ) if dep_ids else []
            dependency_statuses = {d.id: d.status for d in dep_mods}

            open_arr_count = (
                session.query(Arr)
                .filter(
                    Arr.project_id == project_id,
                    Arr.status == ArrStatus.OPEN,
                )
                .count()
            )

        repo = self._repo_for(project_id)
        graph = self._graph_for(project_id)
        tech_lock = self._tech_lock_for(project_id)

        # Contracts and frozen files
        contract_freeze = current_freeze(self._session_factory, project_id)  # type: ignore[arg-type]  # type check workaround
        frozen_paths: tuple[str, ...] = (
            tuple(contract_freeze.files.keys()) if contract_freeze is not None else ()
        )

        contract_tests: ContractTestSet | None = None
        if self._brain_for is not None:
            brain = self._brain_for(project_id)
            contract_tests = self._contract_loader(brain, mod_order)

        report = await asyncio.to_thread(
            run_preflight,
            module=mod_view,
            dependency_statuses=dependency_statuses,
            graph=graph,
            repo=repo,
            tech_lock=tech_lock,
            contract_tests=contract_tests,
            frozen_paths=frozen_paths,
            open_arr_count=open_arr_count,
            prompt_tokens=prompt_tokens,
            budget_tokens=max(30000, prompt_tokens),
        )
        if self._ambiguity_checker is not None and self._ambiguity_checker.mode != "off":
            summary_lines = [mod_view.title, mod_view.description, *mod_view.acceptance_criteria]
            task_summary = "\n".join(line for line in summary_lines if line)
            extra_notes = await self._ambiguity_checker.check(project_id, task_summary)
            report = PreflightReport(
                passed=report.passed,
                findings=report.findings,
                advisory_notes=(*report.advisory_notes, *extra_notes),
                checks_run=(*report.checks_run, "ambiguity_checker"),
            )
        return report


class RealGitPort(GitPort):
    """Adapter managing Git worktrees, branches, checkpoints, merges, and brain commits."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        repo_for: Callable[[str], GitRepo],
        worktrees_dir_for: Callable[[str], Path] | None = None,
        secret_for: Callable[[str], str] | None = None,
        webhook_url_for: Callable[[str], str] | None = None,
        push_token_for: Callable[[str], str] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._repo_for = repo_for
        self._worktrees_dir_for = worktrees_dir_for
        self._secret_for = secret_for
        self._webhook_url_for = webhook_url_for
        self._push_token_for = push_token_for

    def prepare_branch(self, project_id: str, module_id: str) -> BranchInfo:
        with self._session_factory() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"Project {project_id} not found")
            mod = session.get(models_core.Module, module_id)
            if mod is None:
                raise NotFoundError(f"Module {module_id} not found")
            base_branch = proj.base_branch or "main"
            branch_name = mod.branch_name or f"gladron/mod-{mod.order_index}"
            mod_order = mod.order_index

        repo = self._repo_for(project_id)

        if not self.hooks_ok(project_id):
            self.install_hooks(project_id)

        base_head = self.head_of(project_id, base_branch)
        checkpoint_tag = f"gladron/chk-{mod_order}-0"

        # Ensure branch exists
        branches = repo.run("branch", "--list", branch_name).stdout.strip()
        if not branches:
            repo.run("branch", branch_name, base_head)

        # Ensure checkpoint tag exists
        tags = repo.run("tag", "-l", checkpoint_tag).stdout.strip()
        if not tags:
            repo.run("tag", checkpoint_tag, base_head)

        # Worktree destination
        if self._worktrees_dir_for is not None:
            base_wt = self._worktrees_dir_for(project_id)
        else:
            base_wt = repo.path.parent / ".gladron_worktrees" / project_id
        wt_dir = (base_wt / f"wt-{module_id}").resolve()
        wt_dir.parent.mkdir(parents=True, exist_ok=True)

        if wt_dir.exists():
            with contextlib.suppress(Exception):
                repo.run("worktree", "remove", "--force", str(wt_dir))
            with contextlib.suppress(Exception):
                repo.run("worktree", "prune")

        # Create attached worktree for branch_name so worker commits advance the branch
        repo.run("worktree", "add", str(wt_dir), branch_name)

        return BranchInfo(
            branch=branch_name,
            worktree=wt_dir,
            checkpoint_tag=checkpoint_tag,
            base_sha=base_head,
        )

    def head_of(self, project_id: str, branch: str) -> str:
        repo = self._repo_for(project_id)
        return repo.rev_parse(branch)

    def reset_to_checkpoint(self, project_id: str, module_id: str) -> str:
        with self._session_factory() as session:
            mod = session.get(models_core.Module, module_id)
            if mod is None:
                raise NotFoundError(f"Module {module_id} not found")
            branch_name = mod.branch_name or f"gladron/mod-{mod.order_index}"
            checkpoint_tag = f"gladron/chk-{mod.order_index}-0"

        repo = self._repo_for(project_id)
        repo.run("branch", "-f", branch_name, checkpoint_tag)

        # Reset worktree if attached
        if self._worktrees_dir_for is not None:
            base_wt = self._worktrees_dir_for(project_id)
        else:
            base_wt = repo.path.parent / ".gladron_worktrees" / project_id
        wt_dir = base_wt / f"wt-{module_id}"
        if wt_dir.exists():
            try:
                wt_repo = GitRepo(wt_dir)
                wt_repo.run("reset", "--hard", checkpoint_tag)
                wt_repo.run("clean", "-fd")
            except Exception as exc:
                logger.warning("Could not reset worktree %s: %s", wt_dir, exc)

        return repo.rev_parse(checkpoint_tag)

    def merge(
        self,
        project_id: str,
        module_id: str,
        *,
        strategy: Literal["ff-only", "squash"],
        message: str,
    ) -> str:
        with self._session_factory() as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"Project {project_id} not found")
            mod = session.get(models_core.Module, module_id)
            if mod is None:
                raise NotFoundError(f"Module {module_id} not found")
            base_branch = proj.base_branch or "main"
            branch_name = mod.branch_name or f"gladron/mod-{mod.order_index}"

        repo = self._repo_for(project_id)
        repo.run("checkout", base_branch)
        if strategy == "ff-only":
            repo.run("merge", "--ff-only", branch_name)
        else:
            repo.run("merge", "--squash", branch_name)
            repo.run("commit", "-m", message)

        return self.head_of(project_id, base_branch)

    def tag_passed(self, project_id: str, module_id: str, ref: str) -> None:
        with self._session_factory() as session:
            mod = session.get(models_core.Module, module_id)
            if mod is None:
                raise NotFoundError(f"Module {module_id} not found")
            mod_order = mod.order_index

        repo = self._repo_for(project_id)
        repo.run("tag", "-f", f"gladron/pass-{mod_order}", ref)

    def changed_files(self, project_id: str, base: str, head: str) -> list[str]:
        repo = self._repo_for(project_id)
        out = repo.run("diff", "--name-only", f"{base}..{head}").stdout.strip()
        return [f.strip() for f in out.splitlines() if f.strip()]

    def hooks_ok(self, project_id: str) -> bool:
        repo = self._repo_for(project_id)
        statuses = hook_status(repo)
        return len(statuses) > 0 and all(s.installed and s.managed for s in statuses)

    def install_hooks(self, project_id: str) -> None:
        repo = self._repo_for(project_id)
        secret = (
            self._secret_for(project_id)
            if self._secret_for is not None
            else "gladron_hook_secret_min_32_characters_long"
        )
        webhook_url = (
            self._webhook_url_for(project_id)
            if self._webhook_url_for is not None
            else "http://127.0.0.1:8000/api/webhooks/git-event"
        )
        push_token = (
            self._push_token_for(project_id)
            if self._push_token_for is not None
            else "gladron_push_token_min_32_characters_long"
        )
        install_hooks(
            repo,
            project_id=project_id,
            webhook_url=webhook_url,
            secret=secret,
            push_token=push_token,
        )

    def commit_brain_files(
        self,
        project_id: str,
        files: Mapping[str, str],
        message: str,
    ) -> str | None:
        if not files:
            return None

        repo = self._repo_for(project_id)
        with self._session_factory() as session:
            proj = session.get(models_core.Project, project_id)
            base_branch = proj.base_branch if proj is not None and proj.base_branch else "main"

        temp_wt_parent = repo.path.parent / ".gladron_worktrees"
        temp_wt_name = f"brain_wt_{uuid.uuid4().hex[:8]}"
        temp_wt_dir = temp_wt_parent / temp_wt_name
        temp_wt_parent.mkdir(parents=True, exist_ok=True)

        repo_ops = RepoOps(repo)
        try:
            repo_ops.create_worktree(base_branch, temp_wt_parent, name=temp_wt_name)
            wt_repo = GitRepo(temp_wt_dir)
            for rel_path, content in files.items():
                target_path = temp_wt_dir / rel_path
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_text(content, encoding="utf-8")

            wt_repo.run("add", "-A")
            diff_res = wt_repo.run("diff", "--cached", "--quiet", check=False)
            if diff_res.returncode == 0:
                return None

            wt_repo.run("commit", "-m", message)
            new_sha = wt_repo.rev_parse("HEAD")
            repo.run("branch", "-f", base_branch, new_sha)
            return new_sha
        finally:
            repo_ops.remove_worktree(temp_wt_dir)


class RealWorkerPort(WorkerPort):
    """Adapter dispatching tasks via AdapterRegistry with fallback and poll/cancel management."""

    def __init__(self, registry: AdapterRegistry) -> None:
        self._registry = registry

    async def dispatch(self, task: TaskPackage) -> tuple[str, DispatchHandle]:
        adapter, handle = await self._registry.dispatch_with_fallback(
            task,
            max_infra_retries=0,
        )
        return adapter.name, handle

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        adapter = self._registry._adapters.get(handle.adapter)
        if adapter is None:
            raise ExecError(f"adapter {handle.adapter} not found in registry")
        return await adapter.poll(handle)

    async def cancel(self, handle: DispatchHandle) -> None:
        adapter = self._registry._adapters.get(handle.adapter)
        if adapter is not None:
            await adapter.cancel(handle)


class RealCompletionPort(CompletionPort):
    """Adapter monitoring filesystem and Git completion signals with periodic background spool draining."""

    def __init__(
        self,
        *,
        detector: CompletionDetector,
        repo_for: Callable[[str], GitRepo],
        secret_for: Callable[[str], str] = lambda _: "gladron_hook_secret_min_32_characters_long",
        poll_interval_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._detector = detector
        self._repo_for = repo_for
        self._secret_for = secret_for
        self._poll_interval_s = poll_interval_s
        self._clock = clock

        self._signals: dict[str, list[CompletionSignal]] = {}
        self._stalled: dict[str, bool] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._bg_tasks: dict[str, asyncio.Task[None]] = {}
        self._replay: ReplayCache = ReplayCache()
        self._lock = threading.Lock()

    def record_signal(self, signal: CompletionSignal) -> None:
        with self._lock:
            sigs = self._signals.setdefault(signal.project_id, [])
            sigs.append(signal)
            ev = self._events.get(signal.project_id)
            if ev is not None:
                ev.set()

    def record_stall(self, project_id: str, module_order: int, attempt: int) -> None:
        with self._lock:
            self._stalled[project_id] = True
            ev = self._events.get(project_id)
            if ev is not None:
                ev.set()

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
        self.unwatch(project_id)
        with self._lock:
            self._signals[project_id] = []
            self._stalled[project_id] = False
            self._events[project_id] = asyncio.Event()
            self._cancel_events[project_id] = asyncio.Event()

        self._detector.watch(
            project_id=project_id,
            worktree=worktree,
            module_order=module_order,
            attempt=attempt,
            branch=branch,
            baseline_sha=baseline_sha,
        )

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._poll_loop(project_id))
            self._bg_tasks[project_id] = task
        except RuntimeError as exc:
            logger.debug("No running loop to schedule poll loop: %s", exc)

    async def _poll_loop(self, project_id: str) -> None:
        try:
            repo = self._repo_for(project_id)
            common_dir = repo.git_common_dir()
            secret = self._secret_for(project_id)
            while True:
                await asyncio.sleep(self._poll_interval_s)
                try:
                    events = await asyncio.to_thread(
                        drain_spool,
                        common_dir,
                        secret=secret,
                        project_id=project_id,
                        now=self._clock(),
                        replay=self._replay,
                    )
                    for ev in events:
                        self._detector.feed_git_event(ev)
                except Exception as exc:
                    logger.debug("Error draining spool for %s: %s", project_id, exc)

                try:
                    self._detector.tick()
                except Exception as exc:
                    logger.debug("Error ticking detector for %s: %s", project_id, exc)
        except asyncio.CancelledError:
            return

    def unwatch(self, project_id: str) -> None:
        task = self._bg_tasks.pop(project_id, None)
        if task is not None and not task.done():
            task.cancel()
        self._detector.unwatch(project_id)

    async def wait(self, project_id: str, *, timeout_s: float) -> CompletionResult:
        with self._lock:
            sig_event = self._events.setdefault(project_id, asyncio.Event())
            cancel_event = self._cancel_events.setdefault(project_id, asyncio.Event())

        wait_sig = asyncio.create_task(sig_event.wait())
        wait_cancel = asyncio.create_task(cancel_event.wait())

        done, pending = await asyncio.wait(
            [wait_sig, wait_cancel],
            timeout=timeout_s,
            return_when=asyncio.FIRST_COMPLETED,
        )

        for p in pending:
            p.cancel()

        if cancel_event.is_set():
            return CompletionResult(kind="cancelled", commit_sha=None, signals=())

        if not done:
            return CompletionResult(kind="timeout", commit_sha=None, signals=())

        with self._lock:
            if self._stalled.get(project_id, False):
                return CompletionResult(kind="stalled", commit_sha=None, signals=())
            sigs = tuple(self._signals.get(project_id, []))
            commit_sha = sigs[-1].commit_sha if sigs else None
            return CompletionResult(kind="signal", commit_sha=commit_sha, signals=sigs)

    def cancel_wait(self, project_id: str) -> None:
        with self._lock:
            cancel_event = self._cancel_events.get(project_id)
            if cancel_event is not None:
                cancel_event.set()

    def feed_git_event(self, event: GitEvent) -> None:
        """Forward a verified Git post-commit webhook event into the CompletionDetector."""
        self._detector.feed_git_event(event)


def create_wired_completion_port(
    *,
    repo_for: Callable[[str], GitRepo],
    secret_for: Callable[[str], str] = lambda _: "gladron_hook_secret_min_32_characters_long",
    poll_interval_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    quiescence_s: float = 20.0,
    stall_timeout_s: float = 2700.0,
) -> tuple[CompletionDetector, RealCompletionPort]:
    """Build a CompletionDetector and RealCompletionPort whose signal/stall callbacks are wired."""
    port_holder: list[RealCompletionPort] = []

    def _on_signal(signal: CompletionSignal) -> None:
        if port_holder:
            port_holder[0].record_signal(signal)

    def _on_probe(_project_id: str, _module_order: int) -> None:
        logger.debug("CompletionDetector quiescence probe for %s mod=%d", _project_id, _module_order)

    def _on_stall(project_id: str, module_order: int, attempt: int) -> None:
        if port_holder:
            port_holder[0].record_stall(project_id, module_order, attempt)

    detector = CompletionDetector(
        on_signal=_on_signal,
        on_probe=_on_probe,
        on_stall=_on_stall,
        clock=clock,
        quiescence_s=quiescence_s,
        stall_timeout_s=stall_timeout_s,
    )
    port = RealCompletionPort(
        detector=detector,
        repo_for=repo_for,
        secret_for=secret_for,
        poll_interval_s=poll_interval_s,
        clock=clock,
    )
    port_holder.append(port)
    return detector, port


class RealVerifierPort(VerifierPort):
    """Adapter executing verification pipeline gates and full regression on milestone heads."""

    def __init__(
        self,
        *,
        verifier: Verifier,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        repo_for: Callable[[str], GitRepo],
        contract_loader: Callable[[int], ContractTestSet | None] = lambda _: None,
        graph_for: Callable[[str], CodeGraph | None] = lambda _: None,
        cache: RegressionCache | None = None,
    ) -> None:
        self._verifier = verifier
        self._session_factory = session_factory
        self._repo_for = repo_for
        self._contract_loader = contract_loader
        self._graph_for = graph_for
        self._cache = cache

    async def verify(self, request: VerifyRequest) -> VerificationOutcome:
        return await self._verifier.verify(request)

    async def full_regression(self, project_id: str) -> VerificationOutcome:
        repo = self._repo_for(project_id)
        with self._session_factory() as session:
            proj = session.get(models_core.Project, project_id)
            base_branch = proj.base_branch if proj is not None and proj.base_branch else "main"
            base_head = repo.rev_parse(base_branch)

            modules = (
                session.query(models_core.Module)
                .filter(
                    models_core.Module.project_id == project_id,
                    models_core.Module.status == ModuleStatus.PASSED,
                )
                .order_by(models_core.Module.order_index.asc())
                .all()
            )
            if not modules:
                return VerificationOutcome(
                    passed=True,
                    gate_results=(),
                    findings=(),
                    fingerprint="",
                    duration_ms=0,
                    degraded_gates=(),
                    flaky_tests=(),
                    impacted_modules=(),
                )

            last_mod = modules[-1]
            last_mod_view = module_view_from(last_mod)
            mod_ids = [m.id for m in modules]
            all_files = (
                session.query(models_core.ModuleFile)
                .filter(models_core.ModuleFile.module_id.in_(mod_ids))
                .all()
            )
            file_to_module = {f.path: f.module_id for f in all_files}

        graph = self._graph_for(project_id)
        regression_gate = RegressionGate(
            session_factory=self._session_factory,
            contract_loader=self._contract_loader,
            cache=self._cache,
            milestone_every=1,  # Ensures milestone=True runs tests for all prior modules
        )

        settings = self._verifier.settings_for(project_id)
        policy = self._verifier.policy_for(project_id)
        tech_lock = self._verifier.tech_lock_for(project_id)
        stack_info = detect_stack(repo.path, python=None)
        runner = self._verifier.runner_factory(cwd=repo.path, timeout_s=settings.verify_timeout_seconds)

        ctx = GateContext(
            project_id=project_id,
            module=last_mod_view,
            attempt=1,
            worktree=repo.path,
            base_ref=base_head,
            head_sha=base_head,
            settings=settings,
            policy=policy,
            frozen_files={},
            contract_tests=None,
            graph=graph,
            file_to_module=file_to_module,
            allowed_dependencies=frozenset(last_mod_view.allowed_dependencies),
            tech_lock=tech_lock,
            stack=stack_info,
            run=runner,
            progress=lambda msg: None,
            git=repo,
            now=lambda: datetime.now(UTC),
        )

        gate_outcome = await asyncio.to_thread(regression_gate.run, ctx)
        return merge_outcomes([gate_outcome], duration_ms=gate_outcome.duration_ms)


class RealMapPort(MapPort):
    """Adapter ensuring code map freshness and triggering post-merge refreshes."""

    def __init__(
        self,
        map_manager: MapManager,
        *,
        repo_for: Callable[[str], Path],
    ) -> None:
        self._map_manager = map_manager
        self._repo_for = repo_for

    async def ensure_fresh(self, project_id: str, *, base_head: str) -> MapResult:
        repo = self._repo_for(project_id)
        return await self._map_manager.ensure_fresh(project_id, repo=repo, checkout=repo, base_head=base_head)

    async def refresh_after_merge(self, project_id: str, *, new_head: str) -> None:
        repo = self._repo_for(project_id)
        await self._map_manager.ensure_fresh(project_id, repo=repo, checkout=repo, base_head=new_head)

    async def publish_to_worktree(
        self,
        project_id: str,
        *,
        worktree: Path,
        trusted_dir: Path,
    ) -> Path | None:
        """Publish cached trusted code map outputs into an isolated worker worktree."""
        repo = self._repo_for(project_id)
        if worktree == repo:
            return None
        if not (trusted_dir / "graph.json").is_file():
            return None
        return await asyncio.to_thread(publish_worker_map, trusted_dir, worktree)


class RealMemoryPort(MemoryPort):
    """Adapter coordinating brain memory artifacts, ADRs, telemetry, and contract freezes."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        brain_for: Callable[[str], BrainStore],
        repo_for: Callable[[str], Path],
        mirror_writer: MirrorWriter | None = None,
        hook_engine: HookEngine | None = None,
        telemetry_store: TelemetryStore | None = None,
        adr_service: AdrService | None = None,
        promoter: RedTeamPromoter | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._brain_for = brain_for
        self._repo_for = repo_for
        self._mirror_writer = mirror_writer
        self._hook_engine = hook_engine
        self._telemetry_store = telemetry_store
        self._adr_service = adr_service
        self._promoter = promoter

    def refresh_mirror(self, project_id: str, module_id: str) -> None:
        if self._mirror_writer is not None:
            inputs = self._mirror_writer.build_inputs(project_id)
            self._mirror_writer.write(project_id, inputs)

    def on_module_end(self, project_id: str, module_id: str) -> list[str]:
        if self._hook_engine is not None:
            return self._hook_engine.on_module_end(project_id, module_id)
        return []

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
        if self._telemetry_store is not None:
            self._telemetry_store.record_attempt(
                project_id=project_id,
                module_id=module_id,
                attempt_number=attempt_number,
                template_version=template_version,
                ladder_level=ladder_level,
                sections=sections,
                adapter=adapter,
            )

    def finalize_telemetry(
        self,
        project_id: str,
        module_id: str,
        *,
        passed: bool,
        attempts_to_pass: int | None,
    ) -> None:
        if self._telemetry_store is not None:
            self._telemetry_store.finalize(
                project_id=project_id,
                module_id=module_id,
                passed=passed,
                attempts_to_pass=attempts_to_pass,
            )

    def create_adr_draft(
        self,
        project_id: str,
        module_id: str,
        *,
        diff_stat: str,
        findings_summary: Sequence[str],
        new_dependencies: Sequence[str],
    ) -> str:
        with self._session_factory() as session:
            mod = session.get(models_core.Module, module_id)
            if mod is None:
                raise NotFoundError(f"Module {module_id} not found")
            order_index = mod.order_index
            title = mod.title

        key = f"ADR-{order_index:03d}"
        doc = draft_from_facts(
            key=key,
            module_order=order_index,
            module_title=title,
            diff_stat=diff_stat,
            decisions=(),
            findings_summary=findings_summary,
            new_dependencies=new_dependencies,
            on=datetime.now(UTC).date(),
        )
        if self._adr_service is not None:
            self._adr_service.create(project_id, doc)
        return key

    def freeze_contract(self, project_id: str, module_id: str, repo: Path) -> int:
        with self._session_factory() as session:
            mod = session.get(models_core.Module, module_id)
            patterns = mod.allowed_paths if mod is not None and mod.allowed_paths else ["**/*"]

        view = freeze_contract(
            self._session_factory,  # type: ignore[arg-type]  # type check workaround
            project_id,
            module_id,
            repo,
            patterns=patterns,
        )
        return view.contract_version

    def promote_red_team(
        self,
        project_id: str,
        module_id: str,
        tests: Sequence[RedTeamTest],
    ) -> int:
        if self._promoter is not None:
            with self._session_factory() as session:
                mod = session.get(models_core.Module, module_id)
                order = mod.order_index if mod is not None else 1
            brain = self._brain_for(project_id)
            promoted = self._promoter.promote(brain, order, tests)
            return len(promoted)
        return 0

    def save_forensic(
        self,
        project_id: str,
        module_order: int,
        attempt: int,
        forensic: VerifiedForensic | ForensicLite,
    ) -> None:
        brain = self._brain_for(project_id)
        rel = f"forensics/mod-{module_order}-att-{attempt}.json"
        data = (
            forensic.model_dump()
            if hasattr(forensic, "model_dump")
            else (forensic.__dict__ if hasattr(forensic, "__dict__") else str(forensic))
        )
        brain.write_text(rel, json.dumps(data, indent=2))

    def load_lessons(self, project_id: str, module_order: int) -> list[Lesson]:
        brain = self._brain_for(project_id)
        if not brain.exists("Lessons.md"):
            return []
        text = brain.read_text("Lessons.md")
        lines = [line.strip("- ").strip() for line in text.splitlines() if line.strip().startswith("- ")]
        return [Lesson(attempt=module_order, text=line) for line in lines]


class RealForensicPort(ForensicPort):
    """Adapter delegating forensic diagnostic analysis to ForensicEngine."""

    def __init__(self, engine: ForensicEngine) -> None:
        self._engine = engine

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
        return await self._engine.analyze(
            project_id=project_id,
            repo=repo,
            findings_markdown=findings_markdown,
            test_output_tail=test_output_tail,
            previous_failed_approaches=previous_failed,
        )


class RealSlicePort(SlicePort):
    """Adapter delegating module decomposition and plan application to Slicer."""

    def __init__(self, slicer: Slicer) -> None:
        self._slicer = slicer

    async def propose(
        self,
        project_id: str,
        module_id: str,
        reason: str,
    ) -> SliceProposal | None:
        return await self._slicer.propose(project_id, module_id, reason)

    def apply(
        self,
        project_id: str,
        proposal: SliceProposal,
        *,
        auto: bool,
    ) -> list[str]:
        return self._slicer.apply(project_id, proposal, actor=None, auto_slice=auto)


class RealNotifyPort(NotifyPort):
    """Adapter delegating notification delivery to CompositeNotifier."""

    def __init__(self, notifier: Notifier | CompositeNotifier) -> None:
        self._notifier = notifier

    def notify(self, notification: Notification) -> None:
        self._notifier.notify(notification)


def build_run_services(
    *,
    session_factory: sessionmaker[Session] | Callable[[], Session],
    fsm: FsmStore,
    event_log: EventLog,
    settings_for: Callable[[str], Settings],
    prompts: PromptPort | PromptCompiler,
    preflight: PreflightPort,
    git: GitPort,
    worker: WorkerPort | AdapterRegistry,
    completion: CompletionPort | CompletionDetector,
    verifier: VerifierPort | Verifier,
    maps: MapPort | MapManager,
    memory: MemoryPort,
    forensic: ForensicPort | ForensicEngine,
    slicer: SlicePort | Slicer,
    notify: NotifyPort | CompositeNotifier | Notifier,
    push: PushPort | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    new_task_id: Callable[[], str] = new_id,
    # Extra helpers for default push adapter
    repo_for: Callable[[str], GitRepo] | None = None,
    pusher_for: Callable[[GitRepo], GladronPusher] | None = None,
    tech_lock_for: Callable[[str], TechLock | None] | None = None,
    workflow_spec_for: Callable[[str], WorkflowSpec | None] | None = None,
    ci_status: (
        Callable[[str, str], Awaitable[Literal["success", "failure", "pending", "unknown"]]] | None
    ) = None,
    base_branch_for: Callable[[str], str] | None = None,
    graph_for: Callable[[str], CodeGraph | None] | None = None,
    contract_loader: Callable[[int], ContractTestSet | None] | None = None,
) -> RunServices:
    """Build and bundle RunServices with production adapters over real subsystems."""
    resolved_prompts: PromptPort = (
        RealPromptPort(prompts) if isinstance(prompts, PromptCompiler) else prompts
    )

    resolved_worker: WorkerPort = (
        RealWorkerPort(worker) if isinstance(worker, AdapterRegistry) else worker
    )

    resolved_completion: CompletionPort
    if isinstance(completion, CompletionDetector):
        if repo_for is None:
            raise ExecError("repo_for required to wrap CompletionDetector in RealCompletionPort")
        resolved_completion = RealCompletionPort(
            detector=completion,
            repo_for=repo_for,
        )
    else:
        resolved_completion = completion

    resolved_verifier: VerifierPort
    if isinstance(verifier, Verifier):
        if repo_for is None:
            raise ExecError("repo_for required to wrap Verifier in RealVerifierPort")
        resolved_verifier = RealVerifierPort(
            verifier=verifier,
            session_factory=session_factory,
            repo_for=repo_for,
            contract_loader=contract_loader if contract_loader is not None else (lambda order: None),
            graph_for=graph_for if graph_for is not None else (lambda _: None),
        )
    else:
        resolved_verifier = verifier

    resolved_maps: MapPort
    if isinstance(maps, MapManager):
        if repo_for is None:
            raise ExecError("repo_for required to wrap MapManager in RealMapPort")
        resolved_maps = RealMapPort(
            maps,
            repo_for=lambda pid: repo_for(pid).path,
        )
    else:
        resolved_maps = maps

    resolved_forensic: ForensicPort = (
        RealForensicPort(forensic) if isinstance(forensic, ForensicEngine) else forensic
    )

    resolved_slicer: SlicePort = (
        RealSlicePort(slicer) if isinstance(slicer, Slicer) else slicer
    )

    resolved_notify: NotifyPort = (
        notify if isinstance(notify, RealNotifyPort) else RealNotifyPort(notify)  # type: ignore[arg-type]  # type check workaround
    )

    resolved_push: PushPort
    if push is not None:
        resolved_push = push
    elif (
        repo_for is not None
        and pusher_for is not None
        and tech_lock_for is not None
        and workflow_spec_for is not None
        and base_branch_for is not None
    ):
        resolved_push = GitPushAdapter(
            repo_for=repo_for,
            pusher_for=pusher_for,
            settings_for=settings_for,
            tech_lock_for=tech_lock_for,
            workflow_spec_for=workflow_spec_for,
            ci_status=ci_status,
            brain_commit=git.commit_brain_files,
            base_branch_for=base_branch_for,
            sleep=sleep,
        )
    else:
        class _NoOpPush(PushPort):
            async def push_after_pass(self, project_id: str, module_id: str) -> PushResult:
                return PushResult(pushed=False, ci_status="not_checked", message="push disabled")

        resolved_push = _NoOpPush()

    return RunServices(
        session_factory=session_factory,
        fsm=fsm,
        event_log=event_log,
        settings_for=settings_for,
        prompts=resolved_prompts,
        preflight=preflight,
        git=git,
        worker=resolved_worker,
        completion=resolved_completion,
        verifier=resolved_verifier,
        maps=resolved_maps,
        memory=memory,
        forensic=resolved_forensic,
        slicer=resolved_slicer,
        notify=resolved_notify,
        push=resolved_push,
        clock=clock,
        sleep=sleep,
        new_task_id=new_task_id,
    )
