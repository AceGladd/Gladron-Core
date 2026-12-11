"""Composition root and production runtime assembly for Gladron Core (M12.4)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import signal
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, cast

from fastapi import FastAPI
from sqlalchemy.orm import Session, sessionmaker

from app import hygiene
from app.api.builder import build_builder_router
from app.api.chats import build_chats_router
from app.api.codemap import build_codemap_router
from app.api.control import build_control_router
from app.api.doctor import build_doctor_router
from app.api.flight_log import build_flight_log_router, install_flight_log_middleware
from app.api.google_pro import build_google_pro_router
from app.api.harness import build_harness_router
from app.api.llm import build_llm_router
from app.api.memory import build_memory_router
from app.api.planning import build_planning_router
from app.api.prompt_studio import build_prompt_studio_router
from app.api.static import build_static_router
from app.api.system import build_system_router
from app.api.techintel import build_techintel_router
from app.api.vault import build_vault_router
from app.api.verification import build_verification_router
from app.api.workers import build_workers_router
from app.api.workspace import build_workspace_router
from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.fitness import ArchitectureRules, load_architecture
from app.codemap.freshness import MapManager, trusted_map_dir
from app.codemap.graphify_provider import GraphifyProvider, load_facts
from app.codemap.pointer import CodeMapPointerProvider, RepoMapSectionProvider
from app.codemap.provider import CodeGraph, GraphSummary
from app.codemap.registry import ProviderRegistry
from app.codemap.selection import InterfaceSkeletonProvider
from app.codemap.service import CodeMapService
from app.core.auth import RateLimiter, TokenAuth
from app.core.autobuild import AutonomousBuildService
from app.core.config import (
    DataDirs,
    ExecutionMode,
    Settings,
    load_policy,
    save_settings,
)
from app.core.enums import AdrStatus, GateId, RunState
from app.core.errors import ConfigError, GladronError, NotFoundError, VaultUnavailableError
from app.core.event_log import EventBus, EventLog, EventRecord
from app.core.flight_log import NATIVE_DESKTOP_LOG_FILENAME, FlightRecorder
from app.core.fsm_store import FsmStore
from app.core.orchestrator import HaltReporter, Orchestrator
from app.core.paths import resolve_within
from app.core.ports import GitPort, RunServices
from app.core.project_builder import ProjectBuilderService
from app.core.recovery import (
    RecoveryPorts,
    reconcile_all,
)
from app.core.redactor import Redactor
from app.core.security import SecretVault
from app.core.state_machine import is_terminal
from app.core.task_loop import AutonomousTaskLoop
from app.core.types import ProbeResult
from app.core.wiring import (
    RealGitPort,
    RealMemoryPort,
    RealPreflightPort,
    build_run_services,
    create_wired_completion_port,
)
from app.core.workspace import WorkspaceRoots
from app.db.migrate import run_migrations
from app.db.models_core import Project
from app.db.models_ext import CodeMapState
from app.db.session import make_engine, make_session_factory
from app.doctor.checks_core import core_checks
from app.doctor.checks_project import ProjectDeps, project_checks
from app.doctor.checks_tools import ToolDeps, tool_checks
from app.doctor.deep_scan import DeepScanManager, DeepScanRunView
from app.doctor.engine import (
    Check,
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorEngine,
    DoctorReport,
    FunctionCheck,
    ToolRunner,
    default_tool_runner,
)
from app.git.completion import drain_spool as git_drain_spool
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.git.webhook import GitEvent, ReplayCache, build_webhook_router
from app.git.worktree import RepoOps
from app.harness.diff_reviewer import CrossModelDiffReviewer, ProviderMapReviewClient
from app.harness.engine import HarnessEngine
from app.llm.contract_tests import ContractTestGenerator, load_contract_tests
from app.llm.contracts import ArrService
from app.llm.decomposer import Decomposer
from app.llm.execution_mode import list_available_cli_providers
from app.llm.factory import (
    PROVIDER_BRANDS,
    build_providers,
    load_routes_from_db,
    load_settings_from_db,
    make_execution_mode_default_routes_fn,
)
from app.llm.forensic import ForensicEngine
from app.llm.inception import InceptionPipeline
from app.llm.inception_interview import DecisionStore
from app.llm.inception_stack import StackChallenger
from app.llm.preflight import AmbiguityChecker
from app.llm.prompts import PromptCompiler
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, RouterLLMClient
from app.llm.slicer import Slicer
from app.llm.types import ProviderClient
from app.main import create_app
from app.memory.adr import AdrService, EnforceRules, merge_enforce
from app.memory.brain_store import BrainStore, make_brain_for
from app.memory.context_builder import ContextBuilder, ContextSectionProvider
from app.memory.global_rules import global_rules_path
from app.memory.hook_engine import HookEngine
from app.memory.jobs import DailyFlush, JobScheduler, KnowledgeCompiler
from app.memory.llm_protocol import LLMClient
from app.memory.mirror import MirrorWriter
from app.memory.proposals import ProposalService
from app.memory.providers import default_providers
from app.memory.telemetry import TelemetryStore
from app.notify.base import CompositeNotifier, Notifier
from app.notify.toast import WindowsToastNotifier
from app.pipeline.gates.base import Gate, make_runner
from app.pipeline.gates.g7_ui import BaselineStore
from app.pipeline.gates.registry import GateDeps, build_default_gates
from app.pipeline.stack import EnvPreparer
from app.pipeline.verifier import Verifier
from app.techintel.docs_pack import DocsCache, TechLockProvider
from app.techintel.flow import DependencyFlow, LiveMetadataSource, MetadataSource
from app.techintel.quarantine import Quarantine
from app.techintel.radar import TechRadar
from app.techintel.registries.base import RegistryClient
from app.techintel.resolver import ResolveContext
from app.techintel.tech_lock import TechLock, load_lock
from app.workers.base import WorkerAdapter
from app.workers.builtin_clis import register_builtin_cli_adapters
from app.workers.custom_cli_store import load_custom_cli_manifests
from app.workers.generic_cli import GenericCliAdapter
from app.workers.registry import AdapterRegistry

logger = logging.getLogger(__name__)

_ALLOWED_LOOPBACKS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})


def _assert_loopback(host: str) -> None:
    if host not in _ALLOWED_LOOPBACKS:
        raise ConfigError("the API may only bind to loopback")


@dataclass(frozen=True, slots=True)
class RuntimeOverrides:
    """Configurable dependency overrides for unit, contract, and end-to-end testing."""

    provider_clients: Mapping[str, ProviderClient] | None = None
    adapters: Mapping[str, WorkerAdapter] | None = None
    metadata_source: MetadataSource | None = None
    notifier: Notifier | None = None
    gate_overrides: Mapping[GateId, Gate] | None = None
    tool_runner: ToolRunner | None = None
    sleep: Callable[[float], Awaitable[None]] | None = None
    clock: Callable[[], datetime] | None = None
    token: str | None = None
    frontend_dist: Path | None = None


DEFAULT_OVERRIDES: Final[RuntimeOverrides] = RuntimeOverrides()


@dataclass(frozen=True, slots=True)
class Runtime:
    """Assembled runtime bundle holding initialized application and core subsystems."""

    app: FastAPI
    token_auth: TokenAuth
    services: RunServices
    orchestrator: Orchestrator
    session_factory: sessionmaker[Session]
    dirs: DataDirs
    settings: Settings
    doctor_runner: Callable[[bool, Sequence[str] | None], DoctorReport]
    job_scheduler: JobScheduler | None = None


class _LateBoundBrainLLMClient(LLMClient):
    """Late-bound LLMClient delegating Brain background jobs to the live LLMRouter."""

    def __init__(self) -> None:
        self._router: LLMRouter | None = None
        self._session_factory: sessionmaker[Session] | None = None

    def bind(self, router: LLMRouter, session_factory: sessionmaker[Session]) -> None:
        self._router = router
        self._session_factory = session_factory

    def _resolve_project_id(self) -> str:
        if self._session_factory is not None:
            try:
                with self._session_factory() as session:
                    proj = session.query(Project).order_by(Project.created_at.desc()).first()
                    if proj is not None:
                        return proj.id
            except Exception as exc:
                logger.debug("Unable to resolve project for brain LLM client: %s", exc)
        return "default"

    async def complete(
        self,
        *,
        purpose: str,
        system: str,
        user: str,
        max_tokens: int = 1000,
    ) -> str:
        if self._router is None:
            raise ConfigError("Brain LLM client is not bound to an LLMRouter")
        client = RouterLLMClient(self._router, project_id=self._resolve_project_id())
        target_purpose = "summarize" if purpose == "chat" else purpose
        return await client.complete(
            purpose=target_purpose,
            system=system,
            user=user,
            max_tokens=max_tokens,
        )


class _DefaultHaltReporter(HaltReporter):
    """Default halt report writer saving structured Markdown diagnostic reports to the project Brain."""

    def __init__(self, brain_for: Callable[[str], BrainStore]) -> None:
        self._brain_for = brain_for

    async def write(
        self,
        project_id: str,
        module_id: str,
        reason: str,
    ) -> str:
        brain = self._brain_for(project_id)
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S_%fZ")
        rel_path = f"halt-reports/mod-{module_id}-{ts}.md"
        from app.core.halt_report import default_suggestions_for

        halt_kind: Literal["max_attempts", "stalled", "policy", "infra"] = (
            "stalled"
            if "stall" in reason.lower()
            else "policy"
            if "policy" in reason.lower()
            else "infra"
            if "infra" in reason.lower()
            else "max_attempts"
        )
        suggestions = default_suggestions_for(halt_kind, has_repeated_fingerprints=False)
        bullets = "\n".join(f"- {s}" for s in suggestions)
        content = (
            f"# Halt Report: Module {module_id}\n\n"
            f"- **Reason**: {reason}\n"
            f"- **Timestamp**: {datetime.now(UTC).isoformat()}\n"
            f"- **Project**: {project_id}\n\n"
            f"## Suggested Next Steps\n\n{bullets}\n"
        )
        brain.write_text(rel_path, content)
        return rel_path


class _DefaultRecoveryPorts(RecoveryPorts):
    """Crash recovery ports querying real repository branches and filesystem structures."""

    def __init__(
        self,
        dirs: DataDirs,
        git_port: GitPort,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session] | None = None,
        secret_for: Callable[[str], str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dirs = dirs
        self._git_port = git_port
        self._session_factory = (
            session_factory
            if session_factory is not None
            else getattr(git_port, "_session_factory", None)
        )
        self._secret_for = (
            secret_for
            if secret_for is not None
            else getattr(git_port, "_secret_for", None)
        )
        self._clock = clock
        self._replay = ReplayCache()

    def orphan_worktrees(self, project_id: str) -> list[Path]:
        wt_root = self._dirs.worktrees
        if not wt_root.is_dir():
            return []

        current_mod_id: str | None = None
        if self._session_factory is not None:
            with self._session_factory() as session:
                proj = session.get(Project, project_id)
                if proj is not None:
                    current_mod_id = proj.current_module_id

        active_names: set[str] = set()
        if current_mod_id is not None:
            active_names.update({
                f"{project_id}-{current_mod_id}",
                f"{project_id}_{current_mod_id}",
                f"{project_id}-wt-{current_mod_id}",
                f"{project_id}_wt-{current_mod_id}",
                f"wt-{current_mod_id}",
                current_mod_id,
            })

        orphans: list[Path] = []
        for child in sorted(wt_root.iterdir()):
            if not child.is_dir():
                continue
            if not child.name.startswith(project_id):
                continue
            if child.name == project_id:
                for sub in sorted(child.iterdir()):
                    if not sub.is_dir():
                        continue
                    if current_mod_id is not None and sub.name in active_names:
                        continue
                    orphans.append(sub)
                continue
            if current_mod_id is not None and child.name in active_names:
                continue
            orphans.append(child)
        return orphans

    def remove_worktree(self, project_id: str, path: Path) -> bool:
        _ = project_id
        resolved = resolve_within(path, [self._dirs.worktrees])
        if resolved == self._dirs.worktrees.resolve():
            return False
        return hygiene.remove_tree_with_retry(resolved, allowed_root=self._dirs.worktrees)

    def orphan_quarantine_dirs(self) -> list[Path]:
        q_root = self._dirs.tools / "quarantine"
        if not q_root.is_dir():
            return []
        cutoff = self._clock().timestamp() - 3600.0
        orphans: list[Path] = []
        for child in sorted(q_root.iterdir()):
            if not child.is_dir():
                continue
            try:
                mtime = child.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                orphans.append(child)
        return orphans

    def remove_dir(self, path: Path) -> bool:
        q_root = self._dirs.tools / "quarantine"
        resolved = resolve_within(path, [q_root])
        if resolved == q_root.resolve():
            return False
        return hygiene.remove_tree_with_retry(resolved, allowed_root=q_root)

    def branch_head(self, project_id: str, branch: str) -> str | None:
        try:
            return self._git_port.head_of(project_id, branch)
        except Exception:
            return None

    def drain_spool(self, project_id: str) -> list[GitEvent]:
        repo_path: Path | None = None
        if self._session_factory is not None:
            with self._session_factory() as session:
                proj = session.get(Project, project_id)
                if proj is not None and proj.target_repo_path:
                    repo_path = Path(proj.target_repo_path)
        if repo_path is None:
            repo_path = self._dirs.projects / project_id

        try:
            repo = GitRepo(repo_path)
            common_dir = repo.git_common_dir()
        except (NotFoundError, GladronError, OSError):
            return []

        secret: str | None = None
        if self._secret_for is not None:
            with contextlib.suppress(Exception):
                secret = self._secret_for(project_id)
        if not secret:
            secret_file = common_dir / "gladron-hmac-secret"
            if secret_file.is_file():
                with contextlib.suppress(OSError):
                    secret = secret_file.read_text(encoding="utf-8").strip()
        if not secret:
            return []

        return git_drain_spool(
            common_dir,
            secret=secret,
            project_id=project_id,
            now=time.time(),
            replay=self._replay,
        )

    def worker_processes(self, project_id: str) -> list[int]:
        """Return empty list because worker process trees are owned by Job Objects and killed with them."""
        _ = project_id
        return []

    def kill_pid(self, pid: int) -> None:
        try:
            os.kill(pid, signal.SIGTERM)
        except (OSError, ProcessLookupError) as exc:
            logger.debug("Failed to terminate process %d: %s", pid, exc)

    def hooks_ok(self, project_id: str) -> bool:
        try:
            return self._git_port.hooks_ok(project_id)
        except Exception:
            return False


def _make_fallback_check(id_: str, title_: str, group_: str, cause_: str) -> Check:
    def _fn(c: DoctorContext) -> CheckResult:
        return CheckResult(
            id=id_,
            title=title_,
            group=group_,
            status=CheckStatus.WARN,
            cause=cause_,
        )

    return FunctionCheck(
        id=id_,
        title=title_,
        group=group_,
        quick=True,
        fn=_fn,
    )


def _build_doctor_engine(
    ctx: DoctorContext,
    *,
    map_manager: MapManager | None = None,
) -> DoctorEngine:
    """Assemble DoctorEngine containing all core, project, and tool checks."""
    checks: list[Check] = []

    # 1. Core checks
    try:
        checks.extend(core_checks())
    except (GladronError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.debug("Failed constructing core checks: %s", exc)
        checks.append(
            _make_fallback_check(
                "core.health",
                "Core runtime checks",
                "core",
                f"{type(exc).__name__} unavailable",
            )
        )

    # 2. Project checks
    try:
        def _get_registered_repos() -> Mapping[str, Path]:
            repos: dict[str, Path] = {}
            if ctx.session_factory is not None:
                try:
                    with ctx.session_factory() as session:
                        projects = session.query(Project).all()
                        for p in projects:
                            repos[p.id] = Path(p.target_repo_path)
                except Exception as exc:
                    logger.debug("Failed querying project repos: %s", exc)
            return repos

        registered_repos_map = _get_registered_repos()

        def _repo_for(pid: str) -> Path:
            return registered_repos_map.get(pid, ctx.dirs.projects / pid)

        runtime_brain_for = make_brain_for(ctx.dirs.projects)

        def _brain_for(pid: str) -> BrainStore:
            internal_brain = runtime_brain_for(pid)
            if (internal_brain.root / "Core.md").is_file():
                return internal_brain
            repo_brain_dir = _repo_for(pid) / ".gladron_brain"
            if (repo_brain_dir / "Core.md").is_file():
                return BrainStore(repo_brain_dir)
            return internal_brain

        def _model_registry_age() -> timedelta | None:
            cache_file = ctx.dirs.cache / "models.json"
            if cache_file.is_file():
                try:
                    mtime = datetime.fromtimestamp(cache_file.stat().st_mtime, tz=UTC)
                    return ctx.clock() - mtime
                except OSError:
                    return None
            return None

        def _adapter_probes() -> Mapping[str, ProbeResult]:
            probes: dict[str, ProbeResult] = {}
            try:
                from app.workers.agy_headless import AgyHeadlessAdapter, load_agy_facts

                facts = load_agy_facts()
                probes["agy_headless"] = AgyHeadlessAdapter(facts=facts).probe()
            except (GladronError, OSError, RuntimeError) as exc:
                probes["agy_headless"] = ProbeResult(name="agy_headless", ok=False, detail=str(exc))
            probes["generic_cli"] = ProbeResult(
                name="generic_cli", ok=False, detail="No generic CLI manifest configured"
            )
            return probes

        def _codemap_status(pid: str) -> GraphSummary | None:
            if ctx.session_factory is not None:
                try:
                    with ctx.session_factory() as session:
                        row = (
                            session.query(CodeMapState)
                            .filter(
                                CodeMapState.project_id == pid,
                                CodeMapState.status.in_(("OK", "DEGRADED")),
                            )
                            .order_by(CodeMapState.built_at.desc(), CodeMapState.id.desc())
                            .first()
                        )
                        if row is not None and row.commit_sha:
                            graph_file = (
                                trusted_map_dir(ctx.dirs, pid, row.commit_sha) / "graph.json"
                            )
                            if graph_file.is_file():
                                stats = row.stats_json if isinstance(row.stats_json, dict) else {}
                                nodes = stats.get("node_count") or stats.get("nodes") or 0
                                edges = stats.get("edge_count") or stats.get("edges") or 0
                                langs_raw = stats.get("languages")
                                langs = (
                                    [str(item) for item in langs_raw]
                                    if isinstance(langs_raw, list)
                                    else []
                                )
                                return GraphSummary(
                                    provider=row.provider,
                                    provider_version=row.provider_version,
                                    schema_version=row.schema_version,
                                    commit=row.commit_sha,
                                    node_count=int(nodes) if isinstance(nodes, int) else 0,
                                    edge_count=int(edges) if isinstance(edges, int) else 0,
                                    languages=langs,
                                    degraded=(row.status == "DEGRADED"),
                                )
                except Exception as exc:
                    logger.debug("Failed querying CodeMapState for %s: %s", pid, exc)
            meta_file = ctx.dirs.projects / pid / ".gladron_brain" / "codemap.json"
            if meta_file.is_file():
                try:
                    data = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return GraphSummary.model_validate(data)
                except Exception:
                    return None
            return None

        def _codemap_provider_probes() -> Mapping[str, ProbeResult]:
            probes: dict[str, ProbeResult] = {}
            try:
                from app.codemap.graphify_provider import (
                    GraphifyProvider,
                    load_facts,
                    resolve_graphify_command_prefix,
                )

                facts = load_facts()
                gf_cmd = resolve_graphify_command_prefix(
                    tools_dir=ctx.dirs.tools,
                    repo_root=ctx.repo_root,
                )
                provider = GraphifyProvider(
                    command_prefix=gf_cmd,
                    facts=facts,
                    sandbox_home=ctx.dirs.root / "sandbox",
                )
                ok, reason = provider.probe()
                probes["graphify"] = ProbeResult(name="graphify", ok=ok, detail=reason)
            except Exception as exc:
                probes["graphify"] = ProbeResult(name="graphify", ok=False, detail=str(exc))
            try:
                builtin_probe = BuiltinAstProvider().probe()
                probes["builtin"] = ProbeResult(
                    name="builtin", ok=builtin_probe.ok, detail=builtin_probe.detail
                )
            except Exception as exc:
                probes["builtin"] = ProbeResult(name="builtin", ok=False, detail=str(exc))
            return probes

        def _hook_secret_ok(pid: str) -> bool:
            token_file = _repo_for(pid) / ".git" / "gladron-push-token"
            return token_file.is_file()

        def _install_hooks_for_probe(path: Path) -> None:
            from app.git.hooks import render_pre_push

            hooks_dir = path / ".git" / "hooks"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            (hooks_dir / "pre-push").write_text(render_pre_push(), encoding="utf-8")

        def _reinstall_hooks(pid: str) -> None:
            _install_hooks_for_probe(_repo_for(pid))

        def _build_codemap(pid: str) -> str:
            repo_path = _repo_for(pid)
            if not repo_path.is_dir():
                return f"skipped codemap build for {pid[:8]}: repository path missing"
            head_out = ctx.run_tool(["git", "-C", str(repo_path), "rev-parse", "HEAD"], 10.0)
            head_sha = head_out.stdout.strip()
            if head_out.returncode != 0 or not head_sha:
                return f"skipped codemap build for {pid[:8]}: unable to resolve HEAD"
            if map_manager is not None:
                res = asyncio.run(
                    map_manager.build_trusted(pid, repo_path, head_sha, incremental=False)
                )
                node_count = res.summary.node_count if res.summary is not None else 0
                return f"built codemap for {pid[:8]} ({res.provider}, {node_count} nodes)"
            out_dir = trusted_map_dir(ctx.dirs, pid, head_sha)
            out_dir.mkdir(parents=True, exist_ok=True)
            summary = BuiltinAstProvider().build(repo_path, out_dir, commit=head_sha)
            meta_file = ctx.dirs.projects / pid / ".gladron_brain" / "codemap.json"
            meta_file.parent.mkdir(parents=True, exist_ok=True)
            meta_file.write_text(
                summary.model_dump_json(indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            return f"built codemap for {pid[:8]} (builtin, {summary.node_count} nodes)"

        vault_inst: SecretVault | None = None
        try:
            vault_inst = SecretVault(index_path=ctx.dirs.root / "vault_index.json")
        except Exception as exc:
            logger.debug("Doctor SecretVault unavailable: %s", exc)

        proj_deps = ProjectDeps(
            brain_for=_brain_for,
            vault=vault_inst,
            model_registry_age=_model_registry_age,
            adapter_probes=_adapter_probes,
            repo_for=_repo_for,
            registered_repos=lambda: registered_repos_map,
            codemap_status=_codemap_status,
            codemap_provider_probes=_codemap_provider_probes,
            hook_secret_ok=_hook_secret_ok,
            install_hooks_for_probe=_install_hooks_for_probe,
            reinstall_hooks=_reinstall_hooks,
            codemap_env={"GRAPHIFY_BACKEND": "none", "GRAPHIFY_QUERY_LOG_DISABLE": "1"},
            build_codemap=_build_codemap,
        )
        checks.extend(project_checks(proj_deps))
    except (GladronError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.debug("Failed constructing project checks: %s", exc)
        checks.append(
            _make_fallback_check(
                "project.checks",
                "Project checks",
                "project",
                f"{type(exc).__name__} unavailable",
            )
        )

    # 3. Tool checks
    try:
        def _tech_lock_loader() -> TechLock:
            return load_lock(ctx.tech_lock_path)

        npm_dir: Path | None = None
        frontend_dir = ctx.repo_root / "frontend"
        if frontend_dir.is_dir() and (frontend_dir / "package.json").is_file():
            npm_dir = frontend_dir

        tool_deps = ToolDeps(tech_lock_loader=_tech_lock_loader, npm_dir=npm_dir)
        checks.extend(tool_checks(tool_deps))
    except (GladronError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.debug("Failed constructing tool checks: %s", exc)
        checks.append(
            _make_fallback_check(
                "tools.checks",
                "Tool checks",
                "tools",
                f"{type(exc).__name__} unavailable",
            )
        )

    return DoctorEngine(checks)


def build_runtime(
    settings: Settings,
    dirs: DataDirs,
    overrides: RuntimeOverrides = DEFAULT_OVERRIDES,
) -> Runtime:
    """Build and wire the complete Gladron Core runtime following the canonical composition order."""
    _assert_loopback(settings.api_host)

    clock = overrides.clock or (lambda: datetime.now(UTC))
    sleep = overrides.sleep or asyncio.sleep
    active_settings: list[Settings] = [settings]

    # (1) Migrations + engine + session factory
    run_migrations(dirs.db_path)
    engine = make_engine(dirs.db_path)
    session_factory = make_session_factory(engine)

    # (2) Redactor / SecretVault, EventBus, EventLog, FsmStore
    redactor = Redactor()
    vault: SecretVault
    if overrides.provider_clients is not None:
        class _MemoryKeyring:
            def __init__(self) -> None:
                self._data: dict[str, str] = {}

            def get_password(self, svc: str, user: str) -> str | None:
                return self._data.get(f"{svc}:{user}")

            def set_password(self, svc: str, user: str, pwd: str) -> None:
                self._data[f"{svc}:{user}"] = pwd

            def delete_password(self, svc: str, user: str) -> None:
                self._data.pop(f"{svc}:{user}", None)

        backend_keyring = _MemoryKeyring()
        vault = SecretVault(
            index_path=dirs.root / "vault_index.json",
            backend=cast(Any, backend_keyring),
            trusted_backend_names=frozenset({"_MemoryKeyring"}),
            redactor=redactor,
        )
    else:
        try:
            vault = SecretVault(index_path=dirs.root / "vault_index.json", redactor=redactor)
        except (VaultUnavailableError, GladronError, OSError):
            class _FallbackKeyring:
                def __init__(self) -> None:
                    self._data: dict[str, str] = {}

                def get_password(self, svc: str, user: str) -> str | None:
                    return self._data.get(f"{svc}:{user}")

                def set_password(self, svc: str, user: str, pwd: str) -> None:
                    self._data[f"{svc}:{user}"] = pwd

                def delete_password(self, svc: str, user: str) -> None:
                    self._data.pop(f"{svc}:{user}", None)

            fallback_backend = _FallbackKeyring()
            vault = SecretVault(
                index_path=dirs.root / "vault_index.json",
                backend=cast(Any, fallback_backend),
                trusted_backend_names=frozenset({"_FallbackKeyring"}),
                redactor=redactor,
            )

    bus = EventBus()
    event_log = EventLog(jsonl_dir=dirs.events, redactor=redactor, bus=bus)
    fsm = FsmStore(session_factory=session_factory, event_log=event_log)

    # (3) Brain factory, ProposalService, AdrService, HookEngine
    # with JobScheduler, TelemetryStore, MirrorWriter
    brain_for = make_brain_for(dirs.projects)
    proposal_service = ProposalService(session_factory=session_factory, brain_for=brain_for, clock=clock)
    adr_service = AdrService(session_factory=session_factory, brain_for=brain_for)

    brain_llm = _LateBoundBrainLLMClient()
    daily_flush = DailyFlush(
        session_factory=session_factory,
        brain_for=brain_for,
        llm=brain_llm,
        clock=clock,
    )
    knowledge_compiler = KnowledgeCompiler(
        session_factory=session_factory,
        brain_for=brain_for,
        llm=brain_llm,
        clock=clock,
    )
    job_scheduler = JobScheduler(flush=daily_flush, compiler=knowledge_compiler)

    hook_engine = HookEngine(
        session_factory=session_factory,
        brain_for=brain_for,
        proposals=proposal_service,
        scheduler=job_scheduler.schedule,
    )
    telemetry_store = TelemetryStore(session_factory=session_factory, brain_for=brain_for)

    def _repo_for(pid: str) -> Path:
        with session_factory() as session:
            proj = session.get(Project, pid)
            if proj is not None and proj.target_repo_path:
                return Path(proj.target_repo_path)
        return dirs.projects / pid

    mirror_writer = MirrorWriter(repo_for=_repo_for, brain_for=brain_for, adrs=adr_service)

    # (4) Code map: ProviderRegistry, MapManager, CodeMapService
    repo_root = Path(__file__).resolve().parents[2]
    codemap_providers: dict[str, object] = {"builtin": BuiltinAstProvider()}
    pref_codemap = "builtin"
    try:
        from app.codemap.graphify_provider import resolve_graphify_command_prefix

        gf_facts = load_facts()
        gf_cmd = resolve_graphify_command_prefix(
            tools_dir=dirs.tools,
            repo_root=repo_root,
        )
        codemap_providers["graphify"] = GraphifyProvider(
            command_prefix=gf_cmd,
            facts=gf_facts,
            sandbox_home=dirs.root / "sandbox",
        )
        pref_codemap = "graphify"
    except Exception as exc:
        logger.debug("Graphify provider unavailable: %s", exc)

    codemap_registry = ProviderRegistry(
        cast(Any, codemap_providers),
        preferred=pref_codemap,
        fallback="builtin",
    )
    map_manager = MapManager(registry=codemap_registry, dirs=dirs, session_factory=session_factory)
    codemap_service = CodeMapService(
        map_manager=map_manager,
        registry=codemap_registry,
        limiter=RateLimiter(rate_per_s=10.0, burst=20),
    )

    def _load_latest_graph(pid: str) -> CodeGraph | None:
        try:
            latest = map_manager.latest_ok(pid)
            if latest is None:
                return None
            out_dir = trusted_map_dir(dirs, pid, latest.commit_sha)
            provider = codemap_registry.get(latest.provider)
            return provider.load(out_dir)
        except Exception as exc:
            logger.debug("Could not load latest CodeGraph for %s: %s", pid, exc)
            return None

    # (5) Tech intelligence: TechRadar, DependencyFlow, MetadataSource
    metadata_source: MetadataSource = overrides.metadata_source or LiveMetadataSource(
        RegistryClient(cache_dir=dirs.cache / "registries")
    )

    def _lock_path_for(pid: str | None) -> Path:
        target = pid if pid is not None else "default"
        return _repo_for(target) / "tech-lock.json"

    policy_cfg = load_policy(dirs.root / "policy.toml")

    def _context_for(pid: str | None) -> ResolveContext:
        return ResolveContext(
            policy=policy_cfg.supply_chain,
            licenses=policy_cfg.licenses,
            python_version=sys.version.split()[0],
        )

    def _load_tech_lock_for(pid: str | None) -> TechLock | None:
        p = _lock_path_for(pid)
        if p.is_file():
            try:
                return load_lock(p)
            except Exception:
                return None
        return None

    tech_radar = TechRadar(
        session_factory=session_factory,
        metadata=metadata_source,
        lock_path_for=_lock_path_for,
        context_for=_context_for,
        proposals=proposal_service,
        clock=clock,
    )
    dependency_flow = DependencyFlow(
        session_factory=session_factory,
        metadata=metadata_source,
        quarantine=Quarantine(root=dirs.tools / "quarantine", base_python=Path(sys.executable)),
        lock_path_for=_lock_path_for,
        context_for=_context_for,
        licenses=policy_cfg.licenses,
        popular=frozenset(),
        clock=clock,
    )

    # ContextBuilder with the six default providers plus TechLock, CodeMapPointer, InterfaceSkeleton
    base_providers = default_providers(
        brain_for=brain_for,
        adrs=adr_service,
        session_factory=session_factory,
        protected_paths=lambda pid: settings.protected_paths,
    )
    tech_lock_provider = TechLockProvider(
        session_factory=session_factory,
        lock_loader=_load_tech_lock_for,
        docs_cache_for=lambda pid: DocsCache(dirs.cache / "docs"),
    )
    codemap_pointer_provider = CodeMapPointerProvider(codemap_service)
    repomap_section_provider = RepoMapSectionProvider(
        brain_for=brain_for,
        repo_root_for=_repo_for,
    )
    interface_skeleton_provider = InterfaceSkeletonProvider(
        session_factory=session_factory,
        map_manager=map_manager,
        repo_resolver=_repo_for,
    )
    context_builder = ContextBuilder(
        [
            *base_providers,
            tech_lock_provider,
            repomap_section_provider,
            codemap_pointer_provider,
            cast(ContextSectionProvider, interface_skeleton_provider),
        ]
    )

    # (6) LLM: registry, LLMRouter, RouterLLMClient
    llm_providers: dict[str, ProviderClient]
    if overrides.provider_clients is not None:
        llm_providers = dict(overrides.provider_clients)
    else:
        llm_providers = build_providers(vault)
    gemini_client = llm_providers.get("gemini")
    if gemini_client is not None and hasattr(gemini_client, "_auto_rotate_quota_fn"):
        gemini_client._auto_rotate_quota_fn = (
            lambda: active_settings[0].gemini_auto_rotate_quota
        )

    llm_registry = ModelRegistry(cache_path=dirs.cache / "models.json", providers=llm_providers)
    default_mode_routes = make_execution_mode_default_routes_fn(
        session_factory=session_factory,
        vault=vault,
        providers=llm_providers,
        registry=llm_registry,
        global_mode_getter=lambda: active_settings[0].execution_mode,
    )
    llm_router = LLMRouter(
        providers=llm_providers,
        registry=llm_registry,
        session_factory=session_factory,
        routes_for=lambda pid: load_routes_from_db(
            session_factory,
            pid,
            default_routes_for=default_mode_routes,
            data_root=dirs.root,
        ),
        settings_for=lambda pid: load_settings_from_db(session_factory, pid),
        clock=clock,
        sleep=sleep,
    )
    brain_llm.bind(llm_router, session_factory)
    diff_reviewer = CrossModelDiffReviewer(ProviderMapReviewClient(llm_providers))

    # (7) Git layer, hooks, AdapterRegistry, MCP state
    adapter_aliases: Final[dict[str, str]] = {"antigravity": "agy_headless"}
    adapter_registry: AdapterRegistry
    if overrides.adapters is not None:
        adapters_dict = dict(overrides.adapters)
        priority_list: list[str] = [
            str(name) for name in settings.worker_priority if str(name) in adapters_dict
        ] or list(adapters_dict.keys())
        adapter_registry = AdapterRegistry(
            adapters=adapters_dict,
            priority=priority_list,
            aliases=adapter_aliases,
        )
    else:
        real_adapters: dict[str, WorkerAdapter] = {}
        try:
            from app.workers.agy_headless import AgyHeadlessAdapter, load_agy_facts

            agy_facts = load_agy_facts()
            real_adapters["agy_headless"] = AgyHeadlessAdapter(facts=agy_facts)
        except Exception as exc:
            logger.debug("Agy headless adapter unavailable: %s", exc)

        try:
            from app.workers.mcp_file import (
                LocalNudgeChannel,
                McpFileAdapter,
                has_local_mcp_config,
            )

            real_adapters["mcp_file"] = McpFileAdapter(
                nudge=LocalNudgeChannel(notifier_fn=lambda: notifier),
                mcp_registered=has_local_mcp_config,
            )
        except Exception as exc:
            logger.debug("MCP file adapter unavailable: %s", exc)

        custom_manifests, manifest_errors = load_custom_cli_manifests(dirs.custom_clis)
        for err_msg in manifest_errors:
            logger.warning("Custom CLI manifest skipped during bootstrap: %s", err_msg)
        for manifest in custom_manifests:
            if manifest.name not in real_adapters:
                real_adapters[manifest.name] = GenericCliAdapter(manifest)

        register_builtin_cli_adapters(real_adapters)

        priority_list = [
            str(name) for name in settings.worker_priority if str(name) in real_adapters
        ]
        for adapter_name in real_adapters:
            if adapter_name not in priority_list:
                priority_list.append(adapter_name)
        adapter_registry = AdapterRegistry(
            adapters=real_adapters,
            priority=priority_list,
            aliases=adapter_aliases,
        )

    # (8) Verification: gates in the spec §15 order with overrides.gate_overrides replacing by id, Verifier
    def _load_adr_enforce_rules(pid: str) -> EnforceRules:
        try:
            accepted = adr_service.list(pid, status=AdrStatus.ACCEPTED)
            if not accepted:
                return EnforceRules()
            return merge_enforce([doc.enforce for doc in accepted])
        except Exception as exc:
            logger.debug("Unable to load ADR enforce rules for %s: %s", pid, exc)
            return EnforceRules()

    def _load_architecture_rules() -> ArchitectureRules | None:
        arch_path = repo_root / "architecture.toml"
        if not arch_path.is_file():
            return None
        try:
            return load_architecture(arch_path)
        except Exception as exc:
            logger.debug("Unable to load architecture.toml at %s: %s", arch_path, exc)
            return None

    gate_deps = GateDeps(
        router=llm_router,
        session_factory=session_factory,
        contract_loader=lambda order: None,
        brain_factory=brain_for,
        parsers=None,
        adr_rules_loader=_load_adr_enforce_rules,
        architecture_rules=_load_architecture_rules(),
        dependency_checker=None,
        baseline_store=BaselineStore(BrainStore(dirs.projects / "default")),
        driver_factory=None,
        server_factory=None,
        sandbox_root=dirs.worktrees,
    )
    canonical_gates = build_default_gates(gate_deps, policy_cfg, settings)
    if overrides.gate_overrides is not None:
        canonical_gates = [overrides.gate_overrides.get(g.id, g) for g in canonical_gates]

    def _publish_event(rec: EventRecord) -> None:
        event_log.publish(rec)

    verifier = Verifier(
        repo_ops_factory=lambda p: RepoOps(GitRepo(p)),
        gates=canonical_gates,
        session_factory=session_factory,
        brain_for=brain_for,
        contract_tests=load_contract_tests,
        map_manager=map_manager,
        env_preparer=EnvPreparer(
            cache_dir=dirs.cache / "envs",
            base_python=Path(sys.executable),
            runner=make_runner(cwd=dirs.cache, timeout_s=float(settings.verify_timeout_seconds)),
        ),
        settings_for=lambda pid: active_settings[0],
        policy_for=lambda pid: policy_cfg,
        tech_lock_for=_load_tech_lock_for,
        worktrees_root=dirs.worktrees,
        event_log=event_log,
        publish=_publish_event,
        total_budget_s=float(settings.verify_timeout_seconds),
    )

    # (9) Planning services (inception pipeline, decomposer, ARR, slicer, PromptCompiler)
    challenger = StackChallenger(
        router=llm_router,
        flow=dependency_flow,
        metadata=metadata_source,
        quarantine=None,
    )
    decisions = DecisionStore(session_factory)
    inception_pipeline = InceptionPipeline(
        challenger=challenger,
        decisions=decisions,
        adrs=adr_service,
        metadata=metadata_source,
        lock_path_for=_lock_path_for,
        context_for=_context_for,
        policy_sha256="",
        session_factory=session_factory,
        router=llm_router,
        clock=clock,
    )
    decomposer = Decomposer(router=llm_router)
    arr_service = ArrService(session_factory=session_factory, adrs=adr_service)
    slicer = Slicer(router=llm_router, session_factory=session_factory)
    prompt_compiler = PromptCompiler(builder=context_builder, session_factory=session_factory)
    contract_generator = ContractTestGenerator(router=llm_router, brain_for=brain_for)

    # (10) Notifier (CompositeNotifier of toast per settings.notify, or the override)
    notifier: Notifier
    if overrides.notifier is not None:
        notifier = overrides.notifier
    else:
        active_notifiers: list[Notifier] = []
        if "toast" in settings.notify:
            try:
                active_notifiers.append(WindowsToastNotifier(on_action=lambda aid, pid: None))
            except Exception as exc:
                logger.debug("Windows toast notifier unavailable: %s", exc)
        notifier = CompositeNotifier(active_notifiers)

    # (11) build_run_services, Orchestrator, Commander
    def _webhook_secret_for(pid: str) -> str:
        secret_key = f"webhook.{pid}"
        if vault.has(secret_key):
            return vault.get(secret_key)
        generated = secrets.token_urlsafe(32)
        vault.set(secret_key, generated)
        return generated

    def _base_branch_for(pid: str) -> str:
        with session_factory() as session:
            proj = session.get(Project, pid)
            if proj is not None and proj.base_branch:
                return proj.base_branch
        return "main"

    def _save_worker_priority(priority: Sequence[str]) -> None:
        updated = active_settings[0].model_copy(
            update={"worker_priority": [str(p) for p in priority]}
        )
        save_settings(updated, dirs.root)
        active_settings[0] = updated

    def _save_execution_mode(mode: ExecutionMode) -> None:
        updated = active_settings[0].model_copy(update={"execution_mode": mode})
        save_settings(updated, dirs.root)
        active_settings[0] = updated

    def _save_ui_preferences(updates: dict[str, object]) -> Settings:
        updated = active_settings[0].model_copy(update=updates)
        save_settings(updated, dirs.root)
        active_settings[0] = updated
        return updated

    def _webhook_url_for(_pid: str) -> str:
        cur = active_settings[0]
        return f"http://{cur.api_host}:{cur.api_port}/api/webhooks/git-event"

    _completion_detector, completion_port = create_wired_completion_port(
        repo_for=lambda pid: GitRepo(_repo_for(pid)),
        secret_for=_webhook_secret_for,
    )
    preflight_port = RealPreflightPort(
        session_factory=session_factory,
        repo_for=_repo_for,
        brain_for=brain_for,
        graph_for=_load_latest_graph,
        tech_lock_for=_load_tech_lock_for,
        ambiguity_checker=AmbiguityChecker(
            router=llm_router,
            mode=active_settings[0].preflight_llm,
        ),
    )
    git_port = RealGitPort(
        session_factory=session_factory,
        repo_for=lambda pid: GitRepo(_repo_for(pid)),
        worktrees_dir_for=lambda pid: dirs.worktrees / pid,
        secret_for=_webhook_secret_for,
        webhook_url_for=_webhook_url_for,
    )
    memory_port = RealMemoryPort(
        session_factory=session_factory,
        brain_for=brain_for,
        repo_for=_repo_for,
        mirror_writer=mirror_writer,
        hook_engine=hook_engine,
        telemetry_store=telemetry_store,
        adr_service=adr_service,
    )
    forensic_engine = ForensicEngine(llm_router)

    run_services = build_run_services(
        session_factory=session_factory,
        fsm=fsm,
        event_log=event_log,
        settings_for=lambda pid: active_settings[0],
        prompts=prompt_compiler,
        preflight=preflight_port,
        git=git_port,
        worker=adapter_registry,
        completion=completion_port,
        verifier=verifier,
        maps=map_manager,
        memory=memory_port,
        forensic=forensic_engine,
        slicer=slicer,
        notify=notifier,
        clock=clock,
        sleep=sleep,
        repo_for=lambda pid: GitRepo(_repo_for(pid)),
        pusher_for=lambda repo: GladronPusher(repo=repo),
        tech_lock_for=_load_tech_lock_for,
        workflow_spec_for=lambda pid: None,
        base_branch_for=_base_branch_for,
        graph_for=_load_latest_graph,
    )

    halt_reporter = _DefaultHaltReporter(brain_for)
    orchestrator = Orchestrator(services=run_services, halt_reporter=halt_reporter)
    commander = orchestrator.commander()

    # (12) Doctor runner from engine logic imported from app.doctor
    runner_tool = overrides.tool_runner or default_tool_runner

    def _get_project_ids() -> Sequence[str]:
        with session_factory() as session:
            return [p.id for p in session.query(Project).all()]

    doctor_ctx = DoctorContext(
        settings=settings,
        dirs=dirs,
        repo_root=repo_root,
        tech_lock_path=repo_root / "tech-lock.json",
        session_factory=session_factory,
        project_ids=_get_project_ids,
        run_tool=runner_tool,
        clock=clock,
    )
    doctor_engine = _build_doctor_engine(doctor_ctx, map_manager=map_manager)

    def doctor_runner(
        quick: bool = False,
        only: Sequence[str] | None = None,
    ) -> DoctorReport:
        return doctor_engine.run(doctor_ctx, quick=quick, only=only)

    # (13) create_app with all routers
    token_auth = TokenAuth(overrides.token) if overrides.token is not None else TokenAuth()
    workspace_roots = WorkspaceRoots(active_settings[0], data_dir=dirs.root)
    flight_recorder = FlightRecorder(
        log_dir=dirs.logs,
        native_log_paths=(
            dirs.logs / NATIVE_DESKTOP_LOG_FILENAME,
            repo_root / "logs" / NATIVE_DESKTOP_LOG_FILENAME,
        ),
    )

    static_dist = overrides.frontend_dist or (repo_root / "frontend" / "dist")

    harness_engine = HarnessEngine(
        router=llm_router,
        diff_reviewer=diff_reviewer,
    )
    g_rules_path = global_rules_path(dirs.root)

    async def _semantic_search_for_task(
        repo: Path,
        brain: BrainStore,
        query: str,
    ) -> list[str]:
        if not active_settings[0].gemini_embeddings_enabled:
            return []
        api_key = vault.get("gemini")
        if not api_key or not api_key.strip():
            return []
        from app.llm.google_pro import SemanticEmbeddingIndex

        idx = SemanticEmbeddingIndex(brain.root / "semantic_embeddings.db")
        res = await idx.sync_and_search(
            repo_root=repo,
            query=query,
            api_key=api_key.strip(),
            top_k=5,
        )
        return [h.path for h in res.hits if h.score >= 0.25]

    task_loop = AutonomousTaskLoop(
        router=llm_router,
        brain_for=brain_for,
        session_factory=session_factory,
        adapter_registry=adapter_registry,
        map_manager=map_manager,
        graph_for=_load_latest_graph,
        diff_reviewer=diff_reviewer,
        harness_engine=harness_engine,
        protected_paths=(
            "policy.toml",
            ".gladron_brain/Core.md",
            ".gladron_brain/Rules.md",
        ),
        max_attempts=3,
        global_rules_path=g_rules_path,
        data_root=dirs.root,
        security_gates_enabled_fn=lambda: active_settings[0].security_gates_enabled,
        semantic_search_fn=_semantic_search_for_task,
    )
    project_builder_service = ProjectBuilderService(
        dirs=dirs,
        session_factory=session_factory,
        brain_for=brain_for,
        task_loop=task_loop,
        map_manager=map_manager,
        codemap_registry=codemap_registry,
        workspace_roots=workspace_roots,
        llm_router=cast(Any, llm_router),
        clock=clock,
    )

    autobuild_service = AutonomousBuildService(
        session_factory=session_factory,
        brain_for=brain_for,
        inception=inception_pipeline,
        decomposer=decomposer,
        contract_tests=contract_generator,
        orchestrator=orchestrator,
        commander=commander,
        fsm=run_services.fsm,
        known_dependencies_for=lambda pid: (),
    )

    async def _publish_deep_scan_progress(view: DeepScanRunView) -> None:
        from app.core.event_log import GLOBAL_PROJECT, EventRecord

        now_ts = datetime.now(UTC)
        payload: dict[str, object] = {
            "scan_id": view.scan_id,
            "status": view.status,
            "completed_count": view.completed_count,
            "total_count": view.total_count,
            "current_item": view.current_item,
            "counts": dict(view.counts),
        }
        bus.publish(
            EventRecord(
                project_id=GLOBAL_PROJECT,
                seq=view.completed_count,
                type="deep_scan_progress",
                payload=payload,
                prev_hash="",
                hash="",
                created_at=now_ts,
            )
        )

    def _discover_live_models() -> list[str]:
        from app.llm.model_sync import TIER_KEYS, load_global_model_tiers

        profile = load_global_model_tiers(dirs.root, llm_registry.list())
        seen: set[str] = set()
        selected: list[str] = []
        for tier_key in TIER_KEYS:
            slot = profile.slot_for(tier_key)
            mid = slot.model.strip()
            if mid and mid not in seen:
                seen.add(mid)
                selected.append(mid)
        return selected

    deep_scan_manager = DeepScanManager(
        repo_root=repo_root,
        data_dir=dirs.root,
        on_progress=_publish_deep_scan_progress,
        model_catalog_fn=_discover_live_models,
    )

    routers = [
        build_control_router(
            token_auth=token_auth,
            commander=commander,
            session_factory=session_factory,
            allowed_project_roots=workspace_roots,
        ),
        build_workspace_router(
            token_auth=token_auth,
            roots=workspace_roots,
            session_factory=session_factory,
            map_manager=map_manager,
            brain_for=brain_for,
            codemap_registry=codemap_registry,
            llm_router=None,
            event_log=event_log,
        ),
        build_chats_router(
            token_auth=token_auth,
            session_factory=session_factory,
            router=llm_router,
            brain_for=brain_for,
            flight_recorder=flight_recorder,
            task_loop=task_loop,
            event_log=event_log,
            global_rules_path=g_rules_path,
            hooks=hook_engine,
            quota_status_fn=lambda: (
                round(
                    100.0
                    - project_builder_service.quota_tracker.evaluate().five_hour_remaining_pct,
                    1,
                ),
                round(
                    100.0
                    - project_builder_service.quota_tracker.evaluate().weekly_remaining_pct,
                    1,
                ),
            ),
        ),
        build_builder_router(
            token_auth=token_auth,
            dirs=dirs,
            session_factory=session_factory,
            brain_for=brain_for,
            builder_service=project_builder_service,
            llm_router=None,
        ),
        build_harness_router(
            token_auth=token_auth,
            session_factory=session_factory,
            router=llm_router,
            diff_reviewer=diff_reviewer,
            graph_for=_load_latest_graph,
        ),
        build_codemap_router(
            token_auth=token_auth,
            service=codemap_service,
            map_manager=map_manager,
            session_factory=session_factory,
        ),
        build_doctor_router(
            token_auth=token_auth,
            run_doctor=doctor_runner,
            deep_scan_manager=deep_scan_manager,
        ),
        build_llm_router(
            token_auth=token_auth,
            registry=llm_registry,
            router=llm_router,
            providers=llm_providers,
            session_factory=session_factory,
            vault=vault,
            settings_store=lambda: active_settings[0],
            save_execution_mode=_save_execution_mode,
            worker_registry=adapter_registry,
            custom_clis_dir=dirs.custom_clis,
            brain_for=brain_for,
            data_root=dirs.root,
        ),
        build_memory_router(
            token_auth=token_auth,
            brain_for=brain_for,
            proposals=proposal_service,
            adrs=adr_service,
            context_builder=context_builder,
            session_factory=session_factory,
            hooks=hook_engine,
            telemetry=telemetry_store,
        ),
        build_planning_router(
            token_auth=token_auth,
            pipeline=inception_pipeline,
            decomposer=decomposer,
            arr=arr_service,
            slicer=slicer,
            compiler=prompt_compiler,
            contract_tests=contract_generator,
            session_factory=session_factory,
            known_dependencies_for=lambda pid: (),
            autobuild=autobuild_service,
        ),
        build_techintel_router(
            token_auth=token_auth,
            radar=tech_radar,
            flow=dependency_flow,
            lock_path_for=_lock_path_for,
            session_factory=session_factory,
            task_loop=task_loop,
            repo_for=lambda pid: _repo_for(pid) if pid is not None else repo_root,
        ),
        build_vault_router(
            token_auth=token_auth,
            vault=vault,
        ),
        build_verification_router(
            token_auth=token_auth,
            session_factory=session_factory,
        ),
        build_webhook_router(
            secret_for=_webhook_secret_for,
            on_event=completion_port.feed_git_event,
        ),
        build_flight_log_router(
            token_auth=token_auth,
            recorder=flight_recorder,
        ),
        build_system_router(
            token_auth=token_auth,
            repo_root=repo_root,
            flight_recorder=flight_recorder,
            settings_store=lambda: active_settings[0],
            save_preferences=_save_ui_preferences,
            detect_cli_providers=lambda: list_available_cli_providers(
                llm_providers, brands=PROVIDER_BRANDS
            ),
        ),
        build_prompt_studio_router(
            token_auth=token_auth,
            session_factory=session_factory,
            dirs=dirs,
            llm_router=llm_router,
            llm_providers=llm_providers,
            graph_for=_load_latest_graph,
            global_rules_path=g_rules_path,
        ),
        build_google_pro_router(
            token_auth=token_auth,
            session_factory=session_factory,
            vault=vault,
            settings_store=lambda: active_settings[0],
            brain_for=brain_for,
        ),
        build_workers_router(
            token_auth=token_auth,
            registry=adapter_registry,
            settings_store=lambda: active_settings[0],
            save_priority=_save_worker_priority,
            vault=vault,
            session_factory=session_factory,
            model_registry=llm_registry,
            allowed_project_roots=workspace_roots,
            custom_clis_dir=dirs.custom_clis,
        ),
        build_static_router(dist=static_dist),
    ]

    app = create_app(
        settings=settings,
        token_auth=token_auth,
        event_bus=bus,
        routers=routers,
    )
    deep_scan_manager.bind_fastapi_app(app)
    app.state.deep_scan_manager = deep_scan_manager
    app.state.flight_recorder = flight_recorder
    app.state.model_registry = llm_registry
    app.state.workspace_roots = workspace_roots
    app.state.tech_radar = tech_radar
    install_flight_log_middleware(app, flight_recorder)

    return Runtime(
        app=app,
        token_auth=token_auth,
        services=run_services,
        orchestrator=orchestrator,
        session_factory=session_factory,
        dirs=dirs,
        settings=settings,
        doctor_runner=doctor_runner,
        job_scheduler=job_scheduler,
    )


async def _hourly_model_sync_loop(app: FastAPI) -> None:
    """Refresh live model catalog prices on startup and every 3600 seconds."""
    while True:
        recorder = getattr(app.state, "flight_recorder", None)
        registry = getattr(app.state, "model_registry", None)
        if isinstance(registry, ModelRegistry):
            try:
                statuses = await registry.refresh(force=False)
                if isinstance(recorder, FlightRecorder):
                    recorder.record(
                        source="lifecycle",
                        category="llm.catalog.hourly_sync",
                        level="INFO",
                        component="model_registry",
                        message="Hourly model catalog sync completed",
                        detail={"statuses": dict(statuses)},
                    )
            except Exception as exc:
                logger.debug("Hourly model catalog sync failed: %s", exc.__class__.__name__)
                if isinstance(recorder, FlightRecorder):
                    recorder.record(
                        source="lifecycle",
                        category="llm.catalog.hourly_sync",
                        level="WARN",
                        component="model_registry",
                        message=f"Hourly model catalog sync failed: {exc.__class__.__name__}",
                        detail={"error_type": exc.__class__.__name__},
                    )
        await asyncio.sleep(3600.0)


def _is_benign_proactor_reset(context: Mapping[str, Any]) -> bool:
    """Return True for harmless Windows Proactor WinError 10054 connection-lost callbacks."""
    exc = context.get("exception")
    if not isinstance(exc, ConnectionResetError) and not (
        isinstance(exc, OSError) and getattr(exc, "winerror", None) == 10054
    ):
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror is not None and winerror != 10054:
        return False
    msg = str(context.get("message", ""))
    handle_repr = repr(context.get("handle", ""))
    combined = f"{msg} {handle_repr}"
    if "_ProactorBasePipeTransport._call_connection_lost" in combined:
        return True
    tb = getattr(exc, "__traceback__", None)
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_name == "_call_connection_lost" and "proactor_events" in code.co_filename:
            return True
        tb = tb.tb_next
    return False


@asynccontextmanager
async def runtime_lifespan(runtime: Runtime) -> AsyncIterator[None]:
    """Execute asynchronous startup reconciliation and background loop initialization.

    Safely shuts down on exit or error.
    """
    loop = asyncio.get_running_loop()
    prev_exception_handler = loop.get_exception_handler()

    def _loop_exception_handler(
        running_loop: asyncio.AbstractEventLoop,
        context: dict[str, Any],
    ) -> None:
        if _is_benign_proactor_reset(context):
            return
        if prev_exception_handler is not None:
            prev_exception_handler(running_loop, context)
        else:
            running_loop.default_exception_handler(context)

    loop.set_exception_handler(_loop_exception_handler)

    broken_pids: set[str] = set()
    all_pids: list[str] = []

    # 1. Startup: verify event chains of every project
    with runtime.session_factory() as session:
        projects = session.query(Project).all()
        for p in projects:
            all_pids.append(p.id)
            verification = runtime.services.event_log.verify_chain(session, p.id)
            if not verification.ok:
                broken_pids.add(p.id)
                runtime.services.event_log.append(
                    session,
                    project_id=p.id,
                    type="integrity_alert",
                    payload={
                        "reason": verification.reason or "corrupted event hash chain",
                        "bad_seq": verification.first_bad_seq,
                    },
                )
                session.commit()
                if p.run_state != RunState.PAUSED and not is_terminal(p.run_state):
                    try:
                        runtime.services.fsm.transition(
                            p.id,
                            RunState.PAUSED,
                            expected_version=p.run_version,
                            reason="integrity_alert",
                        )
                    except Exception as exc:
                        logger.warning("FSM transition to PAUSED failed: %s; forcing state", exc)
                        p.run_state = RunState.PAUSED
                        session.commit()

    # Reconcile all projects
    recovery_ports = _DefaultRecoveryPorts(
        runtime.dirs,
        runtime.services.git,
        session_factory=runtime.session_factory,
        clock=runtime.services.clock,
    )
    await reconcile_all(runtime.services, recovery_ports, all_pids)

    # Start background runners
    start_pids = [pid for pid in all_pids if pid not in broken_pids]
    await runtime.orchestrator.start_all(start_pids)

    recorder = getattr(runtime.app.state, "flight_recorder", None)
    if isinstance(recorder, FlightRecorder):
        recorder.record(
            source="lifecycle",
            category="lifespan.startup",
            level="INFO",
            component="bootstrap",
            message="Runtime lifespan started",
            detail={
                "projects": len(all_pids),
                "started": len(start_pids),
                "broken": len(broken_pids),
            },
        )

    sync_task = asyncio.create_task(
        _hourly_model_sync_loop(runtime.app),
        name="gladron-hourly-model-sync",
    )

    try:
        yield
    finally:
        radar_obj = getattr(runtime.app.state, "tech_radar", None)
        if isinstance(radar_obj, TechRadar):
            radar_obj.request_cancel()

        sync_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sync_task

        # Shutdown (individually guarded with GladronError/OSError only)
        try:
            await runtime.orchestrator.stop_all()
        except (GladronError, OSError) as exc:
            logger.warning("Shutdown failure in orchestrator.stop_all: %s", exc.__class__.__name__)

        try:
            active_tasks = getattr(runtime.app.state, "active_tasks", None)
            if isinstance(active_tasks, set) and active_tasks:
                snapshot = list(active_tasks)
                for task in snapshot:
                    task.cancel()
                await asyncio.gather(*snapshot, return_exceptions=True)
        except (GladronError, OSError) as exc:
            logger.warning("Shutdown failure canceling active tasks: %s", exc.__class__.__name__)

        try:
            if runtime.job_scheduler is not None:
                tasks = list(runtime.job_scheduler.tasks)
                for t in tasks:
                    t.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (GladronError, OSError) as exc:
            logger.warning("Shutdown failure canceling jobs: %s", exc.__class__.__name__)

        try:
            event_log = runtime.services.event_log
            if hasattr(event_log, "flush") and callable(event_log.flush):
                event_log.flush()
        except (GladronError, OSError) as exc:
            logger.warning("Shutdown failure in flush event log: %s", exc.__class__.__name__)

        try:
            shutdown_recorder = getattr(runtime.app.state, "flight_recorder", None)
            if isinstance(shutdown_recorder, FlightRecorder):
                shutdown_recorder.write_shutdown_report(reason="lifespan_shutdown")
                shutdown_recorder.close()
        except (GladronError, OSError) as exc:
            logger.warning("Shutdown failure in flight_recorder: %s", exc.__class__.__name__)
        finally:
            loop.set_exception_handler(prev_exception_handler)
            runtime.app.state._lifespan_shutdown_done = True


def create_production_app(
    settings: Settings,
    dirs: DataDirs,
    overrides: RuntimeOverrides = DEFAULT_OVERRIDES,
) -> tuple[Runtime, FastAPI]:
    """Build the runtime and attach production lifespan to the FastAPI application."""
    runtime = build_runtime(settings, dirs, overrides)

    @asynccontextmanager
    async def _lifespan_wrapper(app: FastAPI) -> AsyncIterator[None]:
        async with runtime_lifespan(runtime):
            yield

    runtime.app.router.lifespan_context = _lifespan_wrapper
    return runtime, runtime.app
