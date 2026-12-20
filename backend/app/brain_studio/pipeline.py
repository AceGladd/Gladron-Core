"""Blocking multi-stage Analyze -> Audit -> Sync -> Verify-Until-GREEN pipeline."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from app.audit.phase_a import PhaseAReport, run_phase_a_scan
from app.audit.phase_b import PhaseBReport, run_phase_b_audit
from app.brain_studio.verifier import ProjectHealthLedger, verify_project_live
from app.core.ids import to_iso_z
from app.core.types import FrozenModel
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
    """Async job orchestrator persisting health, Phase A radar, and Phase B findings per project."""

    def __init__(self, fleet: FleetManager, *, edge_binary: Path | None = None) -> None:
        self._fleet = fleet
        self._edge_binary = edge_binary
        self._jobs: dict[str, BrainJobState] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._health: dict[str, ProjectHealthLedger] = {}
        self._phase_a: dict[str, PhaseAReport] = {}
        self._phase_b: dict[str, PhaseBReport] = {}

    def get_job(self, job_id: str) -> BrainJobState | None:
        return self._jobs.get(job_id)

    def get_health(self, project_id: str) -> ProjectHealthLedger | None:
        return self._health.get(project_id)

    def get_phase_a(self, project_id: str) -> PhaseAReport | None:
        return self._phase_a.get(project_id)

    def get_phase_b(self, project_id: str) -> PhaseBReport | None:
        return self._phase_b.get(project_id)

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
    ) -> BrainJobState:
        job_id = uuid.uuid4().hex[:16]
        now = to_iso_z(datetime.now(UTC))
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
                run_phase_b=run_phase_b,
                selected_ides=selected_ides,
                companion_enabled=companion_enabled,
                model_id=model_id,
                effort_tier=effort_tier,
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
            self._emit(
                job_id, stage="phase_a", message="Running Phase A deterministic scan...", status="running"
            )
            phase_a = await asyncio.to_thread(run_phase_a_scan, repo_root)
            self._phase_a[project_id] = phase_a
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

            if run_phase_b:
                chosen_model = model_id or "deterministic-readonly"
                tier_note = f" (effort={effort_tier})" if effort_tier else ""
                self._emit(
                    job_id,
                    stage="phase_b",
                    message=f"Running Phase B read-only audit with {chosen_model}{tier_note}...",
                )
                phase_b = await asyncio.to_thread(
                    run_phase_b_audit,
                    repo_root,
                    phase_a,
                    model_used=chosen_model,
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

            self._emit(job_id, stage="sync", message="Syncing .devbrain/ and selected IDE adapters...")
            self._fleet.backup_project(project_id)
            sync_res = await asyncio.to_thread(
                apply_sync,
                repo_root,
                ides,
                companion_enabled=companion,
                edge_binary_path=self._edge_binary,
            )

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
                    needs_codex_retrust=sync_res.needs_codex_retrust,
                )
                self._health[project_id] = ledger
                if ledger.overall_status != "FAIL":
                    break
                if cycle < 3:
                    sync_res = await asyncio.to_thread(
                        apply_sync,
                        repo_root,
                        ides,
                        companion_enabled=companion,
                        edge_binary_path=self._edge_binary,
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
