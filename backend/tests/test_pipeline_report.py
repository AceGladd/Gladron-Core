"""Unit tests for verification pipeline gate outcomes, failure fingerprints, and report markdown."""

from __future__ import annotations

import json

from app.core.enums import GateId, GateStatus, Severity
from app.core.redactor import Redactor
from app.core.types import Finding, make_fingerprint
from app.pipeline.report import (
    GateOutcome,
    VerificationOutcome,
    blocking,
    compare_attempts,
    failure_fingerprint,
    merge_outcomes,
    render_findings_markdown,
    to_gate_result_row,
)


def _make_finding(
    gate: GateId,
    rule_id: str,
    *,
    severity: Severity = Severity.HIGH,
    file: str | None = None,
    line: int | None = None,
    message: str = "Test finding message",
    evidence: str = "",
    fingerprint: str | None = None,
) -> Finding:
    fp = fingerprint if fingerprint is not None else make_fingerprint(gate, rule_id, file, message)
    return Finding(
        gate=gate,
        severity=severity,
        rule_id=rule_id,
        file=file,
        line=line,
        message=message,
        evidence=evidence,
        fingerprint=fp,
    )


def test_gate_outcome_from_findings_status_logic() -> None:
    """GateOutcome.from_findings marks outcome PASSED when non-blocking and FAILED when blocking."""
    # Only MEDIUM findings -> PASSED
    med_finding = _make_finding(GateId.G1, "rule_med", severity=Severity.MEDIUM)
    outcome_pass = GateOutcome.from_findings(GateId.G1, [med_finding], duration_ms=120)
    assert outcome_pass.gate == GateId.G1
    assert outcome_pass.status == GateStatus.PASSED
    assert len(outcome_pass.findings) == 1
    assert outcome_pass.duration_ms == 120
    assert outcome_pass.degraded_reason is None

    # High finding -> FAILED
    high_finding = _make_finding(GateId.G1, "rule_high", severity=Severity.HIGH)
    outcome_fail = GateOutcome.from_findings(
        GateId.G1, [med_finding, high_finding], duration_ms=250, output_excerpt="error details"
    )
    assert outcome_fail.status == GateStatus.FAILED
    assert outcome_fail.output_excerpt == "error details"
    assert len(outcome_fail.findings) == 2

    # Critical finding -> FAILED
    crit_finding = _make_finding(GateId.G4, "rule_crit", severity=Severity.CRITICAL)
    outcome_crit = GateOutcome.from_findings(GateId.G4, [crit_finding], duration_ms=45)
    assert outcome_crit.status == GateStatus.FAILED

    # Custom blocking severities
    outcome_custom = GateOutcome.from_findings(
        GateId.G1,
        [med_finding],
        duration_ms=10,
        blocking_severities=(Severity.CRITICAL,),
    )
    assert outcome_custom.status == GateStatus.PASSED


def test_gate_outcome_skipped_factory() -> None:
    """GateOutcome.skipped returns a SKIPPED_DEGRADED outcome with empty findings and given reason."""
    skipped = GateOutcome.skipped(GateId.G7, "Playwright binary not installed on host")
    assert skipped.gate == GateId.G7
    assert skipped.status == GateStatus.SKIPPED_DEGRADED
    assert skipped.findings == ()
    assert skipped.duration_ms == 0
    assert skipped.output_excerpt == ""
    assert skipped.degraded_reason == "Playwright binary not installed on host"
    assert dict(skipped.data) == {}


def test_failure_fingerprint_stability_order_and_empty() -> None:
    """failure_fingerprint is order-independent, stable for volatile numbers, and empty without blockers."""
    # Empty findings -> empty fingerprint
    assert failure_fingerprint([]) == ""

    # Non-blocking findings only (INFO, LOW, MEDIUM) -> empty fingerprint
    low_finding = _make_finding(GateId.G1, "r1", severity=Severity.LOW)
    med_finding = _make_finding(GateId.G2, "r2", severity=Severity.MEDIUM)
    assert failure_fingerprint([low_finding, med_finding]) == ""

    # Stability across volatile numbers in message (via make_fingerprint)
    f_num1 = _make_finding(
        GateId.G2, "r_test", severity=Severity.HIGH, file="tests/test_a.py", message="Failed 15 of 100 tests"
    )
    f_num2 = _make_finding(
        GateId.G2, "r_test", severity=Severity.HIGH, file="tests/test_a.py", message="Failed 42 of 999 tests"
    )
    assert f_num1.fingerprint == f_num2.fingerprint
    fp1 = failure_fingerprint([f_num1])
    fp2 = failure_fingerprint([f_num2])
    assert fp1 != ""
    assert fp1 == fp2

    # Order independence with multiple findings
    f_extra = _make_finding(
        GateId.G3, "r_sec", severity=Severity.CRITICAL, file="app/auth.py", message="SQL syntax"
    )
    fp_ordered_a = failure_fingerprint([f_num1, f_extra])
    fp_ordered_b = failure_fingerprint([f_extra, f_num1])
    assert fp_ordered_a == fp_ordered_b
    assert len(fp_ordered_a) == 16


def test_blocking_filter() -> None:
    """blocking() filters correctly to only HIGH and CRITICAL severities."""
    f_info = _make_finding(GateId.G1, "f_info", severity=Severity.INFO)
    f_low = _make_finding(GateId.G1, "f_low", severity=Severity.LOW)
    f_med = _make_finding(GateId.G1, "f_med", severity=Severity.MEDIUM)
    f_high = _make_finding(GateId.G1, "f_high", severity=Severity.HIGH)
    f_crit = _make_finding(GateId.G1, "f_crit", severity=Severity.CRITICAL)

    result = blocking([f_info, f_low, f_med, f_high, f_crit])
    assert result == [f_high, f_crit]


def test_compare_attempts_matrix() -> None:
    """compare_attempts covers identical sets, strict subsets, disjoint sets, and empty states."""
    f1 = _make_finding(GateId.G1, "r1", severity=Severity.HIGH, fingerprint="fp_alpha_01")
    f2 = _make_finding(GateId.G2, "r2", severity=Severity.HIGH, fingerprint="fp_beta_02")
    f3 = _make_finding(GateId.G3, "r3", severity=Severity.HIGH, fingerprint="fp_gamma_03")

    # 1. Identical non-empty set -> repeated failure, no progress
    p_same = compare_attempts(["fp_alpha_01", "fp_beta_02"], [f1, f2])
    assert p_same.repeated_failure is True
    assert p_same.progress_made is False
    assert p_same.previous_count == 2
    assert p_same.current_count == 2

    # 2. Strict subset -> not repeated, progress made
    p_sub = compare_attempts(["fp_alpha_01", "fp_beta_02"], [f1])
    assert p_sub.repeated_failure is False
    assert p_sub.progress_made is True
    assert p_sub.previous_count == 2
    assert p_sub.current_count == 1

    # 3. Disjoint equal size -> not repeated, no progress
    f_delta = _make_finding(GateId.G4, "r4", fingerprint="fp_delta_04")
    p_disjoint_equal = compare_attempts(["fp_alpha_01", "fp_beta_02"], [f3, f_delta])
    assert p_disjoint_equal.repeated_failure is False
    assert p_disjoint_equal.progress_made is False
    assert p_disjoint_equal.previous_count == 2
    assert p_disjoint_equal.current_count == 2

    # 4. Disjoint smaller size -> progress made (smaller in size)
    p_disjoint_smaller = compare_attempts(["fp_alpha_01", "fp_beta_02"], [f3])
    assert p_disjoint_smaller.repeated_failure is False
    assert p_disjoint_smaller.progress_made is True
    assert p_disjoint_smaller.previous_count == 2
    assert p_disjoint_smaller.current_count == 1

    # 5. Empty initial and empty current -> not repeated, no progress
    p_empty = compare_attempts([], [])
    assert p_empty.repeated_failure is False
    assert p_empty.progress_made is False
    assert p_empty.previous_count == 0
    assert p_empty.current_count == 0

    # 6. Previous had failures, current is clean -> progress made
    p_cleared = compare_attempts(["fp_alpha_01"], [])
    assert p_cleared.repeated_failure is False
    assert p_cleared.progress_made is True
    assert p_cleared.previous_count == 1
    assert p_cleared.current_count == 0


def test_render_findings_markdown_ordering_grouping_and_formatting() -> None:
    """Markdown rendering orders by severity, groups by file, formats loc and evidence cleanly."""
    f_info = _make_finding(
        GateId.G1,
        "style_info",
        severity=Severity.INFO,
        file="app/util.py",
        line=10,
        message="Minor docstring indentation",
    )
    f_high = _make_finding(
        GateId.G2,
        "test_fail",
        severity=Severity.HIGH,
        file="app/util.py",
        line=45,
        message="Assertion failed in division",
        evidence="1 / 0 != 1",
    )
    f_crit = _make_finding(
        GateId.G4,
        "hardcoded_secret",
        severity=Severity.CRITICAL,
        file="backend/config.py",
        line=8,
        message="Found leaked credential",
    )
    f_nofile = _make_finding(
        GateId.G0,
        "disallowed_pkg",
        severity=Severity.HIGH,
        file=None,
        line=None,
        message="Disallowed package in manifest",
    )

    md = render_findings_markdown([f_info, f_high, f_crit, f_nofile])

    # Check headings
    assert "### backend/config.py" in md
    assert "### app/util.py" in md
    assert "### (no file)" in md

    # Check critical finding section appears before non-critical section
    pos_crit = md.index("### backend/config.py")
    pos_nofile = md.index("### (no file)")
    assert pos_crit < pos_nofile

    # Check finding lines format
    assert "- [G4 CRITICAL] hardcoded_secret at backend/config.py:8 \u2014 Found leaked credential" in md
    assert "- [G2 HIGH] test_fail at app/util.py:45 \u2014 Assertion failed in division" in md
    assert "  evidence: 1 / 0 != 1" in md
    assert "- [G0 HIGH] disallowed_pkg at (no file) \u2014 Disallowed package in manifest" in md
    assert "- [G1 INFO] style_info at app/util.py:10 \u2014 Minor docstring indentation" in md


def test_render_findings_markdown_truncation_and_redaction() -> None:
    """Markdown rendering redacts secrets, handles top_n remainder line, and cuts at max_chars."""
    redactor = Redactor()
    secret = "top_secret_token_12345"
    redactor.register(secret)

    f1 = _make_finding(
        GateId.G1,
        "rule_1",
        severity=Severity.HIGH,
        file="app/auth.py",
        line=12,
        message=f"Leaked key: {secret} and AKIA1234567890ABCDEF in source",
        evidence=f"eval({secret})",
    )
    f2 = _make_finding(
        GateId.G1,
        "rule_2",
        severity=Severity.HIGH,
        file="app/auth.py",
        line=15,
        message="Secondary warning",
    )
    f3 = _make_finding(
        GateId.G1,
        "rule_3",
        severity=Severity.HIGH,
        file="app/auth.py",
        line=20,
        message="Third warning",
    )

    # 1. Redaction of planted secret and pattern-based key
    md_redacted = render_findings_markdown([f1], redactor=redactor)
    assert secret not in md_redacted
    assert "AKIA1234567890ABCDEF" not in md_redacted
    assert "[REDACTED]" in md_redacted

    # 2. top_n remainder line
    md_top = render_findings_markdown([f1, f2, f3], top_n=2, redactor=redactor)
    assert "rule_1" in md_top
    assert "rule_2" in md_top
    assert "rule_3" not in md_top
    assert "\u2026and 1 more findings (same pattern?)" in md_top

    # 3. max_chars truncation
    md_capped = render_findings_markdown([f1, f2, f3], max_chars=120, redactor=redactor)
    assert len(md_capped) <= 120
    assert md_capped.endswith("[...truncated...]")

    # 4. Deterministic bytes
    out_a = render_findings_markdown([f1, f2, f3], redactor=redactor)
    out_b = render_findings_markdown([f1, f2, f3], redactor=redactor)
    assert out_a.encode("utf-8") == out_b.encode("utf-8")

    # 5. Empty input
    assert render_findings_markdown([]) == ""


def test_to_gate_result_row_validity_and_truncation() -> None:
    """to_gate_result_row produces valid JSON columns matching GateResult with redacted output."""
    redactor = Redactor()
    secret = "secret_db_password_abc123"
    redactor.register(secret)

    finding = _make_finding(GateId.G3, "sast_injection", severity=Severity.HIGH, file="db.py", line=25)
    outcome = GateOutcome.from_findings(
        GateId.G3,
        [finding],
        duration_ms=450,
        output_excerpt=f"Connection string with {secret} " + ("x" * 10000),
    )

    row = to_gate_result_row(outcome, "att_test_123", redactor=redactor)

    assert row["attempt_id"] == "att_test_123"
    assert row["gate"] == "G3"
    assert row["status"] == "FAILED"
    assert row["duration_ms"] == 450

    # Output excerpt truncation and redaction
    excerpt = str(row["output_excerpt"])
    assert len(excerpt) <= 8000
    assert secret not in excerpt
    assert "[REDACTED]" in excerpt

    # findings_json serialization
    findings_json = row["findings_json"]
    assert isinstance(findings_json, list)
    assert len(findings_json) == 1
    assert findings_json[0]["rule_id"] == "sast_injection"
    assert findings_json[0]["gate"] == "G3"

    # Entire row is JSON serializable
    dumped = json.dumps(row)
    assert isinstance(dumped, str)
    assert len(dumped) > 0


def test_merge_outcomes_aggregation() -> None:
    """merge_outcomes merges findings, passes iff no gate is FAILED, and collects degraded gates."""
    f_pass = _make_finding(GateId.G1, "r1", severity=Severity.MEDIUM)
    f_fail = _make_finding(GateId.G2, "r2", severity=Severity.HIGH)

    o_pass = GateOutcome.from_findings(GateId.G1, [f_pass], duration_ms=50)
    o_fail = GateOutcome.from_findings(GateId.G2, [f_fail], duration_ms=100)
    o_degraded = GateOutcome.skipped(GateId.G7, "UI environment unavailable")

    # 1. Mix with failure -> passed is False
    res_failed = merge_outcomes(
        [o_pass, o_fail, o_degraded],
        duration_ms=250,
        flaky_tests=["test_net_timeout"],
        impacted_modules=["mod_core"],
    )
    assert isinstance(res_failed, VerificationOutcome)
    assert res_failed.passed is False
    assert res_failed.duration_ms == 250
    assert len(res_failed.gate_results) == 3
    assert len(res_failed.findings) == 2
    assert res_failed.degraded_gates == (GateId.G7,)
    assert res_failed.flaky_tests == ("test_net_timeout",)
    assert res_failed.impacted_modules == ("mod_core",)
    assert res_failed.fingerprint == failure_fingerprint([f_pass, f_fail])

    # 2. Mix without failure -> passed is True even with degraded gate
    res_passed = merge_outcomes([o_pass, o_degraded], duration_ms=80)
    assert res_passed.passed is True
    assert res_passed.degraded_gates == (GateId.G7,)
    assert res_passed.fingerprint == ""
