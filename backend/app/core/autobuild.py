"""Zero-touch Autonomous Greenfield Builder Service (V6-P4)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.repomap import build_repo_map
from app.core.deep_analyzer import REPO_MAP_FILE, write_graph_ignore
from app.core.enums import AutonomyMode, ModuleKind, ModuleStatus, RunState
from app.core.errors import NotFoundError
from app.core.ids import to_iso_z
from app.core.orchestrator import Orchestrator
from app.core.safe_exec import safe_run_async
from app.core.triage import Commander, CommandResult
from app.core.types import FrozenModel
from app.db import models_core
from app.db.session import session_scope
from app.llm.contract_tests import ContractTestGenerator, Stack, detect_stack
from app.llm.decomposer import Decomposer
from app.llm.inception import InceptionPipeline
from app.llm.plan import approve_plan, module_view_from, persist_plan
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore

logger = logging.getLogger(__name__)

__all__ = [
    "AutoBuildStartRequest",
    "AutoBuildStatus",
    "AutonomousBuildService",
]

AutoBuildPhase = Literal[
    "idle",
    "inception",
    "decomposing",
    "building",
    "quota_paused",
    "awaiting_decision",
    "completed",
    "halted",
]


class AutoBuildStartRequest(FrozenModel):
    """Payload to start a zero-touch autonomous greenfield or multi-module build."""

    spec: str = Field(min_length=10, max_length=40_000)
    autonomy_mode: Literal["silent_autopilot", "collaborative_partner"] = "silent_autopilot"
    unlimited_modules: bool = True


class AutoBuildStatus(FrozenModel):
    """Live status snapshot of an autonomous build run."""

    project_id: str
    run_state: str
    phase: AutoBuildPhase
    autonomy_mode: str = "silent_autopilot"
    unlimited_modules: bool = True
    total_modules: int = 0
    passed_modules: int = 0
    failed_or_halted_modules: int = 0
    current_module_id: str | None = None
    current_module_title: str | None = None
    current_attempt: int = 0
    resume_at_utc: str | None = None
    started_at_utc: str | None = None
    recent_milestones: list[str] = Field(default_factory=list)
    token_totals: dict[str, int] = Field(default_factory=dict)


class _FsmController(Protocol):
    def get_state(self, project_id: str) -> tuple[RunState, int]: ...
    def transition(
        self,
        project_id: str,
        dst: RunState,
        *,
        expected_version: int,
        reason: str,
    ) -> object: ...


def _ensure_dirs_and_gitignore(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    gitignore = repo_root / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(
            "__pycache__/\n.venv/\nnode_modules/\ndist/\n.gladron/\ngraphify-out/\n*.pyc\n",
            encoding="utf-8",
        )
    write_graph_ignore(repo_root)


async def _ensure_git_bootstrap(repo_root: Path, base_branch: str) -> list[str]:
    """Ensure repo_root exists, is a git repo, and has an initial scaffold commit."""
    notes: list[str] = []
    await asyncio.to_thread(_ensure_dirs_and_gitignore, repo_root)
    has_git = await asyncio.to_thread((repo_root / ".git").exists)
    if not has_git:
        res = await safe_run_async(["git", "init", "-b", base_branch], cwd=repo_root, timeout_s=20.0)
        if res.returncode != 0:
            await safe_run_async(["git", "init"], cwd=repo_root, timeout_s=20.0)
        notes.append(f"Initialized git repository on branch '{base_branch}'")

    await safe_run_async(
        ["git", "config", "user.email", "gladron@local"],
        cwd=repo_root,
        timeout_s=10.0,
    )
    await safe_run_async(
        ["git", "config", "user.name", "Gladron Core"],
        cwd=repo_root,
        timeout_s=10.0,
    )

    head_check = await safe_run_async(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=repo_root, timeout_s=10.0
    )
    if head_check.returncode != 0:
        await safe_run_async(
            ["git", "add", ".gitignore", ".graphifyignore"], cwd=repo_root, timeout_s=15.0
        )
        await safe_run_async(
            ["git", "commit", "-m", "[GLADRON] Initial repository bootstrap"],
            cwd=repo_root,
            timeout_s=20.0,
        )
        notes.append("Created initial scaffold commit")

    return notes


def _derive_phase(
    run_state: RunState,
    *,
    has_pause_resume_at: bool,
    autobuild_stage: str | None,
) -> AutoBuildPhase:
    if autobuild_stage == "inception":
        return "inception"
    if autobuild_stage == "decomposing":
        return "decomposing"
    if run_state == RunState.COMPLETED:
        return "completed"
    if run_state in (
        RunState.HALTED_MAX_ATTEMPTS,
        RunState.HALTED_STALLED,
        RunState.HALTED_POLICY,
        RunState.BLOCKED_INFRA,
        RunState.ABORTED,
    ):
        return "halted"
    if run_state == RunState.PAUSED:
        return "quota_paused" if has_pause_resume_at else "halted"
    if run_state in (RunState.AWAITING_DECISION, RunState.AWAITING_APPROVAL):
        return "awaiting_decision"
    if run_state in (
        RunState.PREPARING,
        RunState.DISPATCHED,
        RunState.WORKING,
        RunState.VERIFYING,
        RunState.DIAGNOSING,
    ):
        return "building"
    if run_state == RunState.INCEPTION:
        return "inception"
    return "idle"


class AutonomousBuildService:
    """Coordinates Idea -> Inception -> DAG -> Contract Tests -> Unattended Orchestrator."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        brain_for: Callable[[str], BrainStore],
        inception: InceptionPipeline,
        decomposer: Decomposer,
        contract_tests: ContractTestGenerator,
        orchestrator: Orchestrator,
        commander: Commander,
        fsm: _FsmController,
        known_dependencies_for: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        self._sf = session_factory
        self._brain_for = brain_for
        self._inception = inception
        self._decomposer = decomposer
        self._contract_tests = contract_tests
        self._orchestrator = orchestrator
        self._commander = commander
        self._fsm = fsm
        self._known_deps_for = known_dependencies_for or (lambda _pid: ())

    def _update_autobuild_meta(
        self,
        project_id: str,
        *,
        stage: str | None = None,
        milestone: str | None = None,
        autonomy_mode: str | None = None,
        unlimited_modules: bool | None = None,
        started_at_utc: str | None = None,
    ) -> None:
        with session_scope(self._sf) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                return
            sj: dict[str, Any] = dict(proj.settings_json or {})
            raw_ab = sj.get("autobuild")
            ab: dict[str, Any] = dict(raw_ab) if isinstance(raw_ab, Mapping) else {}
            if stage is not None:
                ab["stage"] = stage
            if autonomy_mode is not None:
                ab["autonomy_mode"] = autonomy_mode
            if unlimited_modules is not None:
                ab["unlimited_modules"] = unlimited_modules
                sj["auto_pilot_unlimited"] = unlimited_modules
            if started_at_utc is not None:
                ab["started_at_utc"] = started_at_utc
            if milestone:
                ms = list(ab.get("milestones", [])) if isinstance(ab.get("milestones"), list) else []
                ms.append(milestone)
                ab["milestones"] = ms[-20:]
            sj["autobuild"] = ab
            proj.settings_json = sj
            s.commit()

    async def start_autonomous_build(
        self,
        project_id: str,
        spec_text: str,
        *,
        autonomy_mode: Literal["silent_autopilot", "collaborative_partner"] = "silent_autopilot",
        unlimited_modules: bool = True,
        actor: UserActor | None = None,
    ) -> AutoBuildStatus:
        """Run full zero-touch greenfield bootstrap and kick off the unattended Orchestrator."""
        effective_actor = actor or UserActor(name="autobuild", channel="api")
        started_iso = to_iso_z(datetime.now(UTC))

        with session_scope(self._sf) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            repo_root = Path(proj.target_repo_path)
            base_branch = proj.base_branch or "main"
            proj.spec_markdown = spec_text
            proj.autonomy_mode = AutonomyMode(autonomy_mode)
            proj.auto_pilot = True
            sj = dict(proj.settings_json or {})
            sj["auto_pilot_unlimited"] = unlimited_modules
            sj["execution_policy"] = "turbo"
            proj.settings_json = sj
            s.commit()

        self._update_autobuild_meta(
            project_id,
            stage="inception",
            autonomy_mode=autonomy_mode,
            unlimited_modules=unlimited_modules,
            started_at_utc=started_iso,
            milestone="Bootstrapping workspace & git repository",
        )

        # 1. Workspace & Git bootstrap
        boot_notes = await _ensure_git_bootstrap(repo_root, base_branch)
        for note in boot_notes:
            self._update_autobuild_meta(project_id, milestone=note)

        # 2. Automated Inception
        inc_mode = AutonomyMode(autonomy_mode)
        inc_res = await self._inception.run(project_id, spec_text, mode=inc_mode, deep=False)
        if inc_res.pending_forks and autonomy_mode == "silent_autopilot":
            for fork in inc_res.pending_forks:
                chosen = next((opt for opt in fork.options if getattr(opt, "recommended", False)), None)
                if chosen is None and fork.options:
                    chosen = fork.options[0]
                if chosen is not None:
                    self._inception.answer(
                        project_id,
                        fork.id,
                        chosen.id,
                        actor=effective_actor,
                        note="Auto-selected recommended option in silent_autopilot mode",
                    )
            inc_res = await self._inception.run(project_id, spec_text, mode=inc_mode, deep=False)
            self._update_autobuild_meta(
                project_id,
                milestone="Inception finalized (recommended defaults auto-selected)",
            )
        elif inc_res.pending_forks:
            self._update_autobuild_meta(
                project_id,
                stage="awaiting_decision",
                milestone=f"Waiting for {len(inc_res.pending_forks)} architectural decision(s)",
            )
            return self.get_autobuild_status(project_id)
        else:
            self._update_autobuild_meta(project_id, milestone="Inception finalized")

        # 3. DAG Decomposition & Contract Tests
        self._update_autobuild_meta(
            project_id,
            stage="decomposing",
            milestone="Decomposing specification into atomic modules",
        )
        known_deps = self._known_deps_for(project_id)
        dec_res = await self._decomposer.decompose(project_id, spec_text, known_dependencies=known_deps)
        persist_plan(self._sf, project_id, dec_res.plan)

        # Generate Brain-owned contract tests for CONTRACT modules
        detected = detect_stack(repo_root)
        target_stack: Stack = detected if detected is not None else "python-pytest"
        with session_scope(self._sf) as s:
            contract_mods = (
                s.query(models_core.Module)
                .filter(
                    models_core.Module.project_id == project_id,
                    models_core.Module.kind == ModuleKind.CONTRACT,
                )
                .order_by(models_core.Module.order_index.asc())
                .all()
            )
            contract_views = [module_view_from(m) for m in contract_mods]

        for mod_view in contract_views:
            try:
                await self._contract_tests.generate(project_id, mod_view, stack=target_stack)
            except Exception as exc:
                logger.warning(
                    "Contract test generation skipped for module %s: %s",
                    mod_view.order_index,
                    exc,
                )

        # Seed REPO_MAP.md in Brain
        brain = self._brain_for(project_id)
        brain.scaffold()
        rm = await asyncio.to_thread(build_repo_map, repo_root, token_budget=1_800)
        if rm.text.strip():
            await asyncio.to_thread(brain.write_text, REPO_MAP_FILE, rm.text.strip() + "\n")

        approve_plan(self._sf, project_id, actor=effective_actor)
        self._update_autobuild_meta(
            project_id,
            stage="building",
            milestone=f"Approved {len(dec_res.plan.modules)}-module plan; launching autonomous orchestrator",
        )

        # 4. Transition FSM to PREPARING and launch Orchestrator
        cur_state, cur_ver = self._fsm.get_state(project_id)
        if cur_state in (
            RunState.IDLE,
            RunState.INCEPTION,
            RunState.AWAITING_APPROVAL,
            RunState.AWAITING_DECISION,
        ):
            self._fsm.transition(
                project_id,
                RunState.PREPARING,
                expected_version=cur_ver,
                reason="autonomous greenfield build started",
            )

        runner = self._orchestrator.runner(project_id)
        runner.start_loop()
        runner.wake()
        return self.get_autobuild_status(project_id)

    def get_autobuild_status(self, project_id: str) -> AutoBuildStatus:
        """Return live status of autonomous build from SQLite."""
        with session_scope(self._sf) as s:
            proj = s.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project {project_id} not found")
            sj = proj.settings_json if isinstance(proj.settings_json, Mapping) else {}
            ab = sj.get("autobuild", {}) if isinstance(sj.get("autobuild"), Mapping) else {}
            pause = sj.get("pause", {}) if isinstance(sj.get("pause"), Mapping) else {}
            resume_at = str(pause.get("resume_at")) if pause.get("resume_at") else None
            mods = (
                s.query(models_core.Module)
                .filter(models_core.Module.project_id == project_id)
                .order_by(models_core.Module.order_index.asc())
                .all()
            )
            passed = sum(1 for m in mods if m.status == ModuleStatus.PASSED)
            failed_or_halted = sum(
                1 for m in mods if m.status in (ModuleStatus.HALTED, ModuleStatus.DIRTY)
            )
            cur_mod = (
                next((m for m in mods if m.id == proj.current_module_id), None)
                or next((m for m in mods if m.status == ModuleStatus.IN_PROGRESS), None)
                or next((m for m in mods if m.status == ModuleStatus.READY), None)
            )
            cur_att = 0
            if cur_mod is not None:
                att_row = (
                    s.query(models_core.Attempt)
                    .filter(models_core.Attempt.module_id == cur_mod.id)
                    .order_by(models_core.Attempt.number.desc())
                    .first()
                )
                cur_att = att_row.number if att_row is not None else cur_mod.code_attempts

            ab_stage = str(ab.get("stage")) if ab.get("stage") else None
            phase = _derive_phase(
                proj.run_state,
                has_pause_resume_at=resume_at is not None,
                autobuild_stage=ab_stage if proj.run_state == RunState.IDLE else None,
            )
            milestones = (
                [str(x) for x in ab.get("milestones", [])]
                if isinstance(ab.get("milestones"), list)
                else []
            )
            return AutoBuildStatus(
                project_id=project_id,
                run_state=proj.run_state.value,
                phase=phase,
                autonomy_mode=str(ab.get("autonomy_mode", proj.autonomy_mode.value)),
                unlimited_modules=bool(sj.get("auto_pilot_unlimited", True)),
                total_modules=len(mods),
                passed_modules=passed,
                failed_or_halted_modules=failed_or_halted,
                current_module_id=cur_mod.id if cur_mod else None,
                current_module_title=cur_mod.title if cur_mod else None,
                current_attempt=cur_att,
                resume_at_utc=resume_at,
                started_at_utc=str(ab.get("started_at_utc")) if ab.get("started_at_utc") else None,
                recent_milestones=milestones,
                token_totals={},
            )

    def pause(self, project_id: str, *, actor: UserActor | None = None) -> CommandResult:
        """Pause an active autonomous build cleanly."""
        return self._commander.pause(
            project_id,
            actor=actor or UserActor(name="local-user", channel="api"),
        )

    def resume(self, project_id: str, *, actor: UserActor | None = None) -> CommandResult:
        """Resume a paused autonomous build."""
        res = self._commander.resume(
            project_id,
            actor=actor or UserActor(name="local-user", channel="api"),
        )
        runner = self._orchestrator.runner(project_id)
        runner.start_loop()
        runner.wake()
        return res

    def abort(self, project_id: str, *, actor: UserActor | None = None) -> CommandResult:
        """Abort an autonomous build."""
        return self._commander.abort(
            project_id,
            actor=actor or UserActor(name="local-user", channel="api"),
        )
