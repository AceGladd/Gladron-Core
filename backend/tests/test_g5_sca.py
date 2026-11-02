"""Tests for verification pipeline gate G5: SCA, supply chain security, and license policies."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import LicensePolicy, PolicyConfig, Settings
from app.core.enums import GateId, GateStatus, ModuleKind, Severity, Verdict
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo
from app.pipeline.devsecops import ToolStatus
from app.pipeline.gates.base import GateContext, ModuleView, Runner
from app.pipeline.gates.g5_sca import (
    DependencyCheck,
    DependencyChecker,
    EvidenceDependencyChecker,
    ScaGate,
    parse_npm_audit_json,
    parse_osv_scanner_json,
    parse_pip_audit_json,
)
from app.pipeline.manifests import Dep
from app.pipeline.stack import StackInfo
from app.techintel.tech_lock import Component, TechLock, WindowsInfo


def _init_repo(path: Path) -> GitRepo:
    """Initialize a real git repository for testing commits and diffs."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    repo = GitRepo(path)
    repo.run("config", "user.name", "Gladron")
    repo.run("config", "user.email", "gladron@example.com")
    return repo


def _make_component(name: str, pin: str) -> Component:
    return Component(
        id=name,
        kind="pypi",
        pinned=pin,
        pinned_released_at="2026-01-01T00:00:00Z",
        latest_stable=pin,
        latest_released_at="2026-01-01T00:00:00Z",
        status="stable",
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=False, native_build_required=False),
        rejected_newer=[],
        sources=[],
        decision="approved",
        adr=None,
    )


def _make_tech_lock(components: Sequence[Component] = ()) -> TechLock:
    return TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=list(components),
    )


def _make_context(
    worktree: Path,
    repo: GitRepo,
    base_ref: str,
    head_sha: str,
    *,
    runner: Runner,
    tech_lock: TechLock | None = None,
) -> GateContext:
    mod = ModuleView(
        id="mod_g5",
        order_index=1,
        title="SCA Module",
        kind=ModuleKind.FEATURE,
        description="Gate G5 testing module",
        acceptance_criteria=("Dependencies must be secure and verified",),
        allowed_paths=("**/*",),
        allowed_dependencies=(),
    )
    stack = StackInfo(
        kind="python",
        python=None,
        node=None,
        npm=None,
        lint_cmds=(),
        type_cmds=(),
        build_cmds=(),
        test_cmds=(),
        contract_test_cmds=(),
        notes=(),
    )
    return GateContext(
        project_id="proj-g5-test",
        module=mod,
        attempt=1,
        worktree=worktree,
        base_ref=base_ref,
        head_sha=head_sha,
        settings=Settings(allowed_project_roots=[str(worktree)]),
        policy=PolicyConfig(),
        frozen_files={},
        contract_tests=None,
        graph=None,
        file_to_module={},
        allowed_dependencies=frozenset(),
        tech_lock=tech_lock,
        stack=stack,
        run=runner,
        progress=lambda msg: None,
        git=repo,
        now=lambda: datetime.now(UTC),
    )


class _MockChecker(DependencyChecker):
    """Configurable dependency checker tracking checked packages."""

    def __init__(self, checks: dict[str, DependencyCheck] | None = None) -> None:
        self.checks = checks or {}
        self.checked_names: list[str] = []

    def check(self, dep: Dep, *, project_id: str) -> DependencyCheck:
        self.checked_names.append(dep.name)
        if dep.name in self.checks:
            return self.checks[dep.name]
        return DependencyCheck(
            verdict=Verdict.APPROVE,
            reasons=(),
            pinnable=True,
            quarantine_ok=True,
            license="MIT",
        )


def _hash_directory(path: Path) -> dict[str, str]:
    """Compute sha256 hashes of all files in directory to verify immutability."""
    result: dict[str, str] = {}
    for p in sorted(path.rglob("*")):
        if p.is_file() and ".git" not in p.parts:
            rel = str(p.relative_to(path)).replace("\\", "/")
            result[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


# ---------------------------------------------------------------------------
# 1. Parsers with Realistic JSON for all 3 Tools
# ---------------------------------------------------------------------------


def test_parse_osv_scanner_json() -> None:
    """parse_osv_scanner_json extracts vulnerabilities with severity and lockfile paths."""
    sample_json = json.dumps(
        {
            "results": [
                {
                    "source": {"path": "package-lock.json", "type": "lockfile"},
                    "packages": [
                        {
                            "package": {"name": "axios", "version": "0.21.1", "ecosystem": "npm"},
                            "vulnerabilities": [
                                {
                                    "id": "GHSA-cph5-m8f7-6c5x",
                                    "summary": "SSRF in Axios",
                                    "database_specific": {"severity": "HIGH"},
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    )

    findings = parse_osv_scanner_json(sample_json)
    assert len(findings) == 1
    f = findings[0]
    assert f.gate == GateId.G5
    assert f.severity == Severity.HIGH
    assert f.rule_id == "SCA_GHSA-cph5-m8f7-6c5x"
    assert f.file == "package-lock.json"
    assert "SSRF in Axios" in f.message


def test_parse_pip_audit_json() -> None:
    """parse_pip_audit_json extracts vulnerabilities with fix_versions and severity mappings."""
    sample_json = json.dumps(
        {
            "dependencies": [
                {
                    "name": "cryptography",
                    "version": "3.3.1",
                    "vulns": [
                        {
                            "id": "PYSEC-2021-63",
                            "fix_versions": ["3.3.2"],
                            "description": "Buffer overflow in cryptography",
                            "cvss": 7.5,
                        }
                    ],
                }
            ]
        }
    )

    findings = parse_pip_audit_json(sample_json)
    assert len(findings) == 1
    f = findings[0]
    assert f.gate == GateId.G5
    assert f.severity == Severity.HIGH
    assert f.rule_id == "SCA_PYSEC-2021-63"
    assert "fixed in: 3.3.2" in f.message


def test_parse_npm_audit_json_severities() -> None:
    """parse_npm_audit_json correctly maps critical, high, moderate, and low severities."""
    sample_json = json.dumps(
        {
            "vulnerabilities": {
                "tar": {
                    "name": "tar",
                    "severity": "critical",
                    "via": [{"url": "https://github.com/advisories/GHSA-9r2w-394v-53qc"}],
                    "fixAvailable": True,
                },
                "qs": {
                    "name": "qs",
                    "severity": "high",
                    "via": [],
                    "fixAvailable": True,
                },
                "minimist": {
                    "name": "minimist",
                    "severity": "moderate",
                    "via": [],
                    "fixAvailable": False,
                },
                "debug": {
                    "name": "debug",
                    "severity": "low",
                    "via": [],
                    "fixAvailable": False,
                },
            }
        }
    )

    findings = parse_npm_audit_json(sample_json)
    assert len(findings) == 4
    sev_map = {f.rule_id: f.severity for f in findings}
    assert sev_map["SCA_GHSA-9r2w-394v-53qc"] == Severity.CRITICAL
    assert sev_map["SCA_NPM_qs"] == Severity.HIGH
    assert sev_map["SCA_NPM_minimist"] == Severity.MEDIUM
    assert sev_map["SCA_NPM_debug"] == Severity.LOW


# ---------------------------------------------------------------------------
# 2. No Manifest Change -> PASSED (Skipped Note)
# ---------------------------------------------------------------------------


def test_no_manifest_change_skipped_pass(tmp_path: Path) -> None:
    """Commits touching non-manifest files cleanly pass with skipped note."""
    repo = _init_repo(tmp_path)
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial commit")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "update app code")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    checker = _MockChecker()
    gate = ScaGate(checker=checker, licenses=LicensePolicy())
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, "", "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    assert outcome.data.get("skipped") == "no dependency changes"
    assert checker.checked_names == []


# ---------------------------------------------------------------------------
# 3. Added Dependency with REJECT / REVIEW Verdicts -> Findings
# ---------------------------------------------------------------------------


def test_added_dependency_reject_and_review_verdicts(tmp_path: Path) -> None:
    """Candidate dependencies with REJECT or REVIEW verdicts yield blocking findings."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("urllib3==1.26.5\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial requirements")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text(
        "urllib3==1.26.5\nbad-pkg==1.0.0\nreview-pkg==2.0.0\n",
        encoding="utf-8",
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "add bad and review packages")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    checker = _MockChecker(
        checks={
            "bad-pkg": DependencyCheck(
                verdict=Verdict.REJECT,
                reasons=("unmaintained package",),
                pinnable=True,
                quarantine_ok=True,
                license="MIT",
            ),
            "review-pkg": DependencyCheck(
                verdict=Verdict.REVIEW,
                reasons=("new maintainer transfer",),
                pinnable=True,
                quarantine_ok=True,
                license="MIT",
            ),
        }
    )

    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=checker, licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, '{"results": []}', "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    rule_ids = {f.rule_id for f in outcome.findings}
    assert "G5_DEPENDENCY_REJECTED" in rule_ids
    assert "G5_DEPENDENCY_NEEDS_REVIEW" in rule_ids


# ---------------------------------------------------------------------------
# 4. Quarantine Failure
# ---------------------------------------------------------------------------


def test_added_dependency_quarantine_failure(tmp_path: Path) -> None:
    """Quarantine installation errors yield G5_QUARANTINE_FAILED findings."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text("risky-pkg==1.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add risky pkg")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    checker = _MockChecker(
        checks={
            "risky-pkg": DependencyCheck(
                verdict=Verdict.REJECT,
                reasons=("quarantine build timed out",),
                pinnable=True,
                quarantine_ok=False,
                license="MIT",
            )
        }
    )

    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=checker, licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, '{"results": []}', "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    q_finding = next((f for f in outcome.findings if f.rule_id == "G5_QUARANTINE_FAILED"), None)
    assert q_finding is not None
    assert q_finding.severity == Severity.HIGH


# ---------------------------------------------------------------------------
# 5. Young Release
# ---------------------------------------------------------------------------


def test_added_dependency_young_release(tmp_path: Path) -> None:
    """Releases younger than min_release_age_days produce G5_TOO_YOUNG findings."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text("fresh-pkg==1.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add fresh pkg")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    checker = _MockChecker(
        checks={
            "fresh-pkg": DependencyCheck(
                verdict=Verdict.REJECT,
                reasons=("release is 3 days old, min_release_age is 14 days",),
                pinnable=True,
                quarantine_ok=True,
                license="MIT",
            )
        }
    )

    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=checker, licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, '{"results": []}', "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    young_finding = next((f for f in outcome.findings if f.rule_id == "G5_TOO_YOUNG"), None)
    assert young_finding is not None
    assert young_finding.severity == Severity.HIGH


# ---------------------------------------------------------------------------
# 6. License Cases (Not Allowed & Review)
# ---------------------------------------------------------------------------


def test_license_policies_not_allowed_and_review(tmp_path: Path) -> None:
    """Disallowed licenses produce HIGH findings; review licenses produce MEDIUM findings."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text(
        "gpl-pkg==1.0.0\nmpl-pkg==1.0.0\n", encoding="utf-8"
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "add license test pkgs")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    checker = _MockChecker(
        checks={
            "gpl-pkg": DependencyCheck(
                verdict=Verdict.APPROVE,
                reasons=(),
                pinnable=True,
                quarantine_ok=True,
                license="GPL-3.0-only",
            ),
            "mpl-pkg": DependencyCheck(
                verdict=Verdict.APPROVE,
                reasons=(),
                pinnable=True,
                quarantine_ok=True,
                license="MPL-2.0",
            ),
        }
    )

    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    policy = LicensePolicy(allowed=["MIT", "Apache-2.0"], review=["MPL-2.0"])
    gate = ScaGate(checker=checker, licenses=policy, tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, '{"results": []}', "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    rule_map = {f.rule_id: f.severity for f in outcome.findings}
    assert rule_map.get("G5_LICENSE_NOT_ALLOWED") == Severity.HIGH
    assert rule_map.get("G5_LICENSE_REVIEW") == Severity.MEDIUM


# ---------------------------------------------------------------------------
# 7. Typosquat Detection
# ---------------------------------------------------------------------------


def test_typosquat_detection(tmp_path: Path) -> None:
    """Typosquatting warnings trigger CRITICAL G5_TYPOSQUAT findings."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text("reqeusts==2.25.1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add typosquat package")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    checker = _MockChecker(
        checks={
            "reqeusts": DependencyCheck(
                verdict=Verdict.REJECT,
                reasons=("possible typosquat of popular package 'requests'",),
                pinnable=True,
                quarantine_ok=True,
                license="MIT",
            )
        }
    )

    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=checker, licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, '{"results": []}', "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    typo_finding = next((f for f in outcome.findings if f.rule_id == "G5_TYPOSQUAT"), None)
    assert typo_finding is not None
    assert typo_finding.severity == Severity.CRITICAL


# ---------------------------------------------------------------------------
# 8. Lock-Pinned Dependency Skips Supply-Chain but gets Scanner Findings
# ---------------------------------------------------------------------------


def test_lock_pinned_dependency_skips_checker_but_gets_scanner_findings(tmp_path: Path) -> None:
    """Pre-pinned packages skip supply-chain checks but are still checked by scanners."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("flask==2.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    # Change to requirements.lock
    (tmp_path / "requirements.lock").write_text("pinned-pkg==1.2.3\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add requirements.lock")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    lock = _make_tech_lock([_make_component("pinned-pkg", "1.2.3")])

    checker = _MockChecker()

    # Scanner reports vulnerability for requirements.lock
    sample_osv = json.dumps(
        {
            "results": [
                {
                    "source": {"path": "requirements.lock", "type": "lockfile"},
                    "packages": [
                        {
                            "package": {"name": "pinned-pkg", "version": "1.2.3", "ecosystem": "PyPI"},
                            "vulnerabilities": [
                                {
                                    "id": "GHSA-xxxx-yyyy-zzzz",
                                    "summary": "High vuln",
                                    "database_specific": {"severity": "HIGH"},
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    )

    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=checker, licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        tech_lock=lock,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, sample_osv, "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    # Checker skipped for pinned package
    assert "pinned-pkg" not in checker.checked_names
    # But scanner finding was recorded
    assert any(f.rule_id == "SCA_GHSA-xxxx-yyyy-zzzz" for f in outcome.findings)


# ---------------------------------------------------------------------------
# 9. OSV-Scanner Finding HIGH -> FAILED
# ---------------------------------------------------------------------------


def test_osv_scanner_finding_high_fails_gate(tmp_path: Path) -> None:
    """When osv-scanner reports HIGH severity vulnerabilities, gate fails."""
    repo = _init_repo(tmp_path)
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init lock")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "package-lock.json").write_text('{"packages": {"foo": "1.0"}}', encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "update lock")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    canned_osv = json.dumps(
        {
            "results": [
                {
                    "source": {"path": "package-lock.json", "type": "lockfile"},
                    "packages": [
                        {
                            "package": {"name": "foo", "version": "1.0", "ecosystem": "npm"},
                            "vulnerabilities": [
                                {
                                    "id": "GHSA-vuln-high",
                                    "summary": "Severe remote code execution",
                                    "database_specific": {"severity": "HIGH"},
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    )

    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=_MockChecker(), licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, canned_osv, "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.FAILED
    assert any(f.severity == Severity.HIGH for f in outcome.findings)


# ---------------------------------------------------------------------------
# 10. All Scanners Missing -> SKIPPED_DEGRADED
# ---------------------------------------------------------------------------


def test_all_scanners_missing_skipped_degraded(tmp_path: Path) -> None:
    """When all scanners for touched ecosystem are missing, status is SKIPPED_DEGRADED."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text("clean-pkg==1.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add dep")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    # All Python scanners missing
    missing_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", None, None, False, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", None, None, False, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=_MockChecker(), licenses=LicensePolicy(), tool_detectors=missing_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, "", "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.SKIPPED_DEGRADED


# ---------------------------------------------------------------------------
# 11. Some Scanners Present -> PASSED when Clean with Degraded Note
# ---------------------------------------------------------------------------


def test_some_scanners_present_clean_passes_with_degraded_note(tmp_path: Path) -> None:
    """When at least one scanner is available and clean, gate passes with degraded notes."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text("safe-pkg==1.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "add safe dep")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    # pip-audit is present, osv-scanner is missing
    tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", None, None, False, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=_MockChecker(), licenses=LicensePolicy(), tool_detectors=tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, '{"dependencies": []}', "", False, False, 0.01),
    )

    outcome = gate.run(ctx)
    assert outcome.status == GateStatus.PASSED
    notes = outcome.data.get("degraded_notes")
    assert isinstance(notes, list)
    assert any("osv-scanner not available" in str(n) for n in notes)


# ---------------------------------------------------------------------------
# 12. Unchanged Dependencies: Checker Never Called
# ---------------------------------------------------------------------------


def test_checker_never_called_for_unchanged_dependencies(tmp_path: Path) -> None:
    """Checker is strictly invoked only for added or version-modified dependencies."""
    repo = _init_repo(tmp_path)
    (tmp_path / "requirements.txt").write_text("stable-base==1.0.0\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    (tmp_path / "requirements.txt").write_text(
        "stable-base==1.0.0\nnew-dep==2.0.0\n", encoding="utf-8"
    )
    repo.run("add", ".")
    repo.run("commit", "-m", "add new dep only")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    checker = _MockChecker()
    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=checker, licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(tuple(args), 0, '{"dependencies": []}', "", False, False, 0.01),
    )

    gate.run(ctx)
    assert "stable-base" not in checker.checked_names
    assert "new-dep" in checker.checked_names


# ---------------------------------------------------------------------------
# 13. Immutability: Gate Never Writes the Lock (Hash Compare)
# ---------------------------------------------------------------------------


def test_gate_never_writes_the_lock(tmp_path: Path) -> None:
    """ScaGate execution is strictly read-only and never modifies lockfiles or worktree."""
    repo = _init_repo(tmp_path)
    (tmp_path / "package-lock.json").write_text('{"name": "test", "lockfileVersion": 3}', encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")
    base_ref = repo.run("rev-parse", "HEAD").stdout.strip()

    lock_content = '{"name": "test", "lockfileVersion": 3, "packages": {}}'
    (tmp_path / "package-lock.json").write_text(lock_content, encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "update lockfile")
    head_sha = repo.run("rev-parse", "HEAD").stdout.strip()

    hashes_before = _hash_directory(tmp_path)

    checker = EvidenceDependencyChecker(licenses=LicensePolicy())
    available_tools = {
        "osv-scanner": lambda r, lk: ToolStatus("osv-scanner", "/bin/osv", "1.0", True, None, None),
        "pip-audit": lambda r, lk: ToolStatus("pip-audit", "/bin/pip-audit", "2.0", True, None, None),
        "npm": lambda r, lk: ToolStatus("npm", "/bin/npm", "10.0", True, None, None),
    }

    gate = ScaGate(checker=checker, licenses=LicensePolicy(), tool_detectors=available_tools)
    ctx = _make_context(
        tmp_path,
        repo,
        base_ref,
        head_sha,
        runner=lambda args, **kw: ExecResult(
            tuple(args), 0, '{"vulnerabilities": {}}', "", False, False, 0.01
        ),
    )

    gate.run(ctx)
    hashes_after = _hash_directory(tmp_path)
    assert hashes_before == hashes_after
