"""Technology radar for proactive dependency upgrade monitoring, classification, and maintenance modules."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from packaging.version import InvalidVersion, Version
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import ModuleKind, ModuleStatus, ProposalKind, ProposalStatus
from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import new_id, to_iso_z, utcnow
from app.db.models_core import Module
from app.db.models_ext import UpdateProposal
from app.memory.actor import UserActor
from app.memory.proposals import ProposalService
from app.techintel.flow import MetadataSource
from app.techintel.registries.advisories import OsvVuln
from app.techintel.resolver import (
    Candidate,
    ResolveContext,
    candidates_from_npm,
    candidates_from_pypi,
    classify_update,
    eligible_upgrade,
    select_version,
)
from app.techintel.tech_lock import load_lock

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RadarFinding:
    """Individual dependency upgrade recommendation detected by TechRadar."""

    component_id: str
    current: str | None
    proposed: str
    severity: Literal["SECURITY", "EOL", "PATCH", "MINOR", "MAJOR"]
    evidence: tuple[Mapping[str, object], ...]
    update_proposal_id: str | None = None


@dataclass(frozen=True, slots=True)
class RadarReport:
    """Full scan report detailing checked components, findings, and diagnostic errors."""

    project_id: str | None
    checked: int
    findings: tuple[RadarFinding, ...]
    errors: tuple[str, ...]
    refreshed_at: str
    offline: bool


class TechRadar:
    """Proactively scans project dependencies for security vulnerabilities, EOL, and upgrades."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        metadata: MetadataSource,
        lock_path_for: Callable[[str | None], Path],
        context_for: Callable[[str], ResolveContext],
        proposals: ProposalService,
        ttl_s: float = 86400.0,
        clock: Callable[[], datetime] = utcnow,
        on_refresh: Callable[[], None] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.metadata = metadata
        self.lock_path_for = lock_path_for
        self.context_for = context_for
        self.proposals = proposals
        self.ttl_s = ttl_s
        self.clock = clock
        self.on_refresh = on_refresh
        self._cache: dict[str | None, tuple[float, RadarReport]] = {}
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        """Signal any in-progress radar refresh to stop promptly (e.g. on shutdown)."""
        self._cancel_event.set()

    def reset_cancel(self) -> None:
        """Clear a prior cancellation signal."""
        self._cancel_event.clear()

    def _is_cancelled(self, cancel_event: threading.Event | None) -> bool:
        return self._cancel_event.is_set() or (
            cancel_event is not None and cancel_event.is_set()
        )

    def _check_security_fix(
        self,
        current_vulns: Sequence[OsvVuln],
        proposed: str,
    ) -> tuple[bool, list[dict[str, object]]]:
        has_security = False
        evidence: list[dict[str, object]] = []
        for v in current_vulns:
            v_id = str(v.id)
            v_sev = str(v.severity)
            for fix_ver in v.fixed_in:
                try:
                    if Version(proposed) >= Version(fix_ver):
                        has_security = True
                        evidence.append(
                            {
                                "kind": "security_fix",
                                "vuln_id": v_id,
                                "severity": v_sev,
                                "fixed_in": fix_ver,
                                "proposed": proposed,
                            }
                        )
                except InvalidVersion as exc:
                    logger.debug("Invalid version in fixed_in: %s", exc)
        return has_security, evidence

    def refresh(
        self,
        project_id: str | None,
        *,
        force: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> RadarReport:
        """Scan project lockfile components, detect upgrades, create proposals, and return report."""
        now = self.clock()
        now_ts = now.timestamp()
        lock_path = self.lock_path_for(project_id)
        state_path = lock_path.with_name("radar_state.json")

        if not force:
            cached = self._cache.get(project_id)
            if cached is not None:
                cached_ts, cached_report = cached
                if now_ts - cached_ts < self.ttl_s:
                    return cached_report

            if state_path.is_file():
                try:
                    data = json.loads(state_path.read_text(encoding="utf-8"))
                    file_ts = float(data.get("timestamp", 0.0))
                    if now_ts - file_ts < self.ttl_s:
                        rep_dict = data.get("report", {})
                        raw_findings = rep_dict.get("findings", [])
                        disk_findings = [
                            RadarFinding(
                                component_id=f["component_id"],
                                current=f.get("current"),
                                proposed=f["proposed"],
                                severity=f["severity"],
                                evidence=tuple(f.get("evidence", ())),
                                update_proposal_id=f.get("update_proposal_id"),
                            )
                            for f in raw_findings
                        ]
                        disk_report = RadarReport(
                            project_id=rep_dict.get("project_id"),
                            checked=int(rep_dict.get("checked", 0)),
                            findings=tuple(disk_findings),
                            errors=tuple(rep_dict.get("errors", ())),
                            refreshed_at=str(rep_dict.get("refreshed_at", "")),
                            offline=bool(rep_dict.get("offline", False)),
                        )
                        self._cache[project_id] = (file_ts, disk_report)
                        return disk_report
                except Exception as exc:
                    logger.debug("Failed reading cached radar_state.json: %s", exc)

        if not lock_path.is_file():
            err_msg = f"Lock file not found: {lock_path}"
            return RadarReport(
                project_id=project_id,
                checked=0,
                findings=(),
                errors=(err_msg,),
                refreshed_at=to_iso_z(now),
                offline=False,
            )

        try:
            lock = load_lock(lock_path)
        except Exception as exc:
            return RadarReport(
                project_id=project_id,
                checked=0,
                findings=(),
                errors=(f"Failed loading tech-lock: {exc}",),
                refreshed_at=to_iso_z(now),
                offline=False,
            )

        context = self.context_for(project_id or "")
        findings: list[RadarFinding] = []
        errors: list[str] = []
        checked_count = 0
        has_non_package = False
        cancelled = False

        for comp in lock.components:
            if self._is_cancelled(cancel_event):
                cancelled = True
                break
            if comp.kind not in ("python-package", "npm-package"):
                has_non_package = True
                continue

            checked_count += 1
            candidates: list[Candidate] = []
            vulns_by_version: dict[str, Sequence[OsvVuln]] = {}

            try:
                if comp.kind == "python-package":
                    pypi_proj = self.metadata.pypi(comp.id)
                    if pypi_proj is None:
                        errors.append(f"{comp.id}: package not found in PyPI registry")
                        continue
                    for v in pypi_proj.releases:
                        if self._is_cancelled(cancel_event):
                            cancelled = True
                            break
                        vulns_by_version[v] = tuple(self.metadata.osv("PyPI", comp.id, v))
                    if cancelled:
                        break
                    candidates = candidates_from_pypi(pypi_proj, vulns_by_version)
                else:
                    npm_pkg = self.metadata.npm(comp.id)
                    if npm_pkg is None:
                        errors.append(f"{comp.id}: package not found in npm registry")
                        continue
                    for v in npm_pkg.versions:
                        if self._is_cancelled(cancel_event):
                            cancelled = True
                            break
                        vulns_by_version[v] = tuple(self.metadata.osv("npm", comp.id, v))
                    if cancelled:
                        break
                    candidates = candidates_from_npm(npm_pkg, vulns_by_version)
            except Exception as exc:
                errors.append(f"{comp.id}: fetch failed: {exc}")
                continue

            try:
                selection = select_version(candidates, context, now, current_pinned=comp.pinned)
                up_cand = eligible_upgrade(selection, current_pinned=comp.pinned)
            except Exception as exc:
                errors.append(f"{comp.id}: resolution failed: {exc}")
                continue

            if up_cand is None:
                continue

            proposed = up_cand.version
            current = comp.pinned

            current_vulns = vulns_by_version.get(current, []) if current is not None else []
            has_sec, sec_evidence = self._check_security_fix(current_vulns, proposed)

            is_eol = False
            if comp.status == "EOL" or comp.eol_date is not None:
                is_eol = True
            elif current is not None:
                for c in candidates:
                    if c.version == current and c.eol:
                        is_eol = True
                        break

            severity: Literal["SECURITY", "EOL", "PATCH", "MINOR", "MAJOR"]
            evidence_list: list[dict[str, object]] = []

            if has_sec:
                severity = "SECURITY"
                evidence_list.extend(sec_evidence)
            elif is_eol:
                severity = "EOL"
                evidence_list.append(
                    {
                        "kind": "eol",
                        "current": current,
                        "detail": "current pinned release is marked end-of-life",
                    }
                )
            else:
                severity = classify_update(current, proposed) if current is not None else "MAJOR"
                evidence_list.append(
                    {
                        "kind": "version_update",
                        "current": current,
                        "proposed": proposed,
                        "level": severity,
                    }
                )

            evidence_tuple = tuple(evidence_list)

            # Persist proposal row idempotently
            up_id: str | None = None
            with self.session_factory() as session:
                existing_proposal = session.scalar(
                    select(UpdateProposal).where(
                        UpdateProposal.project_id == project_id,
                        UpdateProposal.component_id == comp.id,
                        UpdateProposal.proposed_version == proposed,
                        UpdateProposal.status == ProposalStatus.PENDING,
                    )
                )
                if existing_proposal is not None:
                    up_id = existing_proposal.id
                else:
                    up_id = new_id()
                    proposal_row = UpdateProposal(
                        id=up_id,
                        project_id=project_id,
                        component_id=comp.id,
                        current_version=current,
                        proposed_version=proposed,
                        severity=severity,
                        status=ProposalStatus.PENDING,
                        evidence_json=[dict(e) for e in evidence_tuple],
                    )
                    session.add(proposal_row)
                    session.commit()

                    if project_id is not None:
                        self.proposals.create(
                            project_id=project_id,
                            kind=ProposalKind.DEPENDENCY_UPDATE,
                            source_event=f"radar:{comp.id}:{proposed}",
                            text=f"{comp.id} {current} -> {proposed} ({severity})",
                            payload={
                                "update_proposal_id": up_id,
                                "component_id": comp.id,
                                "current_version": current,
                                "proposed_version": proposed,
                                "severity": severity,
                            },
                        )

            findings.append(
                RadarFinding(
                    component_id=comp.id,
                    current=current,
                    proposed=proposed,
                    severity=severity,
                    evidence=evidence_tuple,
                    update_proposal_id=up_id,
                )
            )

        if cancelled:
            errors.append("radar refresh cancelled during shutdown")
            return RadarReport(
                project_id=project_id,
                checked=checked_count,
                findings=tuple(findings),
                errors=tuple(errors),
                refreshed_at=to_iso_z(now),
                offline=False,
            )

        if has_non_package:
            errors.append("runtime/tool/action radar not implemented in this module")

        report = RadarReport(
            project_id=project_id,
            checked=checked_count,
            findings=tuple(findings),
            errors=tuple(errors),
            refreshed_at=to_iso_z(now),
            offline=False,
        )

        self._cache[project_id] = (now_ts, report)
        try:
            state_payload = {
                "timestamp": now_ts,
                "report": {
                    "project_id": report.project_id,
                    "checked": report.checked,
                    "findings": [
                        {
                            "component_id": f.component_id,
                            "current": f.current,
                            "proposed": f.proposed,
                            "severity": f.severity,
                            "evidence": [dict(e) for e in f.evidence],
                            "update_proposal_id": f.update_proposal_id,
                        }
                        for f in report.findings
                    ],
                    "errors": list(report.errors),
                    "refreshed_at": report.refreshed_at,
                    "offline": report.offline,
                },
            }
            state_path.write_text(json.dumps(state_payload, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug("Failed saving radar_state.json: %s", exc)

        if self.on_refresh is not None:
            try:
                self.on_refresh()
            except Exception as exc:
                logger.warning("on_refresh callback failed: %s", exc)

        return report

    async def run_forever(
        self,
        project_ids: Callable[[], Sequence[str | None]],
        *,
        interval_s: float,
        stop: asyncio.Event,
    ) -> None:
        """Continuously refresh radar for projects at interval_s until stop event is set."""
        while not stop.is_set():
            pids = project_ids()
            for pid in pids:
                if stop.is_set():
                    break
                try:
                    await asyncio.to_thread(self.refresh, pid)
                except Exception as exc:
                    logger.warning("Error refreshing radar for project %s: %s", pid, exc)

            if stop.is_set():
                break

            try:
                await asyncio.wait_for(stop.wait(), timeout=interval_s)
            except TimeoutError:
                _timed_out = True

    def create_maint_module(
        self,
        project_id: str,
        update_proposal_id: str,
        *,
        actor: UserActor,
    ) -> str:
        """Generate a MAINT module for an approved update proposal."""
        if not isinstance(actor, UserActor):
            raise ValidationFailure("create_maint_module requires an authenticated UserActor")

        with self.session_factory() as session:
            proposal = session.scalar(
                select(UpdateProposal).where(
                    UpdateProposal.id == update_proposal_id,
                    UpdateProposal.project_id == project_id,
                )
            )
            if proposal is None:
                raise NotFoundError(
                    f"UpdateProposal {update_proposal_id!r} not found for project {project_id!r}"
                )

            if proposal.status != ProposalStatus.PENDING:
                msg = f"UpdateProposal {update_proposal_id!r} is not PENDING (status: {proposal.status})"
                raise ValidationFailure(msg)

            max_order = session.scalar(
                select(func.max(Module.order_index)).where(Module.project_id == project_id)
            )
            order_index = 0 if max_order is None else max_order + 1

            lock_path = self.lock_path_for(project_id)
            comp_kind: str | None = None
            if lock_path.is_file():
                try:
                    lock = load_lock(lock_path)
                    comp = lock.get(proposal.component_id)
                    if comp is not None:
                        comp_kind = comp.kind
                except Exception as exc:
                    logger.debug("Failed loading lock for component kind: %s", exc)

            if comp_kind == "python-package":
                allowed_paths = [
                    "requirements*.in",
                    "requirements*.lock",
                    "tech-lock.json",
                ]
            elif comp_kind == "npm-package":
                allowed_paths = [
                    "package.json",
                    "package-lock.json",
                    "tech-lock.json",
                ]
            else:
                allowed_paths = [
                    "requirements*.in",
                    "requirements*.lock",
                    "package.json",
                    "package-lock.json",
                    "tech-lock.json",
                ]

            acceptance_criteria = [
                f"The lockfile pins {proposal.component_id} exactly to {proposal.proposed_version}",
                "All gates pass with no new findings",
                "No other dependency changes",
            ]

            mod_id = new_id()
            module = Module(
                id=mod_id,
                project_id=project_id,
                kind=ModuleKind.MAINT,
                order_index=order_index,
                title=f"Update {proposal.component_id} to {proposal.proposed_version}",
                description="",
                acceptance_criteria=acceptance_criteria,
                allowed_paths=allowed_paths,
                allowed_dependencies=[proposal.component_id],
                risk_tags=["maint", proposal.severity.lower()],
                status=ModuleStatus.READY,
            )
            session.add(module)
            proposal.status = ProposalStatus.APPROVED
            session.commit()
            return mod_id
