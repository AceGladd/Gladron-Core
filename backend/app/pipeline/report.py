"""Verification pipeline gate outcomes, failure fingerprints, and report markdown."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from app.core.enums import GateId, GateStatus, Severity
from app.core.redactor import Redactor, get_redactor
from app.core.types import Finding

BLOCKING_SEVERITIES: Final[tuple[Severity, ...]] = (Severity.HIGH, Severity.CRITICAL)

SEVERITY_RANK: Final[dict[Severity, int]] = {
    Severity.CRITICAL: 0,
    Severity.HIGH: 1,
    Severity.MEDIUM: 2,
    Severity.LOW: 3,
    Severity.INFO: 4,
}

GATE_ORDER: Final[dict[GateId, int]] = {gate: i for i, gate in enumerate(GateId)}

TRUNCATION_MARKER: Final[str] = "\n[...truncated...]"


@dataclass(frozen=True, slots=True)
class GateOutcome:
    """Outcome of a single verification gate run."""

    gate: GateId
    status: GateStatus
    findings: tuple[Finding, ...]
    duration_ms: int
    output_excerpt: str
    degraded_reason: str | None
    data: Mapping[str, object]

    @classmethod
    def skipped(cls, gate: GateId, reason: str) -> GateOutcome:
        """Create a degraded skipped gate outcome."""
        return cls(
            gate=gate,
            status=GateStatus.SKIPPED_DEGRADED,
            findings=(),
            duration_ms=0,
            output_excerpt="",
            degraded_reason=reason,
            data=MappingProxyType({}),
        )

    @classmethod
    def from_findings(
        cls,
        gate: GateId,
        findings: Sequence[Finding],
        *,
        duration_ms: int,
        output_excerpt: str = "",
        blocking_severities: Sequence[Severity] | tuple[Severity, ...] = BLOCKING_SEVERITIES,
        data: Mapping[str, object] | None = None,
    ) -> GateOutcome:
        """Create a gate outcome derived from findings, failing on any blocking severity."""
        blocking_set = set(blocking_severities)
        has_blocking = any(f.severity in blocking_set for f in findings)
        status = GateStatus.FAILED if has_blocking else GateStatus.PASSED
        data_map = MappingProxyType(dict(data)) if data is not None else MappingProxyType({})
        return cls(
            gate=gate,
            status=status,
            findings=tuple(findings),
            duration_ms=duration_ms,
            output_excerpt=output_excerpt,
            degraded_reason=None,
            data=data_map,
        )


@dataclass(frozen=True, slots=True)
class VerificationOutcome:
    """Aggregated outcome of all verification pipeline gates evaluated for an attempt."""

    passed: bool
    gate_results: tuple[GateOutcome, ...]
    findings: tuple[Finding, ...]
    fingerprint: str
    duration_ms: int
    degraded_gates: tuple[GateId, ...]
    flaky_tests: tuple[str, ...]
    impacted_modules: tuple[str, ...]


def blocking(findings: Iterable[Finding]) -> list[Finding]:
    """Filter findings to only those with blocking severity (HIGH or CRITICAL)."""
    return [f for f in findings if f.severity in (Severity.HIGH, Severity.CRITICAL)]


def failure_fingerprint(findings: Sequence[Finding]) -> str:
    """Compute stable SHA-256 (first 16 hex chars) of sorted unique blocking fingerprints."""
    blocking_fps = sorted(
        {f.fingerprint for f in findings if f.severity in (Severity.HIGH, Severity.CRITICAL)}
    )
    if not blocking_fps:
        return ""
    return hashlib.sha256("\n".join(blocking_fps).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class ProgressInfo:
    """Comparison metrics between previous and current verification attempt failures."""

    repeated_failure: bool
    progress_made: bool
    previous_count: int
    current_count: int


def compare_attempts(previous: Sequence[str], current: Sequence[Finding]) -> ProgressInfo:
    """Compare previous blocking fingerprints with current findings."""
    prev_set = set(previous)
    curr_set = {f.fingerprint for f in blocking(current)}
    previous_count = len(prev_set)
    current_count = len(curr_set)

    repeated_failure = bool(curr_set and curr_set == prev_set)
    progress_made = bool((curr_set < prev_set) or (previous_count > 0 and current_count < previous_count))

    return ProgressInfo(
        repeated_failure=repeated_failure,
        progress_made=progress_made,
        previous_count=previous_count,
        current_count=current_count,
    )


def render_findings_markdown(
    findings: Sequence[Finding],
    *,
    top_n: int = 15,
    max_chars: int = 12000,
    redactor: Redactor | None = None,
) -> str:
    """Render findings into a clean, deterministic, redacted markdown report."""
    if not findings:
        return ""

    active_redactor = redactor if redactor is not None else get_redactor()

    def _sort_key(f: Finding) -> tuple[int, int, int, str, int, str, str]:
        is_blocking = 0 if f.severity in (Severity.HIGH, Severity.CRITICAL) else 1
        sev_rank = SEVERITY_RANK.get(f.severity, 99)
        gate_rank = GATE_ORDER.get(f.gate, 99)
        file_name = f.file or ""
        line_num = f.line or 0
        return (is_blocking, sev_rank, gate_rank, file_name, line_num, f.rule_id, f.fingerprint)

    sorted_findings = sorted(findings, key=_sort_key)
    if len(sorted_findings) > top_n:
        displayed = sorted_findings[:top_n]
        remainder = len(sorted_findings) - top_n
    else:
        displayed = sorted_findings
        remainder = 0

    groups: dict[str | None, list[Finding]] = {}
    for f in displayed:
        norm_file = f.file if (f.file is not None and f.file != "") else None
        groups.setdefault(norm_file, []).append(f)

    group_blocks: list[str] = []
    for norm_file, group_findings in groups.items():
        heading = (
            f"### {active_redactor.redact(norm_file)}" if norm_file is not None else "### (no file)"
        )

        item_lines: list[str] = []
        for f in group_findings:
            clean_rule_id = active_redactor.redact(f.rule_id)
            clean_file = active_redactor.redact(f.file) if f.file else None

            if clean_file and f.line is not None:
                loc = f"{clean_file}:{f.line}"
            elif clean_file:
                loc = clean_file
            elif f.line is not None:
                loc = f"(no file):{f.line}"
            else:
                loc = "(no file)"

            clean_msg = active_redactor.redact(f.message.strip())[:300]
            line = f"- [{f.gate.value} {f.severity.value}] {clean_rule_id} at {loc} \u2014 {clean_msg}"

            if f.evidence and f.evidence.strip():
                clean_ev = active_redactor.redact(f.evidence.strip())[:200]
                line += f"\n  evidence: {clean_ev}"

            item_lines.append(line)

        group_blocks.append(f"{heading}\n" + "\n".join(item_lines))

    output = "\n\n".join(group_blocks)
    if remainder > 0:
        output += f"\n\n\u2026and {remainder} more findings (same pattern?)"

    if len(output) > max_chars:
        if max_chars >= len(TRUNCATION_MARKER):
            output = output[: max_chars - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
        else:
            output = output[:max_chars]

    return output


def to_gate_result_row(
    outcome: GateOutcome, attempt_id: str, *, redactor: Redactor | None = None
) -> dict[str, object]:
    """Map a GateOutcome to a GateResult database model column dictionary."""
    active_redactor = redactor if redactor is not None else get_redactor()
    clean_excerpt = active_redactor.redact(outcome.output_excerpt)
    if len(clean_excerpt) > 8000:
        clean_excerpt = clean_excerpt[:8000]

    return {
        "attempt_id": attempt_id,
        "gate": outcome.gate.value,
        "status": outcome.status.value,
        "findings_json": [f.model_dump(mode="json") for f in outcome.findings],
        "output_excerpt": clean_excerpt,
        "duration_ms": outcome.duration_ms,
    }


def merge_outcomes(
    outcomes: Sequence[GateOutcome],
    *,
    duration_ms: int,
    flaky_tests: Sequence[str] = (),
    impacted_modules: Sequence[str] = (),
) -> VerificationOutcome:
    """Merge individual gate outcomes into an overall VerificationOutcome."""
    all_findings: list[Finding] = []
    degraded_gates: list[GateId] = []
    passed = True

    for o in outcomes:
        all_findings.extend(o.findings)
        if o.status == GateStatus.FAILED:
            passed = False
        if o.status == GateStatus.SKIPPED_DEGRADED:
            degraded_gates.append(o.gate)

    return VerificationOutcome(
        passed=passed,
        gate_results=tuple(outcomes),
        findings=tuple(all_findings),
        fingerprint=failure_fingerprint(all_findings),
        duration_ms=duration_ms,
        degraded_gates=tuple(degraded_gates),
        flaky_tests=tuple(flaky_tests),
        impacted_modules=tuple(impacted_modules),
    )
