"""Blocking Analyze -> AI Audit & Synthesis -> Non-Destructive Sync -> Verify-Until-GREEN pipeline."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from app.audit.code_intel import flatten_verify_commands
from app.audit.phase_a import PhaseAReport, run_phase_a_scan, scan_environment_hazards
from app.audit.phase_b import (
    PhaseBReport,
    apply_brain_synthesis,
    run_phase_b_audit_async,
)
from app.brain_studio.verifier import ProjectHealthLedger, verify_project_live
from app.core.ids import to_iso_z
from app.core.types import FrozenModel
from app.llm.types import ProviderClient
from app.sync.compiler import IdeName, apply_sync
from app.sync.fleet import FleetManager

JobStatus = Literal["queued", "running", "completed", "action_required", "failed", "cancelled"]


class JobEvent(FrozenModel):
    """Single SSE progress event emitted by the Brain Studio pipeline."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    seq: int
    ts: str
    stage: str
    message: str
    awaiting_green: bool = True


class BrainJobState(FrozenModel):
    """Snapshot of a running or finished Brain Studio integration job."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    project_id: str
    status: JobStatus
    stage: str
    awaiting_green: bool = True
    repair_cycle: int = 0
    started_at: str
    finished_at: str | None = None
    error: str | None = None
    events: list[JobEvent] = Field(default_factory=list)


class BrainStudioPipeline:
    """Async job orchestrator persisting health, Phase A radar, and Phase B AI findings per project."""

    def __init__(
        self,
        fleet: FleetManager,
        *,
        edge_binary: Path | None = None,
        providers: Mapping[str, ProviderClient] | None = None,
        require_ai: bool = False,
    ) -> None:
        self._fleet = fleet
        self._edge_binary = edge_binary
        self._providers = providers
        self._require_ai = require_ai
        self._jobs: dict[str, BrainJobState] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._health: dict[str, ProjectHealthLedger] = {}
        self._phase_a: dict[str, PhaseAReport] = {}
        self._phase_b: dict[str, PhaseBReport] = {}

    def get_job(self, job_id: str) -> BrainJobState | None:
        return self._jobs.get(job_id)

    def _health_cache_path(self, project_id: str) -> Path:
        return self._fleet.state_dir / "indexes" / project_id / "health_ledger.json"

    def set_health(self, project_id: str, ledger: ProjectHealthLedger) -> None:
        self._health[project_id] = ledger
        cache_path = self._health_cache_path(project_id)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.parent / f".health_ledger.json.tmp.{os.getpid()}"
            tmp.write_text(
                json.dumps(ledger.model_dump(mode="json"), indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            tmp.replace(cache_path)
        except OSError:
            return

    def get_health(self, project_id: str) -> ProjectHealthLedger | None:
        cached = self._health.get(project_id)
        if cached is not None:
            return cached
        cache_path = self._health_cache_path(project_id)
        if not cache_path.is_file():
            return None
        try:
            raw: object = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                ledger = ProjectHealthLedger.model_validate(raw)
                self._health[project_id] = ledger
                return ledger
        except (OSError, ValueError):
            return None
        return None

    def get_phase_a(self, project_id: str) -> PhaseAReport | None:
        return self._phase_a.get(project_id)

    def get_phase_b(self, project_id: str) -> PhaseBReport | None:
        return self._phase_b.get(project_id)

    def mark_finding_applied(self, project_id: str, finding_id: str) -> None:
        rep = self._phase_b.get(project_id)
        if rep is None:
            return
        updated_findings = [
            f.model_copy(update={"applied": True}) if f.id == finding_id else f
            for f in rep.findings
        ]
        self._phase_b[project_id] = rep.model_copy(update={"findings": updated_findings})

    def cancel_job(self, job_id: str) -> bool:
        ev = self._cancel_events.get(job_id)
        if ev is None:
            return False
        ev.set()
        return True

    def start_job(
        self,
        project_id: str,
        *,
        run_phase_b: bool = True,
        selected_ides: Sequence[IdeName] | None = None,
        companion_enabled: bool | None = None,
        model_id: str | None = None,
        effort_tier: str | None = None,
        configured_models: Sequence[tuple[str, str]] | None = None,
    ) -> BrainJobState:
        job_id = uuid.uuid4().hex[:16]
        now = to_iso_z(datetime.now(UTC))
        effective_phase_b = True if self._require_ai else run_phase_b
        state = BrainJobState(
            job_id=job_id,
            project_id=project_id,
            status="queued",
            stage="initializing",
            awaiting_green=True,
            started_at=now,
        )
        cancel_ev = asyncio.Event()
        self._jobs[job_id] = state
        self._cancel_events[job_id] = cancel_ev
        task = asyncio.create_task(
            self._execute(
                job_id,
                project_id,
                cancel_ev,
                run_phase_b=effective_phase_b,
                selected_ides=selected_ides,
                companion_enabled=companion_enabled,
                model_id=model_id,
                effort_tier=effort_tier,
                configured_models=list(configured_models) if configured_models is not None else None,
            )
        )
        self._tasks[job_id] = task
        return state

    def _emit(
        self,
        job_id: str,
        *,
        stage: str,
        message: str,
        status: JobStatus | None = None,
        awaiting_green: bool = True,
        repair_cycle: int | None = None,
        finished_at: str | None = None,
        error: str | None = None,
    ) -> None:
        cur = self._jobs[job_id]
        ev = JobEvent(
            seq=len(cur.events) + 1,
            ts=to_iso_z(datetime.now(UTC)),
            stage=stage,
            message=message,
            awaiting_green=awaiting_green,
        )
        self._jobs[job_id] = cur.model_copy(
            update={
                "status": status or cur.status,
                "stage": stage,
                "awaiting_green": awaiting_green,
                "repair_cycle": repair_cycle if repair_cycle is not None else cur.repair_cycle,
                "finished_at": finished_at if finished_at is not None else cur.finished_at,
                "error": error if error is not None else cur.error,
                "events": [*cur.events, ev],
            }
        )

    async def _execute(
        self,
        job_id: str,
        project_id: str,
        cancel_ev: asyncio.Event,
        *,
        run_phase_b: bool,
        selected_ides: Sequence[IdeName] | None,
        companion_enabled: bool | None,
        model_id: str | None = None,
        effort_tier: str | None = None,
        configured_models: Sequence[tuple[str, str]] | None = None,
    ) -> None:
        proj = self._fleet.get_project(project_id)
        if proj is None:
            self._emit(
                job_id,
                stage="error",
                message=f"Project {project_id} not found in fleet.",
                status="failed",
                awaiting_green=False,
                finished_at=to_iso_z(datetime.now(UTC)),
                error="Project not found",
            )
            return

        repo_root = Path(proj.repo_root)
        ides = list(selected_ides) if selected_ides is not None else list(proj.selected_ides)
        companion = proj.companion_enabled if companion_enabled is None else companion_enabled
        self._fleet.update_project_config(
            project_id,
            selected_ides=ides,
            companion_enabled=companion,
        )

        try:
            # Snapshot project BEFORE any artifact write or sync so Rollback is always 100% lossless.
            await asyncio.to_thread(self._fleet.backup_project, project_id)

            self._emit(
                job_id,
                stage="phase_a",
                message=(
                    "Running Phase A: AST CodeMap, PageRank RepoMap, HybridRetriever, "
                    "Verify Suites & Live Tech Radar..."
                ),
                status="running",
            )
            phase_a = await asyncio.to_thread(
                run_phase_a_scan,
                repo_root,
                probe_tools=True,
                live_registries=True,
                include_code_intel=True,
                write_artifacts=True,
                run_tool_audit=True,
            )
            self._phase_a[project_id] = phase_a
            if phase_a.code_intel is not None:
                ci = phase_a.code_intel
                sarif_cnt = (
                    len(phase_a.sarif_summary.findings) if phase_a.sarif_summary is not None else 0
                )
                sarif_tools = (
                    len(phase_a.sarif_summary.tools) if phase_a.sarif_summary is not None else 0
                )
                self._emit(
                    job_id,
                    stage="phase_a",
                    message=(
                        f"Phase A complete: {ci.symbols_count} AST symbols, {ci.edges_count} edges, "
                        f"RepoMap {ci.repomap_tokens} tok, {len(ci.verify_suites)} verify suite(s), "
                        f"{sarif_tools} SARIF scanner(s) ({sarif_cnt} signals), "
                        f"{len(phase_a.dependencies)} deps (live={phase_a.registries_checked})."
                    ),
                )

            if cancel_ev.is_set():
                self._emit(
                    job_id,
                    stage="cancelled",
                    message="Cancelled by user.",
                    status="cancelled",
                    awaiting_green=False,
                    finished_at=to_iso_z(datetime.now(UTC)),
                )
                return

            phase_b: PhaseBReport | None = None
            if run_phase_b:
                chosen_model = model_id or "deterministic-readonly"
                tier_note = f" (effort={effort_tier})" if effort_tier else ""
                self._emit(
                    job_id,
                    stage="phase_b",
                    message=(
                        f"Running Phase B read-only AI deep audit & Brain synthesis "
                        f"with {chosen_model}{tier_note}..."
                    ),
                )
                phase_b = await run_phase_b_audit_async(
                    repo_root,
                    phase_a,
                    model_id=chosen_model,
                    effort_tier=effort_tier,
                    providers=self._providers,
                    configured_models=configured_models,
                )
                if phase_b.ai_executed and not phase_b.ai_error:
                    sk_note = (
                        f", cross-model={phase_b.skeptic_model} "
                        f"(filtered {phase_b.filtered_false_positives} FP)"
                        if phase_b.skeptic_model
                        else ""
                    )
                    self._emit(
                        job_id,
                        stage="phase_b",
                        message=(
                            f"Phase B AI complete ({phase_b.model_used}{sk_note}): "
                            f"{len(phase_b.findings)} finding(s), "
                            f"tokens={phase_b.tokens_in} in / {phase_b.tokens_out} out."
                        ),
                    )
                elif phase_b.ai_error:
                    self._emit(
                        job_id,
                        stage="phase_b",
                        message=f"Phase B AI notice ({phase_b.model_used}): {phase_b.ai_error}",
                    )
                self._phase_b[project_id] = phase_b
                if cancel_ev.is_set():
                    self._emit(
                        job_id,
                        stage="cancelled",
                        message="Cancelled by user.",
                        status="cancelled",
                        awaiting_green=False,
                        finished_at=to_iso_z(datetime.now(UTC)),
                    )
                    return

            discovered_cmds = (
                flatten_verify_commands(phase_a.code_intel.verify_suites)
                if phase_a.code_intel is not None
                else []
            )
            self._emit(
                job_id,
                stage="sync",
                message=(
                    "Non-destructively merging .devbrain/, migrating legacy plugins "
                    "& syncing selected IDE adapters..."
                ),
            )
            sync_res = await asyncio.to_thread(
                apply_sync,
                repo_root,
                ides,
                companion_enabled=companion,
                edge_binary_path=self._edge_binary,
                verify_commands=discovered_cmds,
            )
            if sync_res.migrated_legacy_plugins:
                migrated_csv = ", ".join(sync_res.migrated_legacy_plugins)
                self._emit(
                    job_id,
                    stage="sync",
                    message=f"Archived legacy Python plugin(s): {migrated_csv}",
                )

            if phase_b is not None and phase_b.synthesis is not None:
                syn_files = await asyncio.to_thread(apply_brain_synthesis, repo_root, phase_b.synthesis)
                if syn_files:
                    phase_b = phase_b.model_copy(update={"synthesis_applied": True})
                    self._phase_b[project_id] = phase_b
                    self._emit(
                        job_id,
                        stage="sync",
                        message=f"Merged project-specific AI Brain synthesis into {', '.join(syn_files)}.",
                    )

            # Re-evaluate environment hazards AFTER sync/migration so resolved conflicts clear.
            refreshed_hazards = await asyncio.to_thread(scan_environment_hazards, repo_root)
            phase_a = phase_a.model_copy(update={"hazards": refreshed_hazards})
            self._phase_a[project_id] = phase_a

            ledger: ProjectHealthLedger | None = None
            for cycle in range(1, 4):
                if cancel_ev.is_set():
                    self._emit(
                        job_id,
                        stage="cancelled",
                        message="Cancelled by user.",
                        status="cancelled",
                        awaiting_green=False,
                        finished_at=to_iso_z(datetime.now(UTC)),
                    )
                    return
                self._emit(
                    job_id,
                    stage="verify",
                    message=f"Live Verify-Until-GREEN cycle {cycle}/3...",
                    repair_cycle=cycle,
                )
                ledger = await asyncio.to_thread(
                    verify_project_live,
                    project_id,
                    repo_root,
                    ides,
                    companion_enabled=companion,
                    edge_binary=self._edge_binary,
                    phase_a=phase_a,
                    phase_b=phase_b,
                    needs_codex_retrust=sync_res.needs_codex_retrust,
                )
                self.set_health(project_id, ledger)
                if ledger.overall_status != "FAIL":
                    break
                if cycle < 3:
                    sync_res = await asyncio.to_thread(
                        apply_sync,
                        repo_root,
                        ides,
                        companion_enabled=companion,
                        edge_binary_path=self._edge_binary,
                        verify_commands=discovered_cmds,
                    )

            if ledger is None:
                raise RuntimeError("Verify-Until-GREEN loop exited without a health ledger.")
            self._fleet.mark_synced(project_id, health_status=ledger.overall_status)
            final_status: JobStatus = (
                "completed"
                if ledger.overall_status == "GREEN"
                else ("action_required" if ledger.overall_status == "ACTION_REQUIRED" else "failed")
            )
            self._emit(
                job_id,
                stage="done",
                message=f"Pipeline finished with overall status {ledger.overall_status}.",
                status=final_status,
                awaiting_green=False,
                finished_at=to_iso_z(datetime.now(UTC)),
            )
        except Exception as exc:
            self._emit(
                job_id,
                stage="error",
                message=f"Pipeline error: {exc}",
                status="failed",
                awaiting_green=False,
                finished_at=to_iso_z(datetime.now(UTC)),
                error=str(exc),
            )
