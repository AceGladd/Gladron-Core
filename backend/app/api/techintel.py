"""API router for techintel: tech-lock, components, update radar, proposals, and dependency flow."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.auth import TokenAuth
from app.core.deep_analyzer import discover_project_suites
from app.core.enums import ProposalStatus
from app.core.errors import ValidationFailure
from app.core.middleware import make_auth_dependency
from app.core.task_loop import AutonomousTaskLoop, GateCheckSummary, verify_workspace_changes
from app.core.types import FrozenModel
from app.db.models_ext import DependencyProfile, TechComponent, UpdateProposal
from app.memory.actor import UserActor
from app.memory.brain_store import validate_project_id
from app.memory.context_builder import BatchCompactionPolicy
from app.techintel.flow import DependencyFlow
from app.techintel.radar import TechRadar
from app.techintel.tech_lock import load_lock

logger = logging.getLogger(__name__)

_HIGH_VULN_SEVERITIES: frozenset[str] = frozenset({"HIGH", "CRITICAL"})
_MANIFEST_REL_PATHS: tuple[str, ...] = (
    "pyproject.toml",
    "backend/pyproject.toml",
    "package.json",
    "frontend/package.json",
)


class RefreshRequestBody(FrozenModel):
    """Payload to trigger proactive radar scan."""

    project_id: str | None = None
    force: bool = False


class ProposeRequestBody(FrozenModel):
    """Payload to evaluate and propose adding a new dependency."""

    project_id: str | None = None
    name: str
    ecosystem: Literal["pypi", "npm"]
    purpose: str


class MaintRequestBody(FrozenModel):
    """Payload to approve an update proposal and create a maintenance module."""

    project_id: str
    update_proposal_id: str


class ApplyAllProposalsRequest(FrozenModel):
    """Payload to apply all pending update proposals with auto-verification and rollback."""

    project_id: str | None = None
    max_fix_attempts: int = Field(default=2, ge=1, le=3)


class AppliedPackageOutcome(FrozenModel):
    """Result record for a single package processed by apply-all."""

    proposal_id: str
    component_id: str
    from_version: str | None = None
    to_version: str
    status: Literal["applied", "skipped_vulnerable", "rolled_back"]
    reason: str | None = None


class ApplyAllProposalsResponse(FrozenModel):
    """Structured outcome of Radar's one-click Update All (Auto-Verify)."""

    status: Literal[
        "up_to_date",
        "verified_zero_token",
        "verified_self_healed",
        "rolled_back",
        "no_eligible_updates",
    ]
    applied: list[AppliedPackageOutcome] = Field(default_factory=list)
    skipped: list[AppliedPackageOutcome] = Field(default_factory=list)
    rolled_back: list[AppliedPackageOutcome] = Field(default_factory=list)
    gates: list[GateCheckSummary] = Field(default_factory=list)
    llm_tokens_used: int = 0
    files_changed: list[str] = Field(default_factory=list)
    summary: str = ""


def _bump_version_in_pyproject(content: str, package_name: str, new_version: str) -> tuple[str, bool]:
    """Update a version specifier for `package_name` inside pyproject.toml."""
    escaped = re.escape(package_name)
    pattern = re.compile(
        rf'(["\']{escaped}(?:\[[^\]]+\])?\s*(?:==|>=|~=|\^)\s*)([0-9][0-9A-Za-z._-]*)',
        re.IGNORECASE,
    )
    updated, count = pattern.subn(rf"\g<1>{new_version}", content)
    return updated, count > 0


def _bump_version_in_package_json(content: str, package_name: str, new_version: str) -> tuple[str, bool]:
    """Update a dependency version for `package_name` inside package.json."""
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return content, False
    if not isinstance(parsed, dict):
        return content, False
    changed = False
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        deps = parsed.get(section)
        if isinstance(deps, dict) and package_name in deps and isinstance(deps[package_name], str):
            existing = deps[package_name].strip()
            prefix = "^" if existing.startswith("^") else ("~" if existing.startswith("~") else "")
            target = f"{prefix}{new_version}"
            if existing != target:
                deps[package_name] = target
                changed = True
    if not changed:
        return content, False
    return json.dumps(parsed, indent=2, ensure_ascii=False) + "\n", True


def _bump_version_in_tech_lock(
    lock_path: Path,
    bumps: Mapping[str, str],
) -> bool:
    """Update pinned versions for matching component IDs in tech-lock.json."""
    if not lock_path.is_file() or not bumps:
        return False
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(raw, dict):
        return False
    components = raw.get("components")
    if not isinstance(components, list):
        return False
    changed = False
    for comp in components:
        if not isinstance(comp, dict):
            continue
        cid = comp.get("id")
        if isinstance(cid, str) and cid in bumps:
            new_ver = bumps[cid]
            if comp.get("pinned") != new_ver:
                comp["pinned"] = new_ver
                comp["latest_stable"] = new_ver
                comp["status"] = "CURRENT"
                changed = True
    if changed:
        lock_path.write_text(
            json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    return changed


def _restore_file_snapshots(snapshots: Mapping[Path, str | None]) -> None:
    """Restore every snapshotted file to its exact pre-update contents."""
    for path, original in snapshots.items():
        try:
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(original, encoding="utf-8", newline="\n")
        except OSError as exc:
            logger.warning("Failed restoring snapshot for %s: %s", path, exc)


def _ecosystem_for_component(lock_path: Path, component_id: str) -> Literal["PyPI", "npm"]:
    """Resolve OSV ecosystem name ('PyPI' or 'npm') for a tech-lock component."""
    if lock_path.is_file():
        try:
            lock = load_lock(lock_path)
            for comp in lock.components:
                if comp.id == component_id:
                    return "npm" if comp.kind == "npm-package" else "PyPI"
        except Exception:
            logger.debug("Fallback ecosystem detection for %s", component_id)
    return "PyPI"


def _validate_optional_project_id(project_id: str | None) -> str | None:
    """Validate 32-hex project id when provided, permitting None."""
    if project_id is None:
        return None
    return validate_project_id(project_id)


def build_techintel_router(
    *,
    token_auth: TokenAuth,
    radar: TechRadar,
    flow: DependencyFlow,
    lock_path_for: Callable[[str | None], Path],
    session_factory: sessionmaker[Session],
    task_loop: AutonomousTaskLoop | None = None,
    repo_for: Callable[[str | None], Path] | None = None,
) -> APIRouter:
    """Build and configure the FastAPI router for technology intelligence endpoints."""
    router = APIRouter(
        prefix="/api/techintel",
        tags=["techintel"],
        dependencies=[Depends(make_auth_dependency(token_auth))],
    )

    @router.get("/lock")
    async def get_lock(project_id: str | None = Query(default=None)) -> dict[str, Any]:
        """Retrieve tech-lock document as JSON for a project or the core framework."""
        valid_id = _validate_optional_project_id(project_id)
        path = lock_path_for(valid_id)
        lock = load_lock(path)
        return lock.model_dump(by_alias=True, mode="json")

    @router.get("/components")
    async def get_components(
        project_id: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List tracked tech components from the database."""
        valid_id = _validate_optional_project_id(project_id)
        with session_factory() as session:
            stmt = select(TechComponent)
            if valid_id is not None:
                stmt = stmt.where(TechComponent.project_id == valid_id)
            else:
                stmt = stmt.where(TechComponent.project_id.is_(None))
            stmt = stmt.order_by(TechComponent.component_id.asc())
            rows = session.scalars(stmt).all()
            return [
                {
                    "id": c.id,
                    "project_id": c.project_id,
                    "component_id": c.component_id,
                    "kind": c.kind,
                    "pinned": c.pinned,
                    "latest_stable": c.latest_stable,
                    "status": c.status,
                    "license": c.license,
                    "data_json": c.data_json,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                    "updated_at": c.updated_at.isoformat() if c.updated_at else None,
                }
                for c in rows
            ]

    @router.get("/updates")
    async def get_updates(
        project_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List version update proposals, newest first, for maintenance decision workflows."""
        valid_id = _validate_optional_project_id(project_id)
        with session_factory() as session:
            stmt = select(UpdateProposal)
            if valid_id is not None:
                stmt = stmt.where(UpdateProposal.project_id == valid_id)
            else:
                stmt = stmt.where(UpdateProposal.project_id.is_(None))

            if status is not None:
                status_upper = status.upper()
                if status_upper not in ProposalStatus.__members__:
                    raise ValidationFailure(f"invalid status: {status}")
                stmt = stmt.where(UpdateProposal.status == ProposalStatus(status_upper))

            stmt = stmt.order_by(UpdateProposal.created_at.desc())
            rows = session.scalars(stmt).all()
            return [
                {
                    "id": u.id,
                    "project_id": u.project_id,
                    "component_id": u.component_id,
                    "current_version": u.current_version,
                    "proposed_version": u.proposed_version,
                    "severity": u.severity,
                    "status": u.status.value if hasattr(u.status, "value") else str(u.status),
                    "evidence_json": u.evidence_json,
                    "created_at": u.created_at.isoformat() if u.created_at else None,
                    "updated_at": u.updated_at.isoformat() if u.updated_at else None,
                }
                for u in rows
            ]

    @router.post("/refresh")
    async def refresh_radar(body: RefreshRequestBody) -> dict[str, Any]:
        """Trigger a tech radar scan and return the resulting RadarReport."""
        valid_id = _validate_optional_project_id(body.project_id)
        report = await asyncio.to_thread(radar.refresh, valid_id, force=body.force)
        return asdict(report)

    @router.get("/profiles")
    async def get_profiles(
        project_id: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """List stored reputation and security dependency profiles, newest first."""
        valid_id = _validate_optional_project_id(project_id)
        with session_factory() as session:
            stmt = select(DependencyProfile)
            if valid_id is not None:
                stmt = stmt.where(DependencyProfile.project_id == valid_id)
            else:
                stmt = stmt.where(DependencyProfile.project_id.is_(None))
            stmt = stmt.order_by(DependencyProfile.created_at.desc())
            rows = session.scalars(stmt).all()
            return [
                {
                    "id": p.id,
                    "project_id": p.project_id,
                    "name": p.name,
                    "ecosystem": p.ecosystem,
                    "version": p.version,
                    "verdict": p.verdict.value if hasattr(p.verdict, "value") else str(p.verdict),
                    "profile_json": p.profile_json,
                    "evidence_json": p.evidence_json,
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "updated_at": p.updated_at.isoformat() if p.updated_at else None,
                }
                for p in rows
            ]

    @router.post("/propose")
    async def propose_dependency(body: ProposeRequestBody) -> dict[str, Any]:
        """Evaluate a candidate dependency proposal and return the decision."""
        valid_id = _validate_optional_project_id(body.project_id)
        decision = await asyncio.to_thread(
            flow.propose,
            valid_id,
            name=body.name,
            ecosystem=body.ecosystem,
            purpose=body.purpose,
        )
        d = asdict(decision)
        d["verdict"] = decision.verdict.value if hasattr(decision.verdict, "value") else str(decision.verdict)
        return d

    @router.post("/maint")
    async def create_maint_module_endpoint(body: MaintRequestBody) -> dict[str, Any]:
        """Approve an update proposal and create a corresponding maintenance module."""
        valid_id = validate_project_id(body.project_id)
        actor = UserActor(name="local-user", channel="api")
        mod_id = await asyncio.to_thread(
            radar.create_maint_module,
            valid_id,
            body.update_proposal_id,
            actor=actor,
        )
        return {"module_id": mod_id}

    @router.post("/proposals/apply-all", response_model=ApplyAllProposalsResponse)
    async def apply_all_proposals(
        body: ApplyAllProposalsRequest,
    ) -> ApplyAllProposalsResponse:
        """Apply all safe pending updates, verify with 0 LLM tokens first, self-heal or roll back."""
        valid_id = _validate_optional_project_id(body.project_id)
        lock_path = lock_path_for(valid_id)
        repo_root = (
            repo_for(valid_id)
            if repo_for is not None
            else lock_path.parent
        )

        with session_factory() as session:
            stmt = select(UpdateProposal).where(
                UpdateProposal.status == ProposalStatus.PENDING
            )
            if valid_id is not None:
                stmt = stmt.where(UpdateProposal.project_id == valid_id)
            else:
                stmt = stmt.where(UpdateProposal.project_id.is_(None))
            pending = list(session.scalars(stmt.order_by(UpdateProposal.created_at.asc())).all())
            pending_items = [
                (p.id, p.component_id, p.current_version, p.proposed_version)
                for p in pending
            ]

        if not pending_items:
            return ApplyAllProposalsResponse(
                status="up_to_date",
                summary="No pending update proposals to apply.",
            )

        eligible: list[tuple[str, str, str | None, str]] = []
        skipped: list[AppliedPackageOutcome] = []

        # Pre-check vulnerabilities for each proposed version
        for prop_id, comp_id, cur_ver, prop_ver in pending_items:
            ecosystem = _ecosystem_for_component(lock_path, comp_id)
            blocking_vulns: list[str] = []
            try:
                vulns = await asyncio.to_thread(radar.metadata.osv, ecosystem, comp_id, prop_ver)
                for v in vulns:
                    sev = str(getattr(v, "severity", "")).upper()
                    if sev in _HIGH_VULN_SEVERITIES:
                        blocking_vulns.append(f"{getattr(v, 'id', 'VULN')}({sev})")
            except Exception as exc:
                logger.debug("OSV pre-check skipped for %s@%s: %s", comp_id, prop_ver, exc)

            if blocking_vulns:
                skipped.append(
                    AppliedPackageOutcome(
                        proposal_id=prop_id,
                        component_id=comp_id,
                        from_version=cur_ver,
                        to_version=prop_ver,
                        status="skipped_vulnerable",
                        reason=f"Target version has known vulnerabilities: {', '.join(blocking_vulns)}",
                    )
                )
            else:
                eligible.append((prop_id, comp_id, cur_ver, prop_ver))

        if not eligible:
            return ApplyAllProposalsResponse(
                status="no_eligible_updates",
                skipped=skipped,
                summary=f"Skipped {len(skipped)} vulnerable update proposal(s); no safe updates applied.",
            )

        # Snapshot tech-lock.json and project manifests for clean rollback
        snapshots: dict[Path, str | None] = {}
        candidate_files: list[Path] = [lock_path]
        for rel in _MANIFEST_REL_PATHS:
            cand = repo_root / rel
            if cand.is_file():
                candidate_files.append(cand)
        for path in candidate_files:
            snapshots[path] = path.read_text(encoding="utf-8") if path.is_file() else None

        bumps = {comp_id: prop_ver for _, comp_id, _, prop_ver in eligible}
        changed_rel_files: list[str] = []

        if _bump_version_in_tech_lock(lock_path, bumps):
            try:
                changed_rel_files.append(lock_path.relative_to(repo_root).as_posix())
            except ValueError:
                changed_rel_files.append(lock_path.name)

        for rel in _MANIFEST_REL_PATHS:
            manifest = repo_root / rel
            if not manifest.is_file():
                continue
            orig_text = manifest.read_text(encoding="utf-8")
            next_text = orig_text
            file_changed = False
            for comp_id, prop_ver in bumps.items():
                if manifest.name == "package.json":
                    next_text, did = _bump_version_in_package_json(next_text, comp_id, prop_ver)
                else:
                    next_text, did = _bump_version_in_pyproject(next_text, comp_id, prop_ver)
                file_changed = file_changed or did
            if file_changed and next_text != orig_text:
                manifest.write_text(next_text, encoding="utf-8", newline="\n")
                changed_rel_files.append(rel)

        # Zero-token independent verification gates first
        suites = await asyncio.to_thread(discover_project_suites, repo_root)
        ok, gate_results, fail_gate, fail_slice, _raw_t, _sliced_t, _anti = (
            await verify_workspace_changes(
                repo_root=repo_root,
                changed_files=changed_rel_files,
                unified_diff="",
                suites=suites,
            )
        )

        llm_tokens_used = 0
        final_status: Literal["verified_zero_token", "verified_self_healed", "rolled_back"] = (
            "verified_zero_token"
        )

        if not ok:
            healed = False
            if task_loop is not None and valid_id is not None:
                pkg_list = ", ".join(f"{c} -> {v}" for _, c, _, v in eligible)
                fix_prompt = (
                    f"Dependency update compatibility fix for: {pkg_list}.\n"
                    f"Failed gate: `{fail_gate}`.\n"
                    f"Sliced verification error:\n```\n{fail_slice[:2_000]}\n```\n"
                    "Update only the affected callers/code for compatibility with the bumped "
                    "package versions without reverting the version bumps."
                )
                try:
                    loop_res = await task_loop.execute(
                        project_id=valid_id,
                        repo_root=repo_root,
                        user_prompt=fix_prompt,
                        history=[],
                        compaction_state=None,
                        compaction_policy=BatchCompactionPolicy(),
                    )
                    llm_tokens_used = loop_res.total_tokens_in + loop_res.total_tokens_out
                    if loop_res.status == "verified_passed":
                        healed = True
                        gate_results = loop_res.gate_results
                        changed_rel_files = sorted(
                            set(changed_rel_files) | set(loop_res.files_changed)
                        )
                        final_status = "verified_self_healed"
                except Exception as exc:
                    logger.warning("Self-healing dependency update failed: %s", exc)

            if not healed:
                _restore_file_snapshots(snapshots)
                rolled_back = [
                    AppliedPackageOutcome(
                        proposal_id=prop_id,
                        component_id=comp_id,
                        from_version=cur_ver,
                        to_version=prop_ver,
                        status="rolled_back",
                        reason=f"Verification failed at {fail_gate}: {fail_slice[:220]}",
                    )
                    for prop_id, comp_id, cur_ver, prop_ver in eligible
                ]
                return ApplyAllProposalsResponse(
                    status="rolled_back",
                    skipped=skipped,
                    rolled_back=rolled_back,
                    gates=gate_results,
                    llm_tokens_used=llm_tokens_used,
                    files_changed=[],
                    summary=(
                        f"Verification failed at {fail_gate}; cleanly rolled back "
                        f"{len(rolled_back)} package update(s)."
                    ),
                )

        # Mark applied proposals APPROVED in DB
        applied_ids = {prop_id for prop_id, _, _, _ in eligible}
        with session_factory() as session:
            rows = session.scalars(
                select(UpdateProposal).where(UpdateProposal.id.in_(applied_ids))
            ).all()
            for row in rows:
                row.status = ProposalStatus.APPROVED
            session.commit()

        applied = [
            AppliedPackageOutcome(
                proposal_id=prop_id,
                component_id=comp_id,
                from_version=cur_ver,
                to_version=prop_ver,
                status="applied",
            )
            for prop_id, comp_id, cur_ver, prop_ver in eligible
        ]
        summary = (
            f"Applied and verified {len(applied)} update(s) with 0 LLM tokens."
            if final_status == "verified_zero_token"
            else f"Applied and self-healed {len(applied)} update(s) ({llm_tokens_used} LLM tokens)."
        )
        return ApplyAllProposalsResponse(
            status=final_status,
            applied=applied,
            skipped=skipped,
            gates=gate_results,
            llm_tokens_used=llm_tokens_used,
            files_changed=changed_rel_files,
            summary=summary,
        )

    return router
