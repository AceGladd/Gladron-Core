"""Phase B strictly read-only audit findings and approval-gated patch application."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from app.audit.diff_applier import assess_diff_risk
from app.audit.phase_a import PhaseAReport
from app.core.edit_engine import apply_edit
from app.core.ids import to_iso_z
from app.core.types import FrozenModel

FindingCategory = Literal["architecture", "sql_rls", "ci_order", "security", "prompt", "ide_config"]


class AuditFinding(FrozenModel):
    """Structured read-only audit finding eligible for explicit user approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    severity: Literal["critical", "high", "medium", "low", "info"]
    category: FindingCategory
    file_path: str | None = None
    line_range: str | None = None
    title: str
    explanation: str
    proposed_patch_diff: str | None = None
    applied: bool = False


class PhaseBReport(FrozenModel):
    """Validated Phase B read-only audit report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo_root: str
    model_used: str = "deterministic-readonly"
    completed_at: str
    read_only_enforced: bool = True
    findings: list[AuditFinding] = Field(default_factory=list)


def _category_for_hazard(hazard_id: str) -> FindingCategory:
    if "ci_order" in hazard_id:
        return "ci_order"
    if "redact" in hazard_id or "symlink" in hazard_id or "missing_" in hazard_id:
        return "security"
    if "agents_override" in hazard_id or "cursor_claude" in hazard_id:
        return "ide_config"
    return "architecture"


def run_phase_b_audit(
    repo_root: Path,
    phase_a: PhaseAReport,
    *,
    model_used: str = "deterministic-readonly",
) -> PhaseBReport:
    """Produce strictly read-only structured audit findings without mutating repository files."""
    findings: list[AuditFinding] = []
    for idx, haz in enumerate(phase_a.hazards, start=1):
        findings.append(
            AuditFinding(
                id=f"F-{idx:03d}",
                severity=haz.severity,
                category=_category_for_hazard(haz.id),
                file_path=haz.file_path,
                title=haz.title,
                explanation=f"{haz.detail} Suggested fix: {haz.fix_hint}".strip(),
            )
        )

    return PhaseBReport(
        repo_root=repo_root.resolve().as_posix(),
        model_used=model_used,
        completed_at=to_iso_z(datetime.now(UTC)),
        read_only_enforced=True,
        findings=findings,
    )


def apply_finding_patch(
    repo_root: Path,
    finding: AuditFinding,
    *,
    replacement_content: str | None = None,
) -> tuple[bool, str]:
    """Apply an explicitly approved finding fix within `repo_root` after risk assessment."""
    if not finding.file_path:
        return False, "Finding has no target file_path."
    if replacement_content is None:
        return False, "Explicit replacement content is required to apply a patch."

    risk = assess_diff_risk(finding.proposed_patch_diff or replacement_content)
    res = apply_edit(
        repo_root.resolve(),
        finding.file_path,
        "whole_file",
        {"content": replacement_content},
    )
    if not res.ok:
        return False, res.error or "Edit rejected."
    return True, f"Applied fix for {finding.id} (risk={risk.risk_level})."
