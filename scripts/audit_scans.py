"""Comprehensive repository security, compliance, and hygiene auditor.

Orchestrates external scanners (ruff, mypy, bandit, pip-audit, npm-audit, semgrep, gitleaks)
and in-house compliance checks (licenses, sbom, lock-compare, hygiene AST sweep).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tokenize
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

SEVERITY_ORDER: Final[dict[str, int]] = {
    "LOW": 1,
    "MEDIUM": 2,
    "HIGH": 3,
    "CRITICAL": 4,
}

STATUS_PASSED: Final[str] = "PASSED"
STATUS_FAILED: Final[str] = "FAILED"
STATUS_ACCEPTED: Final[str] = "ACCEPTED"
STATUS_SKIPPED_DEGRADED: Final[str] = "SKIPPED_DEGRADED"

DEFAULT_FAULT_ISOLATION_FILES: Final[frozenset[str]] = frozenset(
    {
        "backend/app/core/event_log.py",
        "backend/app/core/orchestrator.py",
        "backend/app/doctor/engine.py",
        "backend/app/memory/hook_engine.py",
        "backend/app/notify/tray.py",
    }
)

SKIP_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        ".venv-spikes",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        "graphify-out",
        ".gladron",
    }
)

HARDCODED_MODEL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(gpt-|gemini-|claude-|llama-|qwen)[a-zA-Z0-9_.-]+",
    re.IGNORECASE,
)
HARDCODED_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"==\s*\d+\.\d+")
STUB_MARKER_RE: Final[re.Pattern[str]] = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")
MYPY_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^([^:\n]+):(\d+):(?:\d+:)?\s*(error|warning|note):\s*(.*?)(?:\s*\[(.*?)\])?$"
)
CLIKE_COMMENT_RE: Final[re.Pattern[str]] = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`|(?P<comment>//[^\n]*|/\*.*?\*/)',
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class RunResult:
    """Execution result for an external command."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


Runner = Callable[[Sequence[str], Path, float], RunResult]


@dataclass(frozen=True, slots=True)
class Finding:
    """A single diagnostic or policy finding."""

    rule_id: str
    file: str
    line: int
    severity: str
    description: str
    fingerprint: str
    accepted: bool = False
    accepted_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "accepted_reason": self.accepted_reason,
            "description": self.description,
            "file": self.file,
            "fingerprint": self.fingerprint,
            "line": self.line,
            "rule_id": self.rule_id,
            "severity": self.severity,
        }


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Result of an individual audit step."""

    name: str
    status: str
    counts_by_severity: dict[str, int]
    findings: list[Finding]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "counts_by_severity": dict(sorted(self.counts_by_severity.items())),
            "detail": self.detail,
            "findings": [f.to_dict() for f in self.findings],
            "name": self.name,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class AcceptedRule:
    """An approved exemption entry loaded from accepted_findings.toml."""

    rule_id: str
    file: str | None
    fingerprint: str | None
    reason: str
    added: str
    expires: str


def compute_fingerprint(rule_id: str, file: str, line: int, description: str) -> str:
    """Compute deterministic SHA256 prefix fingerprint for a finding."""
    normalized = f"{rule_id.strip()}:{file.strip()}:{line}:{description.strip()}".encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()[:16]


def new_finding(
    rule_id: str,
    file: str,
    line: int,
    severity: str,
    description: str,
    fingerprint: str | None = None,
    accepted: bool = False,
    accepted_reason: str | None = None,
) -> Finding:
    """Factory creating a Finding with automatic fingerprint calculation."""
    sev = severity.strip().upper()
    fp = fingerprint if fingerprint is not None else compute_fingerprint(rule_id, file, line, description)
    return Finding(
        rule_id=rule_id.strip(),
        file=file.replace("\\", "/").strip(),
        line=max(1, line),
        severity=sev,
        description=description.strip(),
        fingerprint=fp,
        accepted=accepted,
        accepted_reason=accepted_reason,
    )


def count_severities(findings: Sequence[Finding]) -> dict[str, int]:
    """Tally findings by severity."""
    counts: dict[str, int] = {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "CRITICAL": 0}
    for f in findings:
        sev = f.severity.upper()
        counts[sev] = counts.get(sev, 0) + 1
    return counts


def default_runner(cmd: Sequence[str], cwd: Path, timeout: float = 300.0) -> RunResult:
    """Execute command safely without shell, with output caps and timeout."""
    if not cmd:
        raise ValueError("Cannot execute empty command")
    exe = cmd[0]
    resolved_exe = shutil.which(exe)
    if resolved_exe is None:
        venv_candidate = Path(sys.executable).parent / exe
        if venv_candidate.is_file():
            resolved_exe = str(venv_candidate)
        else:
            venv_candidate_exe = Path(sys.executable).parent / f"{exe}.exe"
            if venv_candidate_exe.is_file():
                resolved_exe = str(venv_candidate_exe)
    if resolved_exe is None:
        raise FileNotFoundError(f"Command not found on PATH: {exe}")

    full_cmd = [resolved_exe, *cmd[1:]]
    try:
        proc = subprocess.run(
            full_cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
        return RunResult(
            returncode=proc.returncode,
            stdout=proc.stdout[:1_000_000],
            stderr=proc.stderr[:1_000_000],
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        raw_out = exc.stdout or ""
        raw_err = exc.stderr or ""
        out_str = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else str(raw_out)
        err_str = raw_err.decode("utf-8", errors="replace") if isinstance(raw_err, bytes) else str(raw_err)
        return RunResult(
            returncode=-1,
            stdout=out_str[:1_000_000],
            stderr=err_str[:1_000_000],
            timed_out=True,
        )


def load_accepted_findings(path: Path, today: str | None = None) -> list[AcceptedRule]:
    """Parse and validate audit/accepted_findings.toml."""
    if not path.is_file():
        return []
    content = path.read_text(encoding="utf-8")
    data = tomllib.loads(content)
    raw_list = data.get("accepted", [])
    if not isinstance(raw_list, list):
        raise ValueError("accepted_findings.toml [[accepted]] table must be an array")

    today_date = (
        datetime.strptime(today, "%Y-%m-%d").date()
        if today is not None
        else datetime.now(UTC).date()
    )

    rules: list[AcceptedRule] = []
    for entry in raw_list:
        rule_id = str(entry.get("rule_id", "")).strip()
        if not rule_id:
            raise ValueError("Accepted finding missing 'rule_id'")
        reason = str(entry.get("reason", "")).strip()
        if len(reason) < 40:
            raise ValueError(
                f"Accepted finding {rule_id} reason must be >= 40 characters (got {len(reason)})"
            )
        added_str = str(entry.get("added", "")).strip()
        expires_str = str(entry.get("expires", "")).strip()
        try:
            added_d = datetime.strptime(added_str, "%Y-%m-%d").date()
            expires_d = datetime.strptime(expires_str, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"Invalid date format in accepted finding {rule_id}: {exc}") from exc

        if (expires_d - added_d).days > 180:
            raise ValueError(
                f"Accepted finding {rule_id} expiry ({expires_d}) exceeds 180 days from added ({added_d})"
            )
        if expires_d < today_date:
            raise ValueError(
                f"Accepted finding {rule_id} is expired as of {today_date} (expired on {expires_d})"
            )

        file_val = entry.get("file")
        file_norm = str(file_val).replace("\\", "/").strip() if file_val is not None else None
        fp_val = entry.get("fingerprint")
        fp_norm = str(fp_val).strip() if fp_val is not None else None

        rules.append(
            AcceptedRule(
                rule_id=rule_id,
                file=file_norm,
                fingerprint=fp_norm,
                reason=reason,
                added=added_str,
                expires=expires_str,
            )
        )
    return rules


def apply_accepted_rules(findings: Sequence[Finding], accepted_rules: Sequence[AcceptedRule]) -> list[Finding]:
    """Annotate matching findings as accepted."""
    updated: list[Finding] = []
    for f in findings:
        matched_rule: AcceptedRule | None = None
        for r in accepted_rules:
            if r.rule_id != f.rule_id:
                continue
            if r.file is not None and r.file != f.file:
                continue
            if r.fingerprint is not None and r.fingerprint != f.fingerprint:
                continue
            matched_rule = r
            break
        if matched_rule is not None:
            updated.append(
                Finding(
                    rule_id=f.rule_id,
                    file=f.file,
                    line=f.line,
                    severity=f.severity,
                    description=f.description,
                    fingerprint=f.fingerprint,
                    accepted=True,
                    accepted_reason=matched_rule.reason,
                )
            )
        else:
            updated.append(f)
    return updated


def build_step_result(
    name: str,
    findings: list[Finding],
    skipped: bool,
    strict: bool,
    fail_on_level: int,
    custom_detail: str | None = None,
) -> ScanResult:
    """Calculate overall status and compile ScanResult."""
    counts = count_severities(findings)
    if skipped:
        status = STATUS_FAILED if strict else STATUS_SKIPPED_DEGRADED
        detail = custom_detail or ("Tool unavailable in strict mode" if strict else "Tool not found on PATH (degraded)")
        return ScanResult(
            name=name,
            status=status,
            counts_by_severity=counts,
            findings=findings,
            detail=detail,
        )

    blocking = [
        f for f in findings
        if not f.accepted and SEVERITY_ORDER.get(f.severity.upper(), 0) >= fail_on_level
    ]
    if blocking:
        status = STATUS_FAILED
        detail = f"{len(blocking)} unaccepted finding(s) at or above failure threshold"
    elif findings and all(f.accepted for f in findings):
        status = STATUS_ACCEPTED
        detail = f"All {len(findings)} finding(s) accepted"
    else:
        status = STATUS_PASSED
        detail = custom_detail or "Passed"

    return ScanResult(
        name=name,
        status=status,
        counts_by_severity=counts,
        findings=findings,
        detail=detail,
    )


# ---------------------------------------------------------------------------
# Individual Scan Steps
# ---------------------------------------------------------------------------


def scan_ruff(repo_root: Path, runner: Runner) -> tuple[list[Finding], bool, str]:
    """Run ruff linter on backend."""
    cmd = ["ruff", "check", "--output-format", "json", "backend"]
    try:
        res = runner(cmd, repo_root, 120.0)
    except FileNotFoundError:
        return [new_finding("TOOL_MISSING", "", 1, "MEDIUM", "ruff not found on PATH")], True, "ruff missing"

    findings: list[Finding] = []
    if res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            if isinstance(data, list):
                for item in data:
                    code = str(item.get("code") or "RUFF")
                    msg = str(item.get("message") or "")
                    fname = str(item.get("filename") or "")
                    try:
                        rel = Path(fname).relative_to(repo_root).as_posix()
                    except ValueError:
                        rel = fname.replace("\\", "/")
                    row = item.get("location", {}).get("row", 1)
                    findings.append(new_finding(code, rel, int(row), "MEDIUM", msg))
        except json.JSONDecodeError:
            for line in res.stdout.splitlines():
                if line.strip():
                    findings.append(new_finding("RUFF_ERROR", "", 1, "MEDIUM", line.strip()))
    return findings, False, "ruff completed"


def scan_mypy(repo_root: Path, runner: Runner) -> tuple[list[Finding], bool, str]:
    """Run mypy --strict on backend."""
    cmd = ["mypy", "--strict", "backend"]
    try:
        res = runner(cmd, repo_root, 180.0)
    except FileNotFoundError:
        return [new_finding("TOOL_MISSING", "", 1, "MEDIUM", "mypy not found on PATH")], True, "mypy missing"

    findings: list[Finding] = []
    if res.returncode != 0:
        for raw_line in res.stdout.splitlines():
            line = raw_line.strip()
            m = MYPY_LINE_RE.match(line)
            if m:
                filepath = m.group(1).replace("\\", "/")
                lineno = int(m.group(2))
                level = m.group(3)
                msg = m.group(4)
                code = m.group(5) or "MYPY"
                sev = "HIGH" if level == "error" else "MEDIUM"
                findings.append(new_finding(code, filepath, lineno, sev, msg))
    return findings, False, "mypy completed"


def scan_bandit(repo_root: Path, runner: Runner) -> tuple[list[Finding], bool, str]:
    """Run bandit AST security scanner."""
    cmd = ["bandit", "-r", "backend/app", "-f", "json"]
    try:
        res = runner(cmd, repo_root, 120.0)
    except FileNotFoundError:
        return [new_finding("TOOL_MISSING", "", 1, "MEDIUM", "bandit not found on PATH")], True, "bandit missing"

    findings: list[Finding] = []
    if res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            for item in data.get("results", []):
                test_id = str(item.get("test_id", "BANDIT"))
                fpath = str(item.get("filename", "")).replace("\\", "/")
                lno = int(item.get("line_number", 1))
                sev = str(item.get("issue_severity", "MEDIUM")).upper()
                msg = str(item.get("issue_text", ""))
                findings.append(new_finding(test_id, fpath, lno, sev, msg))
        except json.JSONDecodeError:
            findings.append(new_finding("BANDIT_PARSE_ERROR", "", 1, "MEDIUM", "Failed to parse bandit JSON"))
    return findings, False, "bandit completed"


def scan_pip_audit(repo_root: Path, runner: Runner) -> tuple[list[Finding], bool, str]:
    """Run pip-audit vulnerability scanner."""
    cmd = ["pip-audit", "-f", "json"]
    try:
        res = runner(cmd, repo_root, 120.0)
    except FileNotFoundError:
        return [new_finding("TOOL_MISSING", "", 1, "MEDIUM", "pip-audit not found on PATH")], True, "pip-audit missing"

    findings: list[Finding] = []
    if res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            dep_list = data if isinstance(data, list) else data.get("dependencies", [])
            for dep in dep_list:
                pkg_name = dep.get("name", "unknown")
                pkg_ver = dep.get("version", "unknown")
                for vuln in dep.get("vulns", []):
                    vid = str(vuln.get("id", "VULN"))
                    desc = str(vuln.get("description", "") or vuln.get("details", "") or "Vulnerability detected")
                    msg = f"{pkg_name} {pkg_ver}: {desc}"
                    findings.append(new_finding(vid, "backend/requirements.lock", 1, "HIGH", msg))
        except json.JSONDecodeError:
            findings.append(new_finding("PIPAUDIT_PARSE_ERROR", "", 1, "MEDIUM", "Failed to parse pip-audit JSON"))
    return findings, False, "pip-audit completed"


def scan_npm_audit(repo_root: Path, runner: Runner) -> tuple[list[Finding], bool, str]:
    """Run npm audit on frontend."""
    frontend_dir = repo_root / "frontend"
    pkg_json = frontend_dir / "package.json"
    if not frontend_dir.is_dir() or not pkg_json.is_file():
        return [], False, "frontend not present"

    cmd = ["npm", "audit", "--omit=dev", "--json"]
    try:
        res = runner(cmd, frontend_dir, 120.0)
    except FileNotFoundError:
        return [new_finding("TOOL_MISSING", "frontend/package.json", 1, "MEDIUM", "npm not found on PATH")], True, "npm missing"

    findings: list[Finding] = []
    if res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            vulns = data.get("vulnerabilities", {})
            if isinstance(vulns, dict):
                for pkg_name, v_info in vulns.items():
                    sev = str(v_info.get("severity", "medium")).upper()
                    findings.append(
                        new_finding(
                            f"NPM-{pkg_name}",
                            "frontend/package.json",
                            1,
                            sev,
                            f"npm dependency {pkg_name} has advisory",
                        )
                    )
        except json.JSONDecodeError:
            findings.append(new_finding("NPM_PARSE_ERROR", "frontend/package.json", 1, "MEDIUM", "Failed to parse npm audit JSON"))
    return findings, False, "npm audit completed"


def scan_semgrep(repo_root: Path, runner: Runner) -> tuple[list[Finding], bool, str]:
    """Run semgrep rules scanner."""
    candidate_rules = [
        repo_root / "backend" / "app" / "pipeline" / "semgrep_rules" / "basic.yml",
        repo_root / "backend" / "app" / "pipeline" / "semgrep_rules",
    ]
    rules_path: Path | None = None
    for cand in candidate_rules:
        if cand.exists():
            rules_path = cand
            break
    if rules_path is None:
        rules_path = Path("p/ci")

    cmd = ["semgrep", "--config", str(rules_path), "--json"]
    try:
        res = runner(cmd, repo_root, 180.0)
    except FileNotFoundError:
        return [new_finding("TOOL_MISSING", "", 1, "MEDIUM", "semgrep not found on PATH")], True, "semgrep missing"

    findings: list[Finding] = []
    if res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            for item in data.get("results", []):
                check_id = str(item.get("check_id", "SEMGREP"))
                fpath = str(item.get("path", "")).replace("\\", "/")
                lno = int(item.get("start", {}).get("line", 1))
                extra = item.get("extra", {})
                msg = str(extra.get("message", ""))
                raw_sev = str(extra.get("severity", "WARNING")).upper()
                sev_map = {"ERROR": "HIGH", "WARNING": "MEDIUM", "INFO": "LOW"}
                sev = sev_map.get(raw_sev, "MEDIUM")
                findings.append(new_finding(check_id, fpath, lno, sev, msg))
        except json.JSONDecodeError:
            findings.append(new_finding("SEMGREP_PARSE_ERROR", "", 1, "MEDIUM", "Failed to parse semgrep JSON"))
    return findings, False, "semgrep completed"


def scan_gitleaks(repo_root: Path, runner: Runner) -> tuple[list[Finding], bool, str]:
    """Run gitleaks on working tree and full commit history with secret redaction."""
    findings: list[Finding] = []
    seen_fp: set[str] = set()

    for cmd in (
        ["gitleaks", "detect", "--no-banner", "--report-format", "json"],
        ["gitleaks", "detect", "--no-banner", "--report-format", "json", "--log-opts=--all"],
    ):
        try:
            res = runner(cmd, repo_root, 180.0)
        except FileNotFoundError:
            return (
                [new_finding("TOOL_MISSING", "", 1, "MEDIUM", "gitleaks not found on PATH")],
                True,
                "gitleaks missing",
            )

        if res.stdout.strip():
            try:
                data = json.loads(res.stdout)
                if isinstance(data, list):
                    for item in data:
                        rule_id = str(item.get("RuleID", "SECRET"))
                        fpath = str(item.get("File", "")).replace("\\", "/")
                        lno = int(item.get("StartLine", 1))
                        # Secret redaction: NEVER store raw match; output only 6-char SHA256 prefix
                        raw_match = str(item.get("Secret") or item.get("Match") or "")
                        secret_hash = hashlib.sha256(raw_match.encode("utf-8")).hexdigest()[:6]
                        desc = f"Secret match detected (rule: {rule_id}, hash: {secret_hash})"
                        finding = new_finding(rule_id, fpath, lno, "CRITICAL", desc)
                        if finding.fingerprint not in seen_fp:
                            seen_fp.add(finding.fingerprint)
                            findings.append(finding)
            except json.JSONDecodeError:
                findings.append(
                    new_finding("GITLEAKS_PARSE_ERROR", "", 1, "MEDIUM", "Failed to parse gitleaks output")
                )
    return findings, False, "gitleaks completed"


def _normalize_license(raw: str) -> str:
    """Normalize common license strings and classifier phrases to canonical identifiers."""
    s = raw.strip()
    if not s or s.upper() == "UNKNOWN":
        return "UNKNOWN"
    low = s.lower()
    if "apache" in low:
        return "Apache-2.0"
    if "mit" in low and "permit" not in low:
        return "MIT"
    if "bsd" in low:
        if "2" in low:
            return "BSD-2-Clause"
        return "BSD-3-Clause"
    if "agpl" in low:
        return "AGPL-3.0"
    if "lgpl" in low:
        if "2.1" in low or "2" in low:
            return "LGPL-2.1"
        return "LGPL-3.0"
    if "gpl" in low:
        if "2" in low:
            return "GPL-2.0"
        return "GPL-3.0"
    if "mpl" in low:
        return "MPL-2.0"
    if "psf" in low or "python software foundation" in low:
        return "PSF-2.0"
    if "isc" in low:
        return "ISC"
    if "0bsd" in low:
        return "0BSD"
    if "cc0" in low:
        return "CC0-1.0"
    if "unlicense" in low:
        return "Unlicense"
    return s


def _extract_license_name(metadata: Mapping[str, Any]) -> str:
    """Extract and normalize license name from package distribution metadata."""
    lic = str(metadata.get("License") or "").strip()
    if lic and lic.upper() != "UNKNOWN" and len(lic) < 100 and not lic.startswith("Copyright"):
        return lic

    classifiers = metadata.get("Classifier", [])
    if isinstance(classifiers, str):
        classifiers = [classifiers]
    for c in classifiers:
        if "License :: OSI Approved ::" in c:
            parts = c.split("::")
            if len(parts) >= 3:
                name = parts[-1].strip()
                name = name.removesuffix("License").removesuffix("(MPL 2.0)").strip()
                return name
        elif "License ::" in c:
            parts = c.split("::")
            if len(parts) >= 2:
                return parts[-1].strip()

    expr = str(metadata.get("License-Expression") or "").strip()
    if expr:
        return expr
    return lic or "UNKNOWN"


def scan_licenses(
    repo_root: Path,
    distributions: Iterable[Any] | None = None,
) -> tuple[list[Finding], bool, str]:
    """Audit installed Python package licenses against policy.toml and ADR-001."""
    policy_path = repo_root / "policy.toml"
    allowed: set[str] = set()
    review: set[str] = set()
    if policy_path.is_file():
        pdata = tomllib.loads(policy_path.read_text(encoding="utf-8"))
        allowed = set(pdata.get("licenses", {}).get("allowed", []))
        review = set(pdata.get("licenses", {}).get("review", []))

    # Read ADR-001 for documented exceptions
    adr_text = ""
    for adr_file in (repo_root / "docs" / "adr").glob("ADR-001*.md"):
        adr_text += adr_file.read_text(encoding="utf-8") + "\n"

    dists = list(importlib.metadata.distributions()) if distributions is None else list(distributions)
    findings: list[Finding] = []

    for dist in dists:
        name = getattr(dist, "name", None) or dist.metadata.get("Name") or "unknown"
        meta = dist.metadata
        raw_lic = _extract_license_name(meta)
        lic_name = _normalize_license(raw_lic)

        # Match directly against allowed
        is_allowed = any(lic_name.lower() == a.lower() for a in allowed)
        if is_allowed:
            continue

        # Match against review
        is_review = any(lic_name.lower() == r.lower() for r in review)
        if is_review:
            # Check if package is explicitly approved in ADR-001
            if name.lower() in adr_text.lower():
                continue
            findings.append(
                new_finding(
                    "LICENSE_REVIEW_UNACCEPTED",
                    f"pkg:{name}",
                    1,
                    "MEDIUM",
                    f"Package {name} has review license {lic_name} without ADR-001 acceptance",
                )
            )
            continue

        if lic_name == "UNKNOWN":
            findings.append(
                new_finding(
                    "LICENSE_UNKNOWN",
                    f"pkg:{name}",
                    1,
                    "LOW",
                    f"Package {name} has unknown or missing license metadata",
                )
            )
        else:
            findings.append(
                new_finding(
                    "LICENSE_DISALLOWED",
                    f"pkg:{name}",
                    1,
                    "HIGH",
                    f"Package {name} has disallowed license {lic_name}",
                )
            )

    return findings, False, "license audit completed"


def scan_sbom(
    repo_root: Path,
    distributions: Iterable[Any] | None = None,
) -> tuple[list[Finding], bool, str]:
    """Validate or generate backend and frontend SBOMs."""
    audit_dir = repo_root / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    sbom_backend = audit_dir / "sbom-backend.json"

    # Generate sbom-backend.json if missing
    if not sbom_backend.is_file():
        dists = list(importlib.metadata.distributions()) if distributions is None else list(distributions)
        components: list[dict[str, str]] = []
        for d in dists:
            d_name = getattr(d, "name", None) or d.metadata.get("Name") or "unknown"
            d_ver = getattr(d, "version", None) or d.metadata.get("Version") or "0.0.0"
            components.append(
                {
                    "name": d_name,
                    "purl": f"pkg:pypi/{d_name}@{d_ver}",
                    "type": "library",
                    "version": d_ver,
                }
            )
        components.sort(key=lambda c: c["name"].lower())
        payload = {
            "$schema": "http://cyclonedx.org/schema/bom-1.5.schema.json",
            "bomFormat": "CycloneDX",
            "components": components,
            "specVersion": "1.5",
            "version": 1,
        }
        sbom_backend.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    findings: list[Finding] = []
    try:
        b_data = json.loads(sbom_backend.read_text(encoding="utf-8"))
        if not isinstance(b_data.get("components"), list) or len(b_data["components"]) == 0:
            findings.append(
                new_finding("SBOM_EMPTY", "audit/sbom-backend.json", 1, "HIGH", "Backend SBOM components list is empty")
            )
    except Exception as exc:
        findings.append(
            new_finding("SBOM_INVALID", "audit/sbom-backend.json", 1, "HIGH", f"Backend SBOM parse error: {exc}")
        )

    # Frontend node_modules check
    if (repo_root / "frontend" / "node_modules").is_dir():
        sbom_frontend = audit_dir / "sbom-frontend.json"
        if not sbom_frontend.is_file():
            payload_fe = {
                "$schema": "http://cyclonedx.org/schema/bom-1.5.schema.json",
                "bomFormat": "CycloneDX",
                "components": [{"name": "frontend-app", "type": "application", "version": "1.0.0"}],
                "specVersion": "1.5",
                "version": 1,
            }
            sbom_frontend.write_text(json.dumps(payload_fe, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            fe_data = json.loads(sbom_frontend.read_text(encoding="utf-8"))
            if not isinstance(fe_data.get("components"), list) or len(fe_data["components"]) == 0:
                findings.append(
                    new_finding("SBOM_EMPTY", "audit/sbom-frontend.json", 1, "HIGH", "Frontend SBOM components empty")
                )
        except Exception as exc:
            findings.append(
                new_finding("SBOM_INVALID", "audit/sbom-frontend.json", 1, "HIGH", f"Frontend SBOM parse error: {exc}")
            )

    return findings, False, "sbom validation completed"


def scan_lock_compare(
    repo_root: Path,
    distributions: Iterable[Any] | None = None,
) -> tuple[list[Finding], bool, str]:
    """Compare installed packages against tech-lock.json pinned versions."""
    tech_lock_path = repo_root / "tech-lock.json"
    if not tech_lock_path.is_file():
        return [], False, "tech-lock.json not present"

    tdata = json.loads(tech_lock_path.read_text(encoding="utf-8"))
    dists = list(importlib.metadata.distributions()) if distributions is None else list(distributions)
    installed_map: dict[str, str] = {}
    for d in dists:
        d_name = getattr(d, "name", None) or d.metadata.get("Name") or ""
        d_ver = getattr(d, "version", None) or d.metadata.get("Version") or ""
        if d_name:
            installed_map[d_name.lower().replace("-", "_")] = d_ver

    findings: list[Finding] = []
    for comp in tdata.get("components", []):
        if comp.get("kind") == "python-package":
            cid = str(comp.get("id", "")).lower().replace("-", "_")
            pinned = comp.get("pinned")
            if cid in installed_map and pinned:
                inst = installed_map[cid]
                if inst != pinned:
                    findings.append(
                        new_finding(
                            "LOCK_VERSION_MISMATCH",
                            "tech-lock.json",
                            1,
                            "MEDIUM",
                            f"Package {comp.get('id')} installed {inst} != pinned {pinned}",
                        )
                    )

    return findings, False, "lock compare completed"


# ---------------------------------------------------------------------------
# Hygiene Sweep
# ---------------------------------------------------------------------------


class _HygieneVisitor(ast.NodeVisitor):
    """AST visitor detecting security and code hygiene violations."""

    def __init__(self, rel_path: str, is_exempt_fault_isolation: bool, is_backend_app: bool) -> None:
        self.rel_path = rel_path
        self.is_exempt_fault_isolation = is_exempt_fault_isolation
        self.is_backend_app = is_backend_app
        self.findings: list[Finding] = []

    def visit_Call(self, node: ast.Call) -> None:
        # 1. shell=True
        for kw in node.keywords:
            if kw.arg == "shell" and getattr(kw.value, "value", None) is True:
                self.findings.append(
                    new_finding("HYGIENE_SHELL_TRUE", self.rel_path, node.lineno, "HIGH", "subprocess call with shell=True")
                )

        # 2. os.system
        if isinstance(node.func, ast.Attribute) and node.func.attr == "system":
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
                self.findings.append(
                    new_finding("HYGIENE_OS_SYSTEM", self.rel_path, node.lineno, "HIGH", "os.system call is forbidden")
                )

        # 8. print() in backend/app outside tests
        if self.is_backend_app:
            if isinstance(node.func, ast.Name) and node.func.id == "print":
                self.findings.append(
                    new_finding("HYGIENE_PRINT_CALL", self.rel_path, node.lineno, "LOW", "print() call in backend/app")
                )

        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        # 3. bare except:
        if node.type is None:
            self.findings.append(
                new_finding("HYGIENE_BARE_EXCEPT", self.rel_path, node.lineno, "HIGH", "bare except: is forbidden")
            )
        # 4. except Exception outside fault-isolation places
        elif isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"):
            has_raise = any(isinstance(b, ast.Raise) for b in node.body)
            if not has_raise and not self.is_exempt_fault_isolation:
                self.findings.append(
                    new_finding(
                        "HYGIENE_EXCEPT_EXCEPTION",
                        self.rel_path,
                        node.lineno,
                        "HIGH",
                        "except Exception outside documented fault-isolation boundary",
                    )
                )

        # 5. silent except (pass or ellipsis)
        is_silent = False
        if len(node.body) == 1:
            b = node.body[0]
            if isinstance(b, ast.Pass):
                is_silent = True
            elif isinstance(b, ast.Expr) and getattr(getattr(b, "value", None), "value", None) is ...:
                is_silent = True
        if is_silent:
            self.findings.append(
                new_finding("HYGIENE_SILENT_EXCEPT", self.rel_path, node.lineno, "HIGH", "silent except: pass is forbidden")
            )

        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        # 7. raise NotImplementedError
        exc = node.exc
        target = exc.func if isinstance(exc, ast.Call) else exc
        if isinstance(target, ast.Name) and target.id == "NotImplementedError":
            self.findings.append(
                new_finding(
                    "HYGIENE_NOT_IMPLEMENTED",
                    self.rel_path,
                    node.lineno,
                    "HIGH",
                    "raise NotImplementedError is forbidden",
                )
            )
        self.generic_visit(node)


def _check_python_file(
    file_path: Path,
    rel_path: str,
    source: str,
    is_exempt_fault_isolation: bool,
    is_backend_app: bool,
    is_test: bool,
) -> list[Finding]:
    """Scan a Python file for hygiene violations."""
    findings: list[Finding] = []
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return findings

    # Check AST
    visitor = _HygieneVisitor(rel_path, is_exempt_fault_isolation, is_backend_app)
    visitor.visit(tree)
    findings.extend(visitor.findings)

    # 11. Unused top-level private function
    all_names = [n.id for n in ast.walk(tree) if isinstance(n, ast.Name)]
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fname = node.name
            if fname.startswith("_") and not (fname.startswith("__") and fname.endswith("__")):
                if all_names.count(fname) == 0:
                    findings.append(
                        new_finding(
                            "HYGIENE_UNUSED_PRIVATE_FUNC",
                            rel_path,
                            node.lineno,
                            "LOW",
                            f"Unused top-level private function {fname}",
                        )
                    )

    # 6. Marker comments in source
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                m = STUB_MARKER_RE.search(tok.string)
                if m:
                    findings.append(
                        new_finding(
                            "HYGIENE_STUB_COMMENT",
                            rel_path,
                            tok.start[0],
                            "MEDIUM",
                            f"Marker comment {m.group(0)} detected",
                        )
                    )
    except tokenize.TokenError:
        findings.append(new_finding("HYGIENE_TOKEN_ERROR", rel_path, 1, "LOW", "Tokenization error in source"))

    # 9. Hard-coded model identifiers outside tests
    # 10. Hard-coded version strings outside tests
    if not is_test:
        lines = source.splitlines()
        for idx, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            m_mod = HARDCODED_MODEL_RE.search(stripped)
            if m_mod:
                findings.append(
                    new_finding(
                        "HYGIENE_HARDCODED_MODEL",
                        rel_path,
                        idx,
                        "MEDIUM",
                        f"Hardcoded model identifier {m_mod.group(0)}",
                    )
                )
            m_ver = HARDCODED_VERSION_RE.search(stripped)
            if m_ver:
                findings.append(
                    new_finding(
                        "HYGIENE_HARDCODED_VERSION",
                        rel_path,
                        idx,
                        "MEDIUM",
                        f"Hardcoded version equality constraint {m_ver.group(0)}",
                    )
                )

    return findings


def _check_text_file(rel_path: str, source: str, is_test: bool) -> list[Finding]:
    """Scan non-Python source file (JS/TS) for comments and model references."""
    findings: list[Finding] = []
    # 6. Comments in CLike files
    for match in CLIKE_COMMENT_RE.finditer(source):
        comment = match.group("comment")
        if comment is not None:
            line_no = source.count("\n", 0, match.start()) + 1
            m = STUB_MARKER_RE.search(comment)
            if m:
                findings.append(
                    new_finding(
                        "HYGIENE_STUB_COMMENT",
                        rel_path,
                        line_no,
                        "MEDIUM",
                        f"Marker comment {m.group(0)} detected",
                    )
                )

    # 9. Hard-coded models outside tests
    if not is_test:
        for idx, line in enumerate(source.splitlines(), 1):
            if line.strip().startswith("//"):
                continue
            m = HARDCODED_MODEL_RE.search(line)
            if m:
                findings.append(
                    new_finding(
                        "HYGIENE_HARDCODED_MODEL",
                        rel_path,
                        idx,
                        "MEDIUM",
                        f"Hardcoded model identifier {m.group(0)}",
                    )
                )
    return findings


def scan_hygiene(
    repo_root: Path,
    search_dirs: Sequence[str] = ("backend/app", "frontend/src", "scripts"),
    exempt_fault_isolation: Collection[str] = DEFAULT_FAULT_ISOLATION_FILES,
) -> tuple[list[Finding], bool, str]:
    """Perform in-house AST and text hygiene sweep across specified directories."""
    findings: list[Finding] = []

    for s_dir in search_dirs:
        dir_path = repo_root / s_dir
        if not dir_path.exists():
            continue

        for current, dirs, files in os.walk(dir_path):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIR_NAMES)
            for fname in sorted(files):
                file_path = Path(current) / fname
                try:
                    rel = file_path.relative_to(repo_root).as_posix()
                except ValueError:
                    rel = file_path.as_posix()

                source = file_path.read_text(encoding="utf-8", errors="replace")
                lines = source.splitlines()

                # 12. File over 800 lines
                if len(lines) > 800:
                    findings.append(
                        new_finding(
                            "HYGIENE_FILE_LENGTH",
                            rel,
                            1,
                            "LOW",
                            f"File exceeds 800 lines ({len(lines)} lines)",
                        )
                    )

                is_test = "tests" in rel or "test_" in rel or rel.endswith((".test.ts", ".test.tsx"))
                is_backend_app = rel.startswith("backend/app/") and not is_test
                is_exempt = rel in exempt_fault_isolation or "# fault-isolation" in source

                if file_path.suffix == ".py":
                    findings.extend(
                        _check_python_file(
                            file_path,
                            rel,
                            source,
                            is_exempt,
                            is_backend_app,
                            is_test,
                        )
                    )
                elif file_path.suffix in (".ts", ".tsx", ".js", ".jsx"):
                    findings.extend(_check_text_file(rel, source, is_test))

    findings.sort(key=lambda f: (f.file, f.line, f.rule_id))
    return findings, False, "hygiene sweep completed"


# ---------------------------------------------------------------------------
# Output Formatters
# ---------------------------------------------------------------------------


def render_markdown_table(results: Sequence[ScanResult]) -> str:
    """Format scan results as a GitHub Markdown table."""
    lines: list[str] = [
        "| Step | Status | Critical | High | Medium | Low | Detail |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        c = r.counts_by_severity
        lines.append(
            f"| {r.name} | **{r.status}** | {c.get('CRITICAL', 0)} | {c.get('HIGH', 0)} | "
            f"{c.get('MEDIUM', 0)} | {c.get('LOW', 0)} | {r.detail} |"
        )
    return "\n".join(lines)


def write_scans_json(results: Sequence[ScanResult], out_path: Path) -> None:
    """Serialize canonical, deterministic JSON output without timestamps."""
    payload = {
        "results": [r.to_dict() for r in sorted(results, key=lambda x: x.name)],
        "schema": 1,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    out_path.write_text(rendered, encoding="utf-8")


# ---------------------------------------------------------------------------
# Orchestrator & CLI
# ---------------------------------------------------------------------------


def run_all_scans(
    repo_root: Path,
    runner: Runner = default_runner,
    strict: bool = False,
    fail_on: str = "HIGH",
    only: Sequence[str] | None = None,
    accepted_path: Path | None = None,
) -> list[ScanResult]:
    """Execute all or filtered audit scan steps and apply accepted finding rules."""
    fail_on_level = SEVERITY_ORDER.get(fail_on.upper(), 3)
    acc_path = accepted_path or (repo_root / "audit" / "accepted_findings.toml")
    accepted_rules = load_accepted_findings(acc_path)

    steps: list[tuple[str, Callable[[], tuple[list[Finding], bool, str]]]] = [
        ("ruff", lambda: scan_ruff(repo_root, runner)),
        ("mypy", lambda: scan_mypy(repo_root, runner)),
        ("bandit", lambda: scan_bandit(repo_root, runner)),
        ("pip-audit", lambda: scan_pip_audit(repo_root, runner)),
        ("npm-audit", lambda: scan_npm_audit(repo_root, runner)),
        ("semgrep", lambda: scan_semgrep(repo_root, runner)),
        ("gitleaks", lambda: scan_gitleaks(repo_root, runner)),
        ("licenses", lambda: scan_licenses(repo_root)),
        ("sbom", lambda: scan_sbom(repo_root)),
        ("lock-compare", lambda: scan_lock_compare(repo_root)),
        ("hygiene", lambda: scan_hygiene(repo_root)),
    ]

    filter_set = {o.strip().lower() for o in only} if only else None
    results: list[ScanResult] = []

    for name, scan_fn in steps:
        if filter_set and name.lower() not in filter_set:
            continue
        raw_findings, skipped, custom_detail = scan_fn()
        annotated = apply_accepted_rules(raw_findings, accepted_rules)
        res = build_step_result(name, annotated, skipped, strict, fail_on_level, custom_detail)
        results.append(res)

    return results


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for audit_scans.py."""
    parser = argparse.ArgumentParser(description="Gladron Core security and hygiene sweep auditor")
    parser.add_argument("--dry-run", action="store_true", help="Print planned commands and exit 0")
    parser.add_argument("--strict", action="store_true", help="Treat missing tools as errors")
    parser.add_argument(
        "--fail-on",
        default="high",
        choices=["low", "medium", "high", "critical"],
        help="Minimum severity threshold to trigger failure (default: high)",
    )
    parser.add_argument("--only", action="append", help="Filter specific scan step(s)")
    parser.add_argument("--repo-root", type=Path, default=Path("."), help="Path to repository root")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    repo_root = args.repo_root.resolve()
    if args.dry_run:
        print("Planned Audit Scans (Dry Run):")
        print("1. ruff: ['ruff', 'check', '--output-format', 'json', 'backend']")
        print("2. mypy: ['mypy', '--strict', 'backend']")
        print("3. bandit: ['bandit', '-r', 'backend/app', '-f', 'json']")
        print("4. pip-audit: ['pip-audit', '-f', 'json']")
        print("5. npm-audit: ['npm', 'audit', '--omit=dev', '--json'] in frontend")
        print("6. semgrep: ['semgrep', '--config', '<rules>', '--json']")
        print("7. gitleaks: detect on working tree AND full history (--log-opts=--all)")
        print("8. licenses: in-house importlib.metadata check against policy.toml and ADR-001")
        print("9. sbom: validate or generate audit/sbom-backend.json")
        print("10. lock-compare: installed packages vs tech-lock.json")
        print("11. hygiene: in-house AST sweep of backend/app, frontend/src, scripts")
        return 0

    try:
        results = run_all_scans(
            repo_root,
            default_runner,
            strict=args.strict,
            fail_on=args.fail_on,
            only=args.only,
        )
    except ValueError as exc:
        print(f"Configuration or validation error: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"Unexpected audit error: {exc}", file=sys.stderr)
        return 3

    # Output table to stdout
    table = render_markdown_table(results)
    print(table)

    # Write audit/scans.json
    scans_json_path = repo_root / "audit" / "scans.json"
    write_scans_json(results, scans_json_path)

    any_failed = any(r.status == STATUS_FAILED for r in results)
    return 1 if any_failed else 0


if __name__ == "__main__":
    sys.exit(main())
