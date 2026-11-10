"""Unit tests for audit report builder and release gate checker (Milestone M13.7)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from audit_report import (
    AuditFinding,
    build_report,
    check_audit,
    load_findings,
)


def _make_fake_git(valid_commits: set[str]):
    def fake_git(cmd: list[str] | tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 4 and cmd[1] == "cat-file" and cmd[2] == "-t":
            commit_sha = cmd[3]
            if commit_sha in valid_commits:
                return subprocess.CompletedProcess(cmd, 0, stdout="commit\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal: Not a valid object name\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_git


def test_empty_findings_is_valid_and_reports_no_findings(tmp_path: Path) -> None:
    """An empty findings file is valid, passes check, and reports 'No findings recorded.' in markdown."""
    findings_file = tmp_path / "findings.toml"
    findings_file.write_text("# Empty findings file\n", encoding="utf-8")

    conformance_file = tmp_path / "conformance.toml"
    conformance_file.write_text("[[requirement]]\nid = 'S1'\ntitle = 'Test'\nstatus = 'OK'\n", encoding="utf-8")

    code, violations = check_audit(
        findings_path=findings_file,
        conformance_path=conformance_file,
        conformance_runner=lambda p: 0,
        git_runner=_make_fake_git(set()),
    )
    assert code == 0
    assert len(violations) == 0

    out_file = tmp_path / "AUDIT_REPORT.md"
    content = build_report(
        findings_path=findings_file,
        accepted_path=tmp_path / "accepted.toml",
        conformance_path=conformance_file,
        scans_path=None,
        chaos_path=tmp_path / "chaos.md",
        perf_path=tmp_path / "perf.json",
        unverified_path=tmp_path / "unverified.txt",
        output_path=out_file,
    )
    assert "No findings recorded." in content
    assert "## Summary" in content
    assert "## Findings by severity" in content
    assert "## Conformance" in content
    assert "## Scans" in content
    assert "## Chaos" in content
    assert "## Performance (measured)" in content
    assert "## What could not be verified" in content
    assert "## Residual risk" in content


def test_clean_fixture_passes_check_and_builds_all_sections(tmp_path: Path) -> None:
    """A clean findings fixture with verified commits and accepted exemptions passes all gates."""
    findings_file = tmp_path / "findings.toml"
    findings_file.write_text(
        """
[[finding]]
id = "FIND-001"
title = "Resolved memory leak in worker subprocess"
severity = "MEDIUM"
status = "FIXED"
evidence = "app/workers/process.py:42"
fix_commit = "1a2b3c4d5e"
residual_risk = "Low"

[[finding]]
id = "FIND-002"
title = "Temporary mock adapter exemption"
severity = "MEDIUM"
status = "ACCEPTED"
evidence = "app/pipeline/env.py:10"
justification = "This exemption is accepted because the mock adapter is strictly quarantined in test environments."
residual_risk = "None"
""",
        encoding="utf-8",
    )

    conformance_file = tmp_path / "conformance.toml"
    conformance_file.write_text(
        """
[[requirement]]
id = "S1"
title = "Spec 1"
status = "OK"

[[requirement]]
id = "S2"
title = "Spec 2"
status = "NA"
""",
        encoding="utf-8",
    )

    scans_file = tmp_path / "scans.json"
    scans_file.write_text(
        json.dumps(
            {
                "results": [
                    {
                        "name": "ruff",
                        "status": "PASSED",
                        "counts_by_severity": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0},
                    },
                    {
                        "name": "gitleaks",
                        "status": "SKIPPED_DEGRADED",
                        "counts_by_severity": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 1, "LOW": 0},
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    chaos_file = tmp_path / "CHAOS_REPORT.md"
    chaos_file.write_text(
        """
| **Worker Process Killed** | Subprocess terminated |
| **Disk Full on Atomic Write** | Space exhausted |
""",
        encoding="utf-8",
    )

    perf_file = tmp_path / "perf.json"
    perf_file.write_text(
        json.dumps(
            {
                "log_stream": {
                    "throughput_events_per_sec": 12500.0,
                    "total_events": 100000,
                    "peak_memory_mb": 3.5,
                    "health_max_latency_ms": 15.2,
                    "endpoint_clamped_limit": 500,
                },
                "verifier_cleanup": {
                    "runs": 20,
                    "leaked_worktrees": 0,
                    "leaked_quarantines": 0,
                    "leaked_children": 0,
                },
                "soak": {
                    "rss_growth_pct": 0.5,
                    "handles_delta": 0,
                    "tasks_delta": 0,
                    "db_bytes_per_attempt": 12.0,
                    "brain_bytes_per_attempt": 0.5,
                },
                "savings_and_gates": {
                    "raw_tokens": 500,
                    "skeleton_tokens": 300,
                    "tokens_saved": 200,
                    "g2m_wall_time_s": 0.08,
                    "g6r_wall_time_s": 0.01,
                },
            }
        ),
        encoding="utf-8",
    )

    unverified_file = tmp_path / "unverified.txt"
    unverified_file.write_text(
        "Windows Defender Controlled Folder Access (CFA)\nWindows Focus Assist\n",
        encoding="utf-8",
    )

    fake_git = _make_fake_git({"1a2b3c4d5e"})

    code, violations = check_audit(
        findings_path=findings_file,
        conformance_path=conformance_file,
        scans_path=scans_file,
        git_runner=fake_git,
        conformance_runner=lambda p: 0,
    )
    assert code == 0, f"Expected 0 violations, got: {violations}"
    assert len(violations) == 0

    out_file = tmp_path / "AUDIT_REPORT.md"
    report_md = build_report(
        findings_path=findings_file,
        accepted_path=tmp_path / "accepted.toml",
        conformance_path=conformance_file,
        scans_path=scans_file,
        chaos_path=chaos_file,
        perf_path=perf_file,
        unverified_path=unverified_file,
        output_path=out_file,
    )

    # Assert all 8 sections are present
    assert "## Summary" in report_md
    assert "## Findings by severity" in report_md
    assert "## Conformance" in report_md
    assert "## Scans" in report_md
    assert "## Chaos" in report_md
    assert "## Performance (measured)" in report_md
    assert "## What could not be verified" in report_md
    assert "## Residual risk" in report_md

    # Assert content rendering
    assert "FIND-001" in report_md
    assert "FIND-002" in report_md
    assert "1a2b3c4d5e" in report_md
    assert "12500.0 events/second" in report_md
    assert "Worker Process Killed" in report_md
    assert "Windows Defender Controlled Folder Access" in report_md


def test_check_fails_on_all_defined_violations(tmp_path: Path) -> None:
    """Assert check fails for every violation category."""
    # 1. OPEN CRITICAL and HIGH
    crit_file = tmp_path / "crit.toml"
    crit_file.write_text(
        """
[[finding]]
id = "CRIT-001"
title = "Critical RCE injection"
severity = "CRITICAL"
status = "OPEN"

[[finding]]
id = "HIGH-001"
title = "High privilege escalation"
severity = "HIGH"
status = "OPEN"
""",
        encoding="utf-8",
    )
    code, viols = check_audit(
        findings_path=crit_file,
        conformance_path=tmp_path / "conformance.toml",
        git_runner=_make_fake_git(set()),
    )
    assert code == 1
    assert any("OPEN CRITICAL finding: CRIT-001" in v for v in viols)
    assert any("OPEN HIGH finding: HIGH-001" in v for v in viols)

    # 2. MEDIUM without valid status
    med_file = tmp_path / "med.toml"
    med_file.write_text(
        """
[[finding]]
id = "MED-001"
title = "Unresolved medium issue"
severity = "MEDIUM"
status = "OPEN"
""",
        encoding="utf-8",
    )
    code, viols = check_audit(
        findings_path=med_file,
        conformance_path=tmp_path / "conformance.toml",
        git_runner=_make_fake_git(set()),
    )
    assert code == 1
    assert any("MEDIUM finding MED-001 status 'OPEN' invalid" in v for v in viols)

    # 3. FIXED without commit / invalid commit / unknown commit
    fix_file = tmp_path / "fix.toml"
    fix_file.write_text(
        """
[[finding]]
id = "FIX-001"
title = "Missing commit"
severity = "MEDIUM"
status = "FIXED"
fix_commit = ""

[[finding]]
id = "FIX-002"
title = "Bad commit format"
severity = "MEDIUM"
status = "FIXED"
fix_commit = "not-hex"

[[finding]]
id = "FIX-003"
title = "Unknown commit object"
severity = "MEDIUM"
status = "FIXED"
fix_commit = "deadbeef00"
""",
        encoding="utf-8",
    )
    code, viols = check_audit(
        findings_path=fix_file,
        conformance_path=tmp_path / "conformance.toml",
        git_runner=_make_fake_git(set()),
    )
    assert code == 1
    assert any("FIXED finding FIX-001 missing fix_commit" in v for v in viols)
    assert any("FIXED finding FIX-002 fix_commit 'not-hex' format invalid" in v for v in viols)
    assert any("FIXED finding FIX-003 commit 'deadbeef00' not verified by git" in v for v in viols)

    # 4. ACCEPTED with short justification
    acc_file = tmp_path / "acc.toml"
    acc_file.write_text(
        """
[[finding]]
id = "ACC-001"
title = "Short explanation"
severity = "MEDIUM"
status = "ACCEPTED"
justification = "Too short"
""",
        encoding="utf-8",
    )
    code, viols = check_audit(
        findings_path=acc_file,
        conformance_path=tmp_path / "conformance.toml",
        git_runner=_make_fake_git(set()),
    )
    assert code == 1
    assert any("ACCEPTED finding ACC-001 justification too short" in v for v in viols)

    # 5. Failing conformance runner
    conf_file = tmp_path / "conformance.toml"
    conf_file.write_text("[[requirement]]\nid = 'S1'\ntitle = 'T'\nstatus = 'PARTIAL'\n", encoding="utf-8")
    code, viols = check_audit(
        findings_path=tmp_path / "empty.toml",
        conformance_path=conf_file,
        conformance_runner=lambda p: 1,
        git_runner=_make_fake_git(set()),
    )
    assert code == 1
    assert any("Conformance check failed" in v for v in viols)

    # 6. FAILED scan step
    scan_file = tmp_path / "scans.json"
    scan_file.write_text(
        json.dumps(
            {
                "results": [
                    {"name": "bandit", "status": "FAILED"},
                ]
            }
        ),
        encoding="utf-8",
    )
    code, viols = check_audit(
        findings_path=tmp_path / "empty.toml",
        conformance_path=tmp_path / "conformance.toml",
        scans_path=scan_file,
        git_runner=_make_fake_git(set()),
    )
    assert code == 1
    assert any("Scan step 'bandit' status is FAILED" in v for v in viols)
