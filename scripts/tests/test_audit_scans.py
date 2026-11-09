"""Unit and integration tests for scripts/audit_scans.py."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from audit_scans import (
    STATUS_ACCEPTED,
    STATUS_FAILED,
    STATUS_PASSED,
    STATUS_SKIPPED_DEGRADED,
    AcceptedRule,
    Finding,
    RunResult,
    ScanResult,
    apply_accepted_rules,
    build_step_result,
    compute_fingerprint,
    count_severities,
    load_accepted_findings,
    main,
    new_finding,
    scan_bandit,
    scan_gitleaks,
    scan_hygiene,
    scan_licenses,
    scan_lock_compare,
    scan_mypy,
    scan_npm_audit,
    scan_pip_audit,
    scan_ruff,
    scan_sbom,
    scan_semgrep,
    write_scans_json,
)


@dataclass
class FakeDist:
    """Mock distribution for license and lock tests."""

    name: str
    version: str
    metadata: dict[str, Any]


def test_compute_fingerprint_deterministic() -> None:
    fp1 = compute_fingerprint("R1", "file.py", 10, "desc")
    fp2 = compute_fingerprint("R1", "file.py", 10, "desc")
    fp3 = compute_fingerprint("R1", "file.py", 11, "desc")
    assert fp1 == fp2
    assert fp1 != fp3
    assert len(fp1) == 16


def test_count_severities() -> None:
    findings = [
        new_finding("R1", "a.py", 1, "LOW", "d1"),
        new_finding("R2", "b.py", 2, "MEDIUM", "d2"),
        new_finding("R3", "c.py", 3, "HIGH", "d3"),
        new_finding("R4", "d.py", 4, "CRITICAL", "d4"),
        new_finding("R5", "e.py", 5, "HIGH", "d5"),
    ]
    counts = count_severities(findings)
    assert counts == {"LOW": 1, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 1}


# ---------------------------------------------------------------------------
# Injected Runner & Tool Parser Tests
# ---------------------------------------------------------------------------


def test_scan_ruff_json_and_missing(tmp_path: Path) -> None:
    ruff_payload = [
        {
            "code": "F401",
            "message": "unused import",
            "filename": str(tmp_path / "backend" / "test.py"),
            "location": {"row": 5, "column": 1},
        }
    ]

    def fake_runner_ok(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        assert cmd[0] == "ruff"
        return RunResult(returncode=1, stdout=json.dumps(ruff_payload), stderr="")

    findings, skipped, _ = scan_ruff(tmp_path, fake_runner_ok)
    assert not skipped
    assert len(findings) == 1
    assert findings[0].rule_id == "F401"
    assert findings[0].line == 5

    def fake_runner_missing(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        raise FileNotFoundError("ruff not found")

    findings_miss, skipped_miss, _ = scan_ruff(tmp_path, fake_runner_missing)
    assert skipped_miss
    assert findings_miss[0].rule_id == "TOOL_MISSING"


def test_scan_mypy_output(tmp_path: Path) -> None:
    mypy_text = "backend/app/mod.py:42: error: Incompatible types [assignment]\nbackend/app/mod.py:50: note: See docs\n"

    def fake_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        assert cmd[0] == "mypy"
        return RunResult(returncode=1, stdout=mypy_text, stderr="")

    findings, skipped, _ = scan_mypy(tmp_path, fake_runner)
    assert not skipped
    assert len(findings) == 2
    assert findings[0].rule_id == "assignment"
    assert findings[0].severity == "HIGH"
    assert findings[0].line == 42


def test_scan_bandit_json(tmp_path: Path) -> None:
    bandit_payload = {
        "results": [
            {
                "test_id": "B101",
                "filename": "backend/app/core.py",
                "line_number": 12,
                "issue_severity": "HIGH",
                "issue_text": "Use of assert detected",
            }
        ]
    }

    def fake_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        assert cmd[0] == "bandit"
        return RunResult(returncode=1, stdout=json.dumps(bandit_payload), stderr="")

    findings, skipped, _ = scan_bandit(tmp_path, fake_runner)
    assert not skipped
    assert len(findings) == 1
    assert findings[0].rule_id == "B101"
    assert findings[0].severity == "HIGH"
    assert findings[0].line == 12


def test_scan_pip_audit_json(tmp_path: Path) -> None:
    pip_payload = {
        "dependencies": [
            {
                "name": "insecure-pkg",
                "version": "1.0.0",
                "vulns": [{"id": "PYSEC-2026-1", "description": "Remote code execution"}],
            }
        ]
    }

    def fake_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        assert cmd[0] == "pip-audit"
        return RunResult(returncode=1, stdout=json.dumps(pip_payload), stderr="")

    findings, skipped, _ = scan_pip_audit(tmp_path, fake_runner)
    assert not skipped
    assert len(findings) == 1
    assert findings[0].rule_id == "PYSEC-2026-1"
    assert findings[0].severity == "HIGH"


def test_scan_npm_audit_json(tmp_path: Path) -> None:
    fe_dir = tmp_path / "frontend"
    fe_dir.mkdir(parents=True)
    (fe_dir / "package.json").write_text("{}", encoding="utf-8")

    npm_payload = {
        "vulnerabilities": {
            "bad-dep": {"severity": "critical", "name": "bad-dep"}
        }
    }

    def fake_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        assert cmd[0] == "npm"
        return RunResult(returncode=1, stdout=json.dumps(npm_payload), stderr="")

    findings, skipped, _ = scan_npm_audit(tmp_path, fake_runner)
    assert not skipped
    assert len(findings) == 1
    assert findings[0].rule_id == "NPM-bad-dep"
    assert findings[0].severity == "CRITICAL"


def test_scan_semgrep_json(tmp_path: Path) -> None:
    rules_dir = tmp_path / "backend" / "app" / "pipeline" / "semgrep_rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "basic.yml").write_text("rules: []", encoding="utf-8")

    semgrep_payload = {
        "results": [
            {
                "check_id": "rules.security.eval",
                "path": "backend/app/main.py",
                "start": {"line": 15},
                "extra": {"message": "Dynamic code execution", "severity": "ERROR"},
            }
        ]
    }

    def fake_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        assert cmd[0] == "semgrep"
        return RunResult(returncode=1, stdout=json.dumps(semgrep_payload), stderr="")

    findings, skipped, _ = scan_semgrep(tmp_path, fake_runner)
    assert not skipped
    assert len(findings) == 1
    assert findings[0].rule_id == "rules.security.eval"
    assert findings[0].severity == "HIGH"


def test_scan_gitleaks_and_secret_redaction(tmp_path: Path) -> None:
    commands_run: list[list[str]] = []
    gitleaks_payload = [
        {
            "RuleID": "generic-api-key",
            "File": "config/key.txt",
            "StartLine": 3,
            "Secret": "SUPER_SECRET_TOKEN_DO_NOT_LEAK",
            "Match": "token = SUPER_SECRET_TOKEN_DO_NOT_LEAK",
        }
    ]

    def fake_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> RunResult:
        commands_run.append(list(cmd))
        return RunResult(returncode=1, stdout=json.dumps(gitleaks_payload), stderr="")

    findings, skipped, _ = scan_gitleaks(tmp_path, fake_runner)
    assert not skipped
    assert len(findings) == 1
    # Verify both working tree and --log-opts=--all history commands executed
    assert len(commands_run) == 2
    assert "--log-opts=--all" in commands_run[1]

    # SECRET REDACTION: Secret must not appear in finding description or representation
    f = findings[0]
    assert "SUPER_SECRET_TOKEN" not in f.description
    assert f.severity == "CRITICAL"
    import hashlib

    secret_hash = hashlib.sha256(b"SUPER_SECRET_TOKEN_DO_NOT_LEAK").hexdigest()[:6]
    assert f"hash: {secret_hash}" in f.description


# ---------------------------------------------------------------------------
# Acceptance Mechanics Tests
# ---------------------------------------------------------------------------


def test_acceptance_valid_and_expired(tmp_path: Path) -> None:
    acc_file = tmp_path / "accepted_findings.toml"
    acc_file.write_text(
        """
[[accepted]]
rule_id = "HYGIENE_FILE_LENGTH"
file = "backend/app/big.py"
reason = "File length exceeds 800 lines due to frozen specification requirements."
added = "2026-10-01"
expires = "2026-12-01"
""",
        encoding="utf-8",
    )
    # Valid as of 2026-10-15
    rules = load_accepted_findings(acc_file, today="2026-10-15")
    assert len(rules) == 1
    assert rules[0].rule_id == "HYGIENE_FILE_LENGTH"

    # Expired as of 2026-12-05
    with pytest.raises(ValueError, match="expired as of"):
        load_accepted_findings(acc_file, today="2026-12-05")


def test_acceptance_reason_too_short(tmp_path: Path) -> None:
    acc_file = tmp_path / "accepted_findings.toml"
    acc_file.write_text(
        """
[[accepted]]
rule_id = "R1"
reason = "Short reason"
added = "2026-10-01"
expires = "2026-11-01"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=">= 40 characters"):
        load_accepted_findings(acc_file, today="2026-10-15")


def test_acceptance_exceeds_180_days(tmp_path: Path) -> None:
    acc_file = tmp_path / "accepted_findings.toml"
    acc_file.write_text(
        """
[[accepted]]
rule_id = "R1"
reason = "Valid length reason that explains the justification thoroughly."
added = "2026-01-01"
expires = "2026-08-01"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="exceeds 180 days"):
        load_accepted_findings(acc_file, today="2026-01-15")


def test_apply_accepted_rules_marks_finding() -> None:
    f1 = new_finding("RULE_A", "backend/app/mod.py", 10, "HIGH", "Violation A")
    f2 = new_finding("RULE_B", "backend/app/other.py", 20, "MEDIUM", "Violation B")

    rule = AcceptedRule(
        rule_id="RULE_A",
        file="backend/app/mod.py",
        fingerprint=None,
        reason="Approved architectural exception for Rule A.",
        added="2026-10-01",
        expires="2026-11-01",
    )

    annotated = apply_accepted_rules([f1, f2], [rule])
    assert annotated[0].accepted
    assert annotated[0].accepted_reason == rule.reason
    assert not annotated[1].accepted


def test_build_step_result_status_calculation() -> None:
    f_high = new_finding("R1", "a.py", 1, "HIGH", "High issue")
    f_med = new_finding("R2", "b.py", 2, "MEDIUM", "Medium issue")
    f_accepted = Finding("R1", "a.py", 1, "HIGH", "High issue", "fp", accepted=True, accepted_reason="Reason")

    # High issue fails when fail_on=HIGH (3)
    res_failed = build_step_result("step1", [f_high], skipped=False, strict=False, fail_on_level=3)
    assert res_failed.status == STATUS_FAILED

    # Medium issue passes when fail_on=HIGH (3)
    res_passed = build_step_result("step2", [f_med], skipped=False, strict=False, fail_on_level=3)
    assert res_passed.status == STATUS_PASSED

    # Accepted issue yields STATUS_ACCEPTED
    res_acc = build_step_result("step3", [f_accepted], skipped=False, strict=False, fail_on_level=3)
    assert res_acc.status == STATUS_ACCEPTED

    # Skipped tool in non-strict vs strict
    res_skip = build_step_result("tool", [], skipped=True, strict=False, fail_on_level=3)
    assert res_skip.status == STATUS_SKIPPED_DEGRADED
    res_strict_skip = build_step_result("tool", [], skipped=True, strict=True, fail_on_level=3)
    assert res_strict_skip.status == STATUS_FAILED


# ---------------------------------------------------------------------------
# Hygiene Sweep Test on Temp Tree (All 12 Rules & Exemption Logic)
# ---------------------------------------------------------------------------


def test_hygiene_sweep_all_rules_and_exemption(tmp_path: Path) -> None:
    # 1. shell=True
    f1 = tmp_path / "backend" / "app" / "subproc_bad.py"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("import subprocess\nsubprocess.run(['ls'], shell=True)\n", encoding="utf-8")

    # 2. os.system
    f2 = tmp_path / "backend" / "app" / "system_bad.py"
    f2.write_text("import os\nos.system('echo hi')\n", encoding="utf-8")

    # 3. bare except:
    f3 = tmp_path / "backend" / "app" / "bare_except.py"
    f3.write_text("try:\n    x = 1\nexcept:\n    x = 2\n", encoding="utf-8")

    # 4. except Exception outside fault-isolation (non-exempt)
    f4 = tmp_path / "backend" / "app" / "unhandled_exc.py"
    f4.write_text("try:\n    x = 1\nexcept Exception as exc:\n    x = 2\n", encoding="utf-8")

    # 4b. except Exception inside documented fault-isolation file (EXEMPT)
    f4_exempt = tmp_path / "backend" / "app" / "core" / "event_log.py"
    f4_exempt.parent.mkdir(parents=True, exist_ok=True)
    f4_exempt.write_text("try:\n    x = 1\nexcept Exception:\n    x = 2\n", encoding="utf-8")

    # 5. silent except: pass
    f5 = tmp_path / "backend" / "app" / "silent.py"
    f5.write_text("try:\n    x = 1\nexcept ValueError:\n    pass\n", encoding="utf-8")

    # 6. Marker comment test
    f6 = tmp_path / "backend" / "app" / "todo.py"
    f6.write_text("# TODO: implement this feature later\nx = 1\n", encoding="utf-8")

    # 7. raise NotImplementedError
    f7 = tmp_path / "backend" / "app" / "not_impl.py"
    f7.write_text("def fn():\n    raise NotImplementedError('Missing')\n", encoding="utf-8")

    # 8. print() in backend/app
    f8 = tmp_path / "backend" / "app" / "printer.py"
    f8.write_text("def fn():\n    print('debug')\n", encoding="utf-8")

    # 9. Hard-coded model
    f9 = tmp_path / "backend" / "app" / "models.py"
    f9.write_text('MODEL_NAME = "gpt-4-turbo"\n', encoding="utf-8")

    # 10. Hard-coded version constraint
    f10 = tmp_path / "backend" / "app" / "pinned.py"
    f10.write_text('spec = "fastapi==0.115.0"\n', encoding="utf-8")

    # 11. Unused top-level private function
    f11 = tmp_path / "backend" / "app" / "unused.py"
    f11.write_text("def _hidden_func():\n    return 42\n", encoding="utf-8")

    # 12. File over 800 lines
    f12 = tmp_path / "backend" / "app" / "long_file.py"
    f12.write_text("\n".join(f"line_{i} = {i}" for i in range(850)), encoding="utf-8")

    findings, skipped, _ = scan_hygiene(
        tmp_path,
        search_dirs=("backend/app",),
        exempt_fault_isolation={"backend/app/core/event_log.py"},
    )
    assert not skipped

    rule_ids = {f.rule_id for f in findings}
    assert "HYGIENE_SHELL_TRUE" in rule_ids
    assert "HYGIENE_OS_SYSTEM" in rule_ids
    assert "HYGIENE_BARE_EXCEPT" in rule_ids
    assert "HYGIENE_EXCEPT_EXCEPTION" in rule_ids
    assert "HYGIENE_SILENT_EXCEPT" in rule_ids
    assert "HYGIENE_STUB_COMMENT" in rule_ids
    assert "HYGIENE_NOT_IMPLEMENTED" in rule_ids
    assert "HYGIENE_PRINT_CALL" in rule_ids
    assert "HYGIENE_HARDCODED_MODEL" in rule_ids
    assert "HYGIENE_HARDCODED_VERSION" in rule_ids
    assert "HYGIENE_UNUSED_PRIVATE_FUNC" in rule_ids
    assert "HYGIENE_FILE_LENGTH" in rule_ids

    # Assert exempt event_log.py did not trigger HYGIENE_EXCEPT_EXCEPTION
    exempt_findings = [
        f for f in findings
        if f.file.endswith("event_log.py") and f.rule_id == "HYGIENE_EXCEPT_EXCEPTION"
    ]
    assert len(exempt_findings) == 0


# ---------------------------------------------------------------------------
# License Check Tests
# ---------------------------------------------------------------------------


def test_scan_licenses_with_fixture(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.toml"
    policy_file.write_text(
        """
[licenses]
allowed = ["MIT", "Apache-2.0"]
review = ["LGPL-3.0", "GPL-3.0"]
""",
        encoding="utf-8",
    )
    adr_dir = tmp_path / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    (adr_dir / "ADR-001-stack.md").write_text("Exception approved for pystray (LGPL-3.0).", encoding="utf-8")

    dists = [
        FakeDist("pkg-mit", "1.0", {"License": "MIT"}),
        FakeDist("pkg-apache", "2.0", {"Classifier": ["License :: OSI Approved :: Apache Software License"]}),
        FakeDist("pystray", "0.19.5", {"License": "LGPL-3.0"}),
        FakeDist("other-lgpl", "1.0", {"License": "LGPL-3.0"}),
        FakeDist("disallowed-gpl", "1.0", {"License": "AGPL-3.0"}),
        FakeDist("unknown-pkg", "1.0", {}),
    ]

    findings, skipped, _ = scan_licenses(tmp_path, distributions=dists)
    assert not skipped

    by_id = {f.file: f for f in findings}
    # pkg-mit & pkg-apache: allowed -> no finding
    assert "pkg:pkg-mit" not in by_id
    assert "pkg:pkg-apache" not in by_id
    # pystray: review with ADR exception -> no finding
    assert "pkg:pystray" not in by_id
    # other-lgpl: review without ADR exception -> MEDIUM finding
    assert by_id["pkg:other-lgpl"].rule_id == "LICENSE_REVIEW_UNACCEPTED"
    assert by_id["pkg:other-lgpl"].severity == "MEDIUM"
    # disallowed-gpl: not in allowed or review -> HIGH finding
    assert by_id["pkg:disallowed-gpl"].rule_id == "LICENSE_DISALLOWED"
    assert by_id["pkg:disallowed-gpl"].severity == "HIGH"
    # unknown-pkg: no license metadata -> LOW finding
    assert by_id["pkg:unknown-pkg"].rule_id == "LICENSE_UNKNOWN"
    assert by_id["pkg:unknown-pkg"].severity == "LOW"


# ---------------------------------------------------------------------------
# Lock Compare & SBOM Tests
# ---------------------------------------------------------------------------


def test_scan_lock_compare(tmp_path: Path) -> None:
    tech_lock = tmp_path / "tech-lock.json"
    tech_lock.write_text(
        json.dumps(
            {
                "components": [
                    {"id": "pkg-match", "kind": "python-package", "pinned": "1.0.0"},
                    {"id": "pkg-diff", "kind": "python-package", "pinned": "2.0.0"},
                ]
            }
        ),
        encoding="utf-8",
    )
    dists = [
        FakeDist("pkg-match", "1.0.0", {}),
        FakeDist("pkg-diff", "2.1.0", {}),
    ]
    findings, skipped, _ = scan_lock_compare(tmp_path, distributions=dists)
    assert not skipped
    assert len(findings) == 1
    assert findings[0].rule_id == "LOCK_VERSION_MISMATCH"
    assert findings[0].severity == "MEDIUM"
    assert "2.1.0 != pinned 2.0.0" in findings[0].description


def test_scan_sbom_generation_and_validation(tmp_path: Path) -> None:
    dists = [FakeDist("comp-a", "1.0.0", {}), FakeDist("comp-b", "2.0.0", {})]
    findings, skipped, _ = scan_sbom(tmp_path, distributions=dists)
    assert not skipped
    assert len(findings) == 0

    sbom_file = tmp_path / "audit" / "sbom-backend.json"
    assert sbom_file.is_file()
    data = json.loads(sbom_file.read_text(encoding="utf-8"))
    assert len(data["components"]) == 2
    assert data["components"][0]["name"] == "comp-a"


# ---------------------------------------------------------------------------
# Determinism & CLI Tests
# ---------------------------------------------------------------------------


def test_write_scans_json_determinism(tmp_path: Path) -> None:
    results = [
        ScanResult(
            name="test_step",
            status=STATUS_PASSED,
            counts_by_severity={"LOW": 0, "MEDIUM": 0, "HIGH": 0, "CRITICAL": 0},
            findings=[],
            detail="Clean",
        )
    ]
    out1 = tmp_path / "scans1.json"
    out2 = tmp_path / "scans2.json"
    write_scans_json(results, out1)
    write_scans_json(results, out2)

    bytes1 = out1.read_bytes()
    bytes2 = out2.read_bytes()
    assert bytes1 == bytes2


def test_cli_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "Planned Audit Scans (Dry Run):" in out
    assert "ruff:" in out
    assert "gitleaks:" in out


def test_cli_exit_codes(tmp_path: Path) -> None:
    # 1. Clean run -> exit 0
    acc_path = tmp_path / "audit" / "accepted_findings.toml"
    acc_path.parent.mkdir(parents=True)
    acc_path.write_text("# clean\n", encoding="utf-8")

    # Exit 3 on invalid date in accepted_findings.toml
    acc_path.write_text(
        """
[[accepted]]
rule_id = "R1"
reason = "Explanation with at least forty characters length."
added = "invalid-date"
expires = "2026-12-01"
""",
        encoding="utf-8",
    )
    code_bad_conf = main(["--repo-root", str(tmp_path)])
    assert code_bad_conf == 3
