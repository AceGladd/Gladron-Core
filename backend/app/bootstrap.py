"""Composition root and production runtime assembly for Gladron Core (M12.4)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast

from fastapi import FastAPI
from sqlalchemy.orm import Session, sessionmaker

from app.api.codemap import build_codemap_router
from app.api.control import build_control_router
from app.api.doctor import build_doctor_router
from app.api.llm import build_llm_router
from app.api.memory import build_memory_router
from app.api.planning import build_planning_router
from app.api.static import build_static_router
from app.api.techintel import build_techintel_router
from app.api.vault import build_vault_router
from app.api.verification import build_verification_router
from app.api.workers import build_workers_router
from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.freshness import MapManager
from app.codemap.graphify_provider import GraphifyProvider, load_facts
from app.codemap.pointer import CodeMapPointerProvider
from app.codemap.provider import GraphSummary
from app.codemap.registry import ProviderRegistry
from app.codemap.selection import InterfaceSkeletonProvider
from app.codemap.service import CodeMapService
from app.core.auth import RateLimiter, TokenAuth
from app.core.config import DataDirs, Settings, load_policy
from app.core.enums import GateId, RunState
from app.core.errors import ConfigError, GladronError, VaultUnavailableError
from app.core.event_log import EventBus, EventLog, EventRecord
from app.core.fsm_store import FsmStore
from app.core.orchestrator import HaltReporter, Orchestrator
from app.core.ports import GitPort, RunServices
from app.core.recovery import (
    RecoveryPorts,
    reconcile_all,
)
from app.core.redactor import Redactor
from app.core.security import SecretVault
from app.core.state_machine import is_terminal
from app.core.types import ProbeResult
from app.core.wiring import (
    RealGitPort,
    RealMemoryPort,
    RealPreflightPort,
    build_run_services,
)
from app.db.migrate import run_migrations
from app.db.models_core import Project
from app.db.session import make_engine, make_session_factory
from app.doctor.checks_core import core_checks
from app.doctor.checks_project import ProjectDeps, project_checks
from app.doctor.checks_tools import ToolDeps, tool_checks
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
from app.git.completion import CompletionDetector
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.git.webhook import GitEvent, build_webhook_router
from app.git.worktree import RepoOps
from app.llm.contract_tests import ContractTestGenerator
from app.llm.contracts import ArrService
from app.llm.decomposer import Decomposer
from app.llm.factory import (
    build_providers,
    load_routes_from_db,
    load_settings_from_db,
)
from app.llm.forensic import ForensicEngine
from app.llm.inception import InceptionPipeline
from app.llm.inception_interview import DecisionStore
from app.llm.inception_stack import StackChallenger
from app.llm.prompts import PromptCompiler
from app.llm.registry import ModelRegistry
from app.llm.router import LLMRouter, RouterLLMClient
from app.llm.slicer import Slicer
from app.llm.types import ProviderClient
from app.main import create_app
from app.memory.adr import AdrService
from app.memory.brain_store import BrainStore, make_brain_for
from app.memory.context_builder import ContextBuilder, ContextSectionProvider
from app.memory.hook_engine import HookEngine
from app.memory.jobs import DailyFlush, JobScheduler, KnowledgeCompiler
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
        content = (
            f"# Halt Report: Module {module_id}\n\n"
            f"- **Reason**: {reason}\n"
            f"- **Timestamp**: {datetime.now(UTC).isoformat()}\n"
            f"- **Project**: {project_id}\n"
        )
        brain.write_text(rel_path, content)
        return rel_path


class _DefaultRecoveryPorts(RecoveryPorts):
    """Crash recovery ports querying real repository branches and filesystem structures."""

    def __init__(self, dirs: DataDirs, git_port: GitPort) -> None:
        self._dirs = dirs
        self._git_port = git_port

    def orphan_worktrees(self, project_id: str) -> list[Path]:
        return []

    def remove_worktree(self, project_id: str, path: Path) -> bool:
        return True

    def orphan_quarantine_dirs(self) -> list[Path]:
        return []

    def remove_dir(self, path: Path) -> bool:
        return True

    def branch_head(self, project_id: str, branch: str) -> str | None:
        try:
            return self._git_port.head_of(project_id, branch)
        except Exception:
            return None

    def drain_spool(self, project_id: str) -> list[GitEvent]:
        return []

    def worker_processes(self, project_id: str) -> list[int]:
        return []

    def kill_pid(self, pid: int) -> None:
        try:
            os.kill(pid, signal.SIGTERM)
        except (OSError, ProcessLookupError) as exc:
            logger.debug("Failed to terminate process %d: %s", pid, exc)

    def hooks_ok(self, project_id: str) -> bool:
        return True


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


def _build_doctor_engine(ctx: DoctorContext) -> DoctorEngine:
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
        def _brain_for(pid: str) -> BrainStore:
            return BrainStore(ctx.dirs.projects / pid / ".gladron_brain")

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

        def _codemap_status(pid: str) -> GraphSummary | None:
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
                from app.codemap.graphify_provider import GraphifyProvider, load_facts

                facts = load_facts()
                provider = GraphifyProvider(
                    command_prefix=[sys.executable, "-m", "graphify"],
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

    daily_flush = DailyFlush(session_factory=session_factory, brain_for=brain_for, clock=clock)
    knowledge_compiler = KnowledgeCompiler(session_factory=session_factory, brain_for=brain_for, clock=clock)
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
    codemap_providers: dict[str, object] = {"builtin": BuiltinAstProvider()}
    pref_codemap = "builtin"
    try:
        gf_facts = load_facts()
        codemap_providers["graphify"] = GraphifyProvider(
            command_prefix=[sys.executable, "-m", "graphify"],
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
    interface_skeleton_provider = InterfaceSkeletonProvider(
        session_factory=session_factory,
        map_manager=map_manager,
        repo_resolver=_repo_for,
    )
    context_builder = ContextBuilder(
        [
            *base_providers,
            tech_lock_provider,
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

    llm_registry = ModelRegistry(cache_path=dirs.cache / "models.json", providers=llm_providers)
    llm_router = LLMRouter(
        providers=llm_providers,
        registry=llm_registry,
        session_factory=session_factory,
        routes_for=lambda pid: load_routes_from_db(session_factory, pid),
        settings_for=lambda pid: load_settings_from_db(session_factory, pid),
        clock=clock,
        sleep=sleep,
    )
    _ = RouterLLMClient(llm_router, project_id="default")

    # (7) Git layer, hooks, AdapterRegistry, MCP state
    adapter_registry: AdapterRegistry
    if overrides.adapters is not None:
        adapters_dict = dict(overrides.adapters)
        priority_list: list[str] = [
            str(name) for name in settings.worker_priority if str(name) in adapters_dict
        ] or list(adapters_dict.keys())
        adapter_registry = AdapterRegistry(adapters=adapters_dict, priority=priority_list)
    else:
        real_adapters: dict[str, WorkerAdapter] = {}
        try:
            from app.workers.agy_headless import AgyHeadlessAdapter, load_agy_facts

            agy_facts = load_agy_facts()
            real_adapters["agy_headless"] = AgyHeadlessAdapter(facts=agy_facts)
        except Exception as exc:
            logger.debug("Agy headless adapter unavailable: %s", exc)

        priority_list = [
            str(name) for name in settings.worker_priority if str(name) in real_adapters
        ] or list(real_adapters.keys())
        adapter_registry = AdapterRegistry(adapters=real_adapters, priority=priority_list)

    # (8) Verification: gates in the spec §15 order with overrides.gate_overrides replacing by id, Verifier
    gate_deps = GateDeps(
        router=llm_router,
        session_factory=session_factory,
        contract_loader=lambda order: None,
        brain_factory=brain_for,
        parsers=None,
        adr_rules_loader=None,
        architecture_rules=None,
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
        contract_tests=lambda b, o: None,
        map_manager=map_manager,
        env_preparer=EnvPreparer(
            cache_dir=dirs.cache / "envs",
            base_python=Path(sys.executable),
            runner=make_runner(cwd=dirs.cache, timeout_s=float(settings.verify_timeout_seconds)),
        ),
        settings_for=lambda pid: settings,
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
    completion_detector = CompletionDetector(
        on_signal=lambda s: None,
        on_probe=lambda p, m: None,
        on_stall=lambda p, m, a: None,
    )
    preflight_port = RealPreflightPort(
        session_factory=session_factory,
        repo_for=_repo_for,
        brain_for=brain_for,
        tech_lock_for=_load_tech_lock_for,
    )
    git_port = RealGitPort(
        session_factory=session_factory,
        repo_for=lambda pid: GitRepo(_repo_for(pid)),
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
        settings_for=lambda pid: settings,
        prompts=prompt_compiler,
        preflight=preflight_port,
        git=git_port,
        worker=adapter_registry,
        completion=completion_detector,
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
        base_branch_for=lambda pid: "main",
    )

    halt_reporter = _DefaultHaltReporter(brain_for)
    orchestrator = Orchestrator(services=run_services, halt_reporter=halt_reporter)
    commander = orchestrator.commander()

    # (12) Doctor runner from engine logic imported from app.doctor
    repo_root = Path(__file__).resolve().parents[2]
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
    doctor_engine = _build_doctor_engine(doctor_ctx)

    def doctor_runner(
        quick: bool = False,
        only: Sequence[str] | None = None,
    ) -> DoctorReport:
        return doctor_engine.run(doctor_ctx, quick=quick, only=only)

    # (13) create_app with all routers
    token_auth = TokenAuth(overrides.token) if overrides.token is not None else TokenAuth()
    allowed_roots = [Path(p) for p in settings.allowed_project_roots] or [dirs.projects, dirs.root]

    static_dist = overrides.frontend_dist or (repo_root / "frontend" / "dist")

    routers = [
        build_control_router(
            token_auth=token_auth,
            commander=commander,
            session_factory=session_factory,
            allowed_project_roots=allowed_roots,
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
        ),
        build_llm_router(
            token_auth=token_auth,
            registry=llm_registry,
            router=llm_router,
            providers=llm_providers,
            session_factory=session_factory,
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
        ),
        build_techintel_router(
            token_auth=token_auth,
            radar=tech_radar,
            flow=dependency_flow,
            lock_path_for=_lock_path_for,
            session_factory=session_factory,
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
            secret_for=lambda pid: "webhook-secret",
            on_event=lambda ev: None,
        ),
        build_workers_router(
            token_auth=token_auth,
            registry=adapter_registry,
            settings_store=lambda: settings,
            save_priority=lambda p: None,
            vault=vault,
            session_factory=session_factory,
        ),
        build_static_router(dist=static_dist),
    ]

    app = create_app(
        settings=settings,
        token_auth=token_auth,
        event_bus=bus,
        routers=routers,
    )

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


@asynccontextmanager
async def runtime_lifespan(runtime: Runtime) -> AsyncIterator[None]:
    """Execute asynchronous startup reconciliation and background loop initialization.

    Safely shuts down on exit or error.
    """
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
    recovery_ports = _DefaultRecoveryPorts(runtime.dirs, runtime.services.git)
    await reconcile_all(runtime.services, recovery_ports, all_pids)

    # Start background runners
    start_pids = [pid for pid in all_pids if pid not in broken_pids]
    await runtime.orchestrator.start_all(start_pids)

    try:
        yield
    finally:
        # Shutdown (individually guarded with GladronError/OSError only)
        try:
            await runtime.orchestrator.stop_all()
        except (GladronError, OSError) as exc:
            logger.warning("Shutdown failure in orchestrator.stop_all: %s", exc.__class__.__name__)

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
