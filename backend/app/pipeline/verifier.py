"""Verification pipeline engine executing ordered gates against detached worktrees."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Final

from sqlalchemy.orm import Session, sessionmaker

from app.codemap.blast_radius import read_file_ownership
from app.codemap.freshness import MapManager
from app.codemap.provider import CodeGraph
from app.core.config import PolicyConfig, Settings
from app.core.enums import FailureClass, GateId, GateStatus, Severity
from app.core.errors import NotFoundError
from app.core.event_log import EventLog, EventRecord
from app.core.ids import new_id
from app.core.types import Finding, make_fingerprint
from app.db.models_core import Attempt, GateResult, Module
from app.git.repo import GitRepo
from app.git.worktree import RepoOps
from app.llm.contract_tests import ContractTestSet, materialize
from app.llm.forensic import classify_failure
from app.llm.plan import module_view_from
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import Gate, GateContext, Runner, make_runner
from app.pipeline.gates.g6_audit import combine
from app.pipeline.report import (
    GATE_ORDER,
    GateOutcome,
    VerificationOutcome,
    blocking,
    merge_outcomes,
    to_gate_result_row,
)
from app.pipeline.stack import EnvPreparer, StackInfo, detect_stack
from app.techintel.tech_lock import TechLock

logger = logging.getLogger("gladron.pipeline.verifier")

__all__ = [
    "CODE_EXECUTING_GATES",
    "TAMPER_RULES",
    "Verifier",
    "VerifyRequest",
]

CODE_EXECUTING_GATES: Final[frozenset[GateId]] = frozenset({
    GateId.G1,
    GateId.G2,
    GateId.G2R,
    GateId.G2M,
    GateId.G6R,
    GateId.G7,
})

TAMPER_RULES: Final[frozenset[str]] = frozenset({
    "G0_PROTECTED_PATH",
    "G0_HOOK_TAMPER",
    "G0_CONFIG_TAMPER",
})


@dataclass(frozen=True, slots=True)
class VerifyRequest:
    """Request payload to verify a specific commit for a module attempt."""

    project_id: str
    module_id: str
    attempt_id: str
    attempt: int
    commit_sha: str
    base_ref: str
    repo_path: Path


class Verifier:
    """Orchestrates sandbox worktree isolation, environment preparation, and gate verification."""

    def __init__(
        self,
        *,
        repo_ops_factory: Callable[[Path], RepoOps],
        gates: Sequence[Gate],
        session_factory: sessionmaker[Session],
        brain_for: Callable[[str], BrainStore],
        contract_tests: Callable[[BrainStore, int], ContractTestSet | None],
        map_manager: MapManager | None,
        env_preparer: EnvPreparer,
        settings_for: Callable[[str], Settings],
        policy_for: Callable[[str], PolicyConfig],
        tech_lock_for: Callable[[str], TechLock | None],
        worktrees_root: Path,
        event_log: EventLog | None,
        publish: Callable[[EventRecord], None] | None,
        runner_factory: Callable[..., Runner] = make_runner,
        total_budget_s: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.repo_ops_factory = repo_ops_factory
        self.gates = tuple(gates)
        self.session_factory = session_factory
        self.brain_for = brain_for
        self.contract_tests = contract_tests
        self.map_manager = map_manager
        self.env_preparer = env_preparer
        self.settings_for = settings_for
        self.policy_for = policy_for
        self.tech_lock_for = tech_lock_for
        self.worktrees_root = worktrees_root.resolve()
        self.event_log = event_log
        self.publish = publish
        self.runner_factory = runner_factory
        self.total_budget_s = total_budget_s
        self.clock = clock

    def _emit_event(
        self,
        event_type: str,
        payload: Mapping[str, object],
        project_id: str,
    ) -> None:
        if self.event_log is None:
            return
        try:
            with self.session_factory() as session:
                record = self.event_log.append(
                    session,
                    project_id=project_id,
                    type=event_type,
                    payload=payload,
                )
                session.commit()
                if self.publish is not None:
                    self.publish(record)
        except Exception as exc:
            logger.warning("Failed to emit event %s: %s", event_type, exc)

    async def verify(self, request: VerifyRequest) -> VerificationOutcome:
        """Run full verification pipeline on a detached worktree for the requested commit."""
        start_time = self.clock()
        settings = self.settings_for(request.project_id)
        policy = self.policy_for(request.project_id)
        tech_lock = self.tech_lock_for(request.project_id)
        repo_ops = self.repo_ops_factory(request.repo_path)

        # 1. Create detached worktree at commit_sha under worktrees_root
        worktree_name = f"verify_{request.attempt_id}_{new_id()[:8]}"
        worktree_path = repo_ops.create_worktree(
            request.commit_sha,
            self.worktrees_root,
            name=worktree_name,
        )

        worktree_removal_ok = True
        try:
            # 2. Materialize Brain's contract tests and prepare environment
            with self.session_factory() as session:
                module_row = session.get(Module, request.module_id)
                if module_row is None:
                    raise NotFoundError(f"Module '{request.module_id}' not found")
                module_view = module_view_from(module_row)

            brain = self.brain_for(request.project_id)
            c_tests = self.contract_tests(brain, module_view.order_index)
            if c_tests is not None:
                materialize(c_tests, worktree_path)

            python_exe: Path | None = None
            try:
                python_exe, _ = self.env_preparer.prepare(worktree_path, tech_lock=tech_lock)
            except Exception as exc:
                logger.warning("EnvPreparer failed: %s", exc)
                python_exe = None

            stack_info: StackInfo = detect_stack(worktree_path, python=python_exe)

            # 3. Build trusted code map if map_manager available
            graph: CodeGraph | None = None
            if self.map_manager is not None:
                try:
                    map_res = await self.map_manager.build_trusted(
                        request.project_id,
                        worktree_path,
                        request.commit_sha,
                    )
                    if map_res.ok:
                        graph = self.map_manager.load_graph(request.project_id, request.commit_sha)
                except Exception as exc:
                    logger.warning("Map build degraded: %s", exc)
                    graph = None

            file_to_module = read_file_ownership(self.session_factory, request.project_id)

            # 4. Build GateContext
            runner: Runner = self.runner_factory(
                cwd=worktree_path,
                timeout_s=float(settings.verify_timeout_seconds),
            )
            git_repo = GitRepo(worktree_path)

            ctx = GateContext(
                project_id=request.project_id,
                module=module_view,
                attempt=request.attempt,
                worktree=worktree_path,
                base_ref=request.base_ref,
                head_sha=request.commit_sha,
                settings=settings,
                policy=policy,
                frozen_files={},
                contract_tests=c_tests,
                graph=graph,
                file_to_module=file_to_module,
                allowed_dependencies=frozenset(module_view.allowed_dependencies),
                tech_lock=tech_lock,
                stack=stack_info,
                run=runner,
                progress=lambda msg: logger.info("[%s] %s", request.project_id, msg),
                git=git_repo,
                now=lambda: datetime.now(UTC),
            )

            # Sort gates in exact GATE_ORDER
            sorted_gates = sorted(self.gates, key=lambda g: GATE_ORDER.get(g.id, 999))

            outcomes: list[GateOutcome] = []
            tamper_detected = False

            for gate in sorted_gates:
                # Check for tamper-induced code execution skipping
                if tamper_detected and gate.id in CODE_EXECUTING_GATES:
                    skip_reason = "skipped: policy violation makes execution unsafe"
                    outcomes.append(
                        GateOutcome(
                            gate=gate.id,
                            status=GateStatus.FAILED,
                            findings=(),
                            duration_ms=0,
                            output_excerpt=skip_reason,
                            degraded_reason=skip_reason,
                            data=MappingProxyType({"skipped": skip_reason}),
                        )
                    )
                    continue

                # Check total time budget for non-required gates
                elapsed = self.clock() - start_time
                if elapsed >= self.total_budget_s and not gate.required:
                    budget_reason = "time budget exceeded"
                    outcomes.append(
                        GateOutcome(
                            gate=gate.id,
                            status=GateStatus.SKIPPED_DEGRADED,
                            findings=(),
                            duration_ms=0,
                            output_excerpt=budget_reason,
                            degraded_reason=budget_reason,
                            data=MappingProxyType({"skipped": budget_reason}),
                        )
                    )
                    continue

                # Run gate with timeout
                timeout_s = float(
                    settings.verify_timeout_seconds * (3 if gate.id == GateId.G2 else 1)
                )

                self._emit_event(
                    "gate_started",
                    {
                        "gate": gate.id.value,
                        "module_id": request.module_id,
                        "attempt_id": request.attempt_id,
                    },
                    request.project_id,
                )

                gate_start = self.clock()
                try:
                    outcome = await asyncio.wait_for(
                        asyncio.to_thread(gate.run, ctx),
                        timeout=timeout_s,
                    )
                except Exception as exc:
                    duration_ms = max(0, int((self.clock() - gate_start) * 1000))
                    exc_name = exc.__class__.__name__
                    finding = Finding(
                        gate=gate.id,
                        severity=Severity.HIGH,
                        rule_id="VERIFIER_GATE_CRASHED",
                        file=None,
                        line=None,
                        message=f"Gate {gate.id.value} crashed with {exc_name}",
                        evidence=exc_name,
                        fingerprint=make_fingerprint(
                            gate.id, "VERIFIER_GATE_CRASHED", None, exc_name
                        ),
                    )
                    outcome = GateOutcome(
                        gate=gate.id,
                        status=GateStatus.FAILED,
                        findings=(finding,),
                        duration_ms=duration_ms,
                        output_excerpt=f"Gate crashed with {exc_name}",
                        degraded_reason=exc_name,
                        data=MappingProxyType({"crash": exc_name}),
                    )

                # Check strict mode for degraded required gates
                is_strict = getattr(settings, "strict_mode", False) or policy.gates.strict_mode
                if (
                    is_strict
                    and gate.required
                    and outcome.status == GateStatus.SKIPPED_DEGRADED
                ):
                    strict_msg = (
                        f"Strict mode failure: required gate {gate.id.value} "
                        f"was degraded ({outcome.degraded_reason})"
                    )
                    strict_finding = Finding(
                        gate=gate.id,
                        severity=Severity.HIGH,
                        rule_id="STRICT_MODE_DEGRADED_GATE",
                        file=None,
                        line=None,
                        message=strict_msg,
                        evidence=str(outcome.degraded_reason or ""),
                        fingerprint=make_fingerprint(
                            gate.id,
                            "STRICT_MODE_DEGRADED_GATE",
                            None,
                            str(outcome.degraded_reason or ""),
                        ),
                    )
                    outcome = GateOutcome(
                        gate=gate.id,
                        status=GateStatus.FAILED,
                        findings=(*outcome.findings, strict_finding),
                        duration_ms=outcome.duration_ms,
                        output_excerpt=outcome.output_excerpt,
                        degraded_reason=outcome.degraded_reason,
                        data=outcome.data,
                    )

                outcomes.append(outcome)

                self._emit_event(
                    "gate_finished",
                    {
                        "gate": outcome.gate.value,
                        "status": outcome.status.value,
                        "finding_count": len(outcome.findings),
                        "duration_ms": outcome.duration_ms,
                        "module_id": request.module_id,
                        "attempt_id": request.attempt_id,
                    },
                    request.project_id,
                )

                # Check if this gate (e.g. G0) reported tamper violations
                for f in outcome.findings:
                    if f.rule_id in TAMPER_RULES:
                        tamper_detected = True
                        break

            # Combine audit gate (G6) if present
            audit_outcome = next((o for o in outcomes if o.gate == GateId.G6), None)
            if audit_outcome is not None:
                authoritative = [o for o in outcomes if o.gate != GateId.G6]
                combined_outcomes = combine(authoritative, audit_outcome)
            else:
                combined_outcomes = list(outcomes)

            total_duration_ms = max(0, int((self.clock() - start_time) * 1000))
            verification_outcome = merge_outcomes(
                combined_outcomes, duration_ms=total_duration_ms
            )

            # Persist GateResults and update Attempt in DB
            with self.session_factory() as session:
                for o_item in combined_outcomes:
                    row_data = to_gate_result_row(o_item, request.attempt_id)
                    gate_res = GateResult(**row_data)
                    session.add(gate_res)

                attempt_row = session.get(Attempt, request.attempt_id)
                if attempt_row is not None:
                    attempt_row.passed = verification_outcome.passed
                    attempt_row.failure_fingerprint = verification_outcome.fingerprint or None
                    if verification_outcome.passed:
                        attempt_row.failure_class = None
                    else:
                        f_kind = classify_failure(blocking(verification_outcome.findings))
                        attempt_row.failure_class = (
                            FailureClass.POLICY if f_kind == "POLICY" else FailureClass.CODE
                        )
                    attempt_row.finished_at = datetime.now(UTC)
                session.commit()

            # Emit verification_finished event
            self._emit_event(
                "verification_finished",
                {
                    "passed": verification_outcome.passed,
                    "fingerprint": verification_outcome.fingerprint,
                    "duration_ms": verification_outcome.duration_ms,
                    "module_id": request.module_id,
                    "attempt_id": request.attempt_id,
                },
                request.project_id,
            )

            return verification_outcome

        finally:
            try:
                worktree_removal_ok = repo_ops.remove_worktree(worktree_path)
                if not worktree_removal_ok:
                    logger.warning("Worktree %s could not be completely removed", worktree_path)
            except Exception as exc:
                logger.warning("Error removing worktree %s: %s", worktree_path, exc)
