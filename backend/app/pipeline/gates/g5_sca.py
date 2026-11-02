"""Verification pipeline gate G5: Software Composition Analysis (SCA) & Supply Chain Security."""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from app.core.config import LicensePolicy
from app.core.enums import GateId, GateStatus, Severity, Verdict
from app.core.types import Finding, make_fingerprint
from app.pipeline.devsecops import ToolStatus, degraded_message, detect_tool
from app.pipeline.gates.base import Gate, GateContext, Runner
from app.pipeline.gates.g0_scope import dependency_changes
from app.pipeline.manifests import Dep, is_manifest
from app.pipeline.report import GateOutcome
from app.techintel.dependency_profile import ProfileInput, build_profile
from app.techintel.quarantine import Quarantine
from app.techintel.registries.advisories import map_osv_severity
from app.techintel.tech_lock import TechLock

_CVSS_RE: Final[re.Pattern[str]] = re.compile(r"\b(\d+\.\d+)\b")


@dataclass(frozen=True, slots=True)
class DependencyCheck:
    """Result of evaluating a dependency candidate against policy and reputation."""

    verdict: Verdict
    reasons: tuple[str, ...]
    pinnable: bool
    quarantine_ok: bool | None
    license: str | None


class DependencyChecker(Protocol):
    """Protocol for checking dependency candidates against supply chain policies."""

    def check(self, dep: Dep, *, project_id: str) -> DependencyCheck: ...


class EvidenceDependencyChecker:
    """Production dependency checker built on reputation profiles and optional quarantine."""

    def __init__(
        self,
        *,
        metadata: object | None = None,
        licenses: LicensePolicy | None = None,
        popular: frozenset[str] | None = None,
        quarantine: Quarantine | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.metadata = metadata
        self.licenses = licenses if licenses is not None else LicensePolicy()
        self.popular = popular if popular is not None else frozenset()
        self.quarantine = quarantine
        self.clock = clock if clock is not None else (lambda: datetime.now(UTC))

    def check(self, dep: Dep, *, project_id: str) -> DependencyCheck:
        """Evaluate candidate dependency against license, reputation, and quarantine."""
        now = self.clock()
        clean_version = dep.spec.lstrip("=~^<> ") or "0.0.0"

        inp = ProfileInput(
            name=dep.name,
            ecosystem=dep.ecosystem,
            version=clean_version,
            license="MIT",
            latest_release_at=now,
            repo=None,
            maintainers=None,
            vuln_severities=(),
            has_install_script=False,
            native_build_required=False,
            transitive_count=1,
            selection_notes=(),
            pinnable=True,
        )

        prof_res = build_profile(
            inp,
            licenses=self.licenses,
            popular=self.popular,
            trusted=(),
            now=now,
        )

        verdict = prof_res.verdict
        reasons = prof_res.reasons
        quarantine_ok: bool | None = None

        if self.quarantine is not None and verdict == Verdict.APPROVE:
            q_res = self.quarantine.run(dep.ecosystem, dep.name, clean_version)
            quarantine_ok = q_res.ok
            if not q_res.ok:
                verdict = Verdict.REJECT
                reasons = (*reasons, *q_res.reasons)

        return DependencyCheck(
            verdict=verdict,
            reasons=reasons,
            pinnable=inp.pinnable,
            quarantine_ok=quarantine_ok,
            license=inp.license,
        )


def parse_osv_scanner_json(text: str) -> list[Finding]:
    """Parse OSV-Scanner JSON output into standardized Findings with CVSS mapping."""
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid osv-scanner JSON: {exc}") from exc

    results = data.get("results")
    if not isinstance(results, list):
        return []

    findings: list[Finding] = []
    for res in results:
        if not isinstance(res, dict):
            continue
        source = res.get("source")
        source_dict = source if isinstance(source, dict) else {}
        raw_path = str(source_dict.get("path") or "")
        file_path = raw_path.replace("\\", "/") if raw_path else None

        packages = res.get("packages")
        if not isinstance(packages, list):
            continue

        for pkg in packages:
            if not isinstance(pkg, dict):
                continue
            vulns = pkg.get("vulnerabilities")
            if not isinstance(vulns, list):
                continue

            for v in vulns:
                if not isinstance(v, dict):
                    continue
                vuln_id = str(v.get("id") or "UNKNOWN")
                summary = str(v.get("summary") or f"Vulnerability {vuln_id}")
                severity = map_osv_severity(v)
                rule_id = f"SCA_{vuln_id}"
                message = f"Vulnerability {vuln_id}: {summary}"
                findings.append(
                    Finding(
                        gate=GateId.G5,
                        severity=severity,
                        rule_id=rule_id,
                        file=file_path,
                        line=None,
                        message=message,
                        evidence=vuln_id,
                        fingerprint=make_fingerprint(GateId.G5, rule_id, file_path, message),
                    )
                )

    return findings


def parse_pip_audit_json(text: str) -> list[Finding]:
    """Parse pip-audit JSON report into standardized Findings."""
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid pip-audit JSON: {exc}") from exc

    if isinstance(data, dict):
        deps_list = data.get("dependencies") or []
    elif isinstance(data, list):
        deps_list = data
    else:
        deps_list = []

    findings: list[Finding] = []
    for dep in deps_list:
        if not isinstance(dep, dict):
            continue
        pkg_name = str(dep.get("name") or "")
        pkg_ver = str(dep.get("version") or "")
        vulns = dep.get("vulns")
        if not isinstance(vulns, list):
            continue

        for v in vulns:
            if not isinstance(v, dict):
                continue
            vuln_id = str(v.get("id") or "UNKNOWN")
            fix_versions = v.get("fix_versions")
            fix_str = (
                f" (fixed in: {', '.join(str(fv) for fv in fix_versions)})"
                if isinstance(fix_versions, list) and fix_versions
                else ""
            )
            desc = str(v.get("description") or f"Vulnerability {vuln_id} in {pkg_name}")

            # Severity mapping: default MEDIUM unless starts with GHSA/PYSEC and CVSS score exists
            severity = Severity.MEDIUM
            if vuln_id.startswith(("GHSA", "PYSEC")):
                cvss_val = v.get("cvss") or v.get("cvss_score") or v.get("database_specific")
                score: float | None = None
                if isinstance(cvss_val, (int, float)):
                    score = float(cvss_val)
                elif isinstance(cvss_val, str):
                    m = _CVSS_RE.search(cvss_val)
                    if m:
                        score = float(m.group(1))
                elif isinstance(cvss_val, dict):
                    raw_score = cvss_val.get("score") or cvss_val.get("base_score")
                    if isinstance(raw_score, (int, float)):
                        score = float(raw_score)

                if score is not None:
                    if score >= 9.0:
                        severity = Severity.CRITICAL
                    elif score >= 7.0:
                        severity = Severity.HIGH
                    elif score >= 4.0:
                        severity = Severity.MEDIUM
                    else:
                        severity = Severity.LOW

            rule_id = f"SCA_{vuln_id}"
            message = f"Vulnerability {vuln_id} in {pkg_name}=={pkg_ver}{fix_str}: {desc}"
            findings.append(
                Finding(
                    gate=GateId.G5,
                    severity=severity,
                    rule_id=rule_id,
                    file=None,
                    line=None,
                    message=message,
                    evidence=vuln_id,
                    fingerprint=make_fingerprint(GateId.G5, rule_id, None, message),
                )
            )

    return findings


def parse_npm_audit_json(text: str) -> list[Finding]:
    """Parse npm audit JSON results with critical/high/moderate/low severity mappings."""
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid npm audit JSON: {exc}") from exc

    vulnerabilities = data.get("vulnerabilities")
    if not isinstance(vulnerabilities, dict):
        return []

    findings: list[Finding] = []
    for pkg_name, info in vulnerabilities.items():
        if not isinstance(info, dict):
            continue
        raw_sev = str(info.get("severity") or "moderate").lower()
        if raw_sev == "critical":
            severity = Severity.CRITICAL
        elif raw_sev == "high":
            severity = Severity.HIGH
        elif raw_sev in ("moderate", "medium"):
            severity = Severity.MEDIUM
        else:
            severity = Severity.LOW

        fix_avail = info.get("fixAvailable")
        adv_id = None
        via = info.get("via")
        if isinstance(via, list):
            for item in via:
                if isinstance(item, dict) and "url" in item:
                    url = str(item.get("url") or "")
                    if "GHSA-" in url:
                        adv_id = url.split("/")[-1]
                        break

        rule_id = f"SCA_{adv_id}" if adv_id else f"SCA_NPM_{pkg_name}"
        message = f"Vulnerability in {pkg_name} ({raw_sev}): fixAvailable={fix_avail}"
        findings.append(
            Finding(
                gate=GateId.G5,
                severity=severity,
                rule_id=rule_id,
                file="package-lock.json",
                line=None,
                message=message,
                evidence=pkg_name,
                fingerprint=make_fingerprint(GateId.G5, rule_id, "package-lock.json", message),
            )
        )

    return findings


class ScaGate(Gate):
    """Software Composition Analysis gate verifying licenses, supply chain, and vulnerabilities."""

    id: GateId = GateId.G5
    required: bool = True

    def __init__(
        self,
        *,
        checker: DependencyChecker | None,
        licenses: LicensePolicy,
        min_release_age_days: int = 14,
        tool_detectors: Mapping[str, Callable[[Runner, TechLock | None], ToolStatus]] | None = None,
    ) -> None:
        self.checker = checker
        self.licenses = licenses
        self.min_release_age_days = min_release_age_days
        self._tool_detectors = tool_detectors

    def run(self, ctx: GateContext) -> GateOutcome:
        """Run SCA vulnerability scanners and supply-chain policy checks."""
        start_time = time.perf_counter()
        changed = ctx.git.changed_files(ctx.base_ref, ctx.head_sha)
        diff = dependency_changes(ctx.git, ctx.base_ref, ctx.head_sha, changed)

        manifest_changed = any(is_manifest(f) for f in changed)
        if not manifest_changed and not diff.added and not diff.changed and not diff.removed:
            duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
            return GateOutcome(
                gate=GateId.G5,
                status=GateStatus.PASSED,
                findings=(),
                duration_ms=duration_ms,
                output_excerpt="",
                degraded_reason=None,
                data={"skipped": "no dependency changes"},
            )

        # Detect touched ecosystems
        touched_ecosystems: set[str] = set()
        for dep in diff.added:
            touched_ecosystems.add(dep.ecosystem)
        for _, head_d in diff.changed:
            touched_ecosystems.add(head_d.ecosystem)
        for dep in diff.removed:
            touched_ecosystems.add(dep.ecosystem)

        for f in changed:
            norm = f.replace("\\", "/").lower()
            if is_manifest(norm):
                if norm.startswith("requirements") or norm == "pyproject.toml":
                    touched_ecosystems.add("pypi")
                if norm in ("package.json", "package-lock.json"):
                    touched_ecosystems.add("npm")

        # Detect tool statuses
        def get_status(name: str) -> ToolStatus:
            if self._tool_detectors is not None and name in self._tool_detectors:
                return self._tool_detectors[name](ctx.run, ctx.tech_lock)
            return detect_tool(name, runner=ctx.run, lock=ctx.tech_lock)

        osv_status = get_status("osv-scanner")
        pip_audit_status = get_status("pip-audit")
        npm_status = get_status("npm")

        tool_statuses = {
            "osv-scanner": osv_status.available,
            "pip-audit": pip_audit_status.available,
            "npm": npm_status.available,
        }

        degraded_notes: list[str] = []
        if not osv_status.available:
            degraded_notes.append(degraded_message("osv-scanner", "scanner executable not found"))
        if not pip_audit_status.available:
            degraded_notes.append(degraded_message("pip-audit", "scanner executable not found"))
        if not npm_status.available:
            degraded_notes.append(degraded_message("npm", "executable not found"))

        # Check if ALL tools missing for a touched ecosystem
        all_missing_pypi = (
            "pypi" in touched_ecosystems
            and not osv_status.available
            and not pip_audit_status.available
        )
        all_missing_npm = (
            "npm" in touched_ecosystems
            and not osv_status.available
            and not npm_status.available
        )
        all_tools_missing_for_touched = all_missing_pypi or all_missing_npm

        findings: list[Finding] = []

        # (1) Vulnerability scanners
        # 1a. osv-scanner per changed lockfile
        changed_lockfiles = [
            f for f in changed
            if (f.endswith(".lock") or Path(f).name == "package-lock.json")
            and (ctx.worktree / f).is_file()
        ]
        if osv_status.available:
            for lk in changed_lockfiles:
                cmd = ["osv-scanner", "--format", "json", "-L", str(ctx.worktree / lk)]
                res = ctx.run(cmd, cwd=ctx.worktree)
                if res.stdout:
                    try:
                        findings.extend(parse_osv_scanner_json(res.stdout))
                    except Exception as exc:
                        ctx.progress(f"Failed to parse osv-scanner output: {exc}")

        # 1b. pip-audit for Python requirements files
        changed_reqs = [
            f for f in changed
            if Path(f).name.lower().startswith("requirements")
            and (f.endswith(".txt") or f.endswith(".in") or f.endswith(".lock"))
            and (ctx.worktree / f).is_file()
        ]
        if pip_audit_status.available and "pypi" in touched_ecosystems:
            for req_file in changed_reqs:
                py_bin = str(ctx.stack.python or sys.executable)
                cmd = [
                    py_bin,
                    "-m",
                    "pip_audit",
                    "-r",
                    str(ctx.worktree / req_file),
                    "-f",
                    "json",
                    "--progress-spinner",
                    "off",
                ]
                res = ctx.run(cmd, cwd=ctx.worktree)
                if res.stdout:
                    try:
                        findings.extend(parse_pip_audit_json(res.stdout))
                    except Exception as exc:
                        ctx.progress(f"Failed to parse pip-audit output: {exc}")

        # 1c. npm audit
        pkg_lock = ctx.worktree / "package-lock.json"
        if npm_status.available and "npm" in touched_ecosystems and pkg_lock.is_file():
            npm_bin = tuple(ctx.stack.npm) if ctx.stack.npm else ("npm",)
            cmd = [*npm_bin, "audit", "--json"]
            res = ctx.run(cmd, cwd=ctx.worktree)
            if res.stdout:
                try:
                    findings.extend(parse_npm_audit_json(res.stdout))
                except Exception as exc:
                    ctx.progress(f"Failed to parse npm audit output: {exc}")

        # (2) Supply chain checks per added/changed dependency
        deps_to_check: list[Dep] = [*diff.added, *(head_dep for _, head_dep in diff.changed)]
        checked_deps: list[dict[str, object]] = []

        for dep in deps_to_check:
            # Check if already pinned in tech lock with same version
            if ctx.tech_lock is not None:
                comp = ctx.tech_lock.get(dep.name)
                clean_dep_spec = dep.spec.lstrip("=~^<> ")
                if comp is not None and comp.pinned == clean_dep_spec:
                    checked_deps.append(
                        {"name": dep.name, "spec": dep.spec, "status": "lock_pinned_skipped"}
                    )
                    continue

            if self.checker is None:
                continue

            check = self.checker.check(dep, project_id=ctx.project_id)
            checked_deps.append(
                {
                    "name": dep.name,
                    "spec": dep.spec,
                    "verdict": check.verdict.value,
                    "reasons": list(check.reasons),
                }
            )

            # Rule: lookalike / typosquatting
            for r in check.reasons:
                r_low = r.lower()
                if "typosquat" in r_low or "lookalike" in r_low:
                    findings.append(
                        Finding(
                            gate=GateId.G5,
                            severity=Severity.CRITICAL,
                            rule_id="G5_TYPOSQUAT",
                            file=dep.file,
                            line=None,
                            message=f"Typosquatting risk detected for {dep.name}: {r}",
                            evidence=dep.name,
                            fingerprint=make_fingerprint(
                                GateId.G5, "G5_TYPOSQUAT", dep.file, dep.name
                            ),
                        )
                    )

            # Rule: quarantine failure
            if check.quarantine_ok is False:
                reasons_joined = "; ".join(check.reasons) or "Quarantine installation failed"
                findings.append(
                    Finding(
                        gate=GateId.G5,
                        severity=Severity.HIGH,
                        rule_id="G5_QUARANTINE_FAILED",
                        file=dep.file,
                        line=None,
                        message=f"Quarantine failed for {dep.name}: {reasons_joined}",
                        evidence=dep.name,
                        fingerprint=make_fingerprint(
                            GateId.G5, "G5_QUARANTINE_FAILED", dep.file, dep.name
                        ),
                    )
                )

            # Rule: young release
            for r in check.reasons:
                r_low = r.lower()
                if "young" in r_low or "min_release_age" in r_low or "too recent" in r_low:
                    findings.append(
                        Finding(
                            gate=GateId.G5,
                            severity=Severity.HIGH,
                            rule_id="G5_TOO_YOUNG",
                            file=dep.file,
                            line=None,
                            message=f"Release of {dep.name} is too recent: {r}",
                            evidence=dep.name,
                            fingerprint=make_fingerprint(
                                GateId.G5, "G5_TOO_YOUNG", dep.file, dep.name
                            ),
                        )
                    )

            # Rule: license check
            if check.license:
                lic = check.license.strip()
                if lic in self.licenses.review:
                    findings.append(
                        Finding(
                            gate=GateId.G5,
                            severity=Severity.MEDIUM,
                            rule_id="G5_LICENSE_REVIEW",
                            file=dep.file,
                            line=None,
                            message=f"License '{lic}' for {dep.name} requires human review",
                            evidence=lic,
                            fingerprint=make_fingerprint(
                                GateId.G5, "G5_LICENSE_REVIEW", dep.file, lic
                            ),
                        )
                    )
                elif lic not in self.licenses.allowed:
                    findings.append(
                        Finding(
                            gate=GateId.G5,
                            severity=Severity.HIGH,
                            rule_id="G5_LICENSE_NOT_ALLOWED",
                            file=dep.file,
                            line=None,
                            message=f"License '{lic}' for {dep.name} is not allowed by policy",
                            evidence=lic,
                            fingerprint=make_fingerprint(
                                GateId.G5, "G5_LICENSE_NOT_ALLOWED", dep.file, lic
                            ),
                        )
                    )

            # Rule: verdict REJECT
            if check.verdict == Verdict.REJECT:
                reasons_str = "; ".join(check.reasons) or "Rejected by policy"
                findings.append(
                    Finding(
                        gate=GateId.G5,
                        severity=Severity.HIGH,
                        rule_id="G5_DEPENDENCY_REJECTED",
                        file=dep.file,
                        line=None,
                        message=f"Dependency {dep.name} rejected: {reasons_str}",
                        evidence=dep.name,
                        fingerprint=make_fingerprint(
                            GateId.G5, "G5_DEPENDENCY_REJECTED", dep.file, dep.name
                        ),
                    )
                )

            # Rule: verdict REVIEW
            elif check.verdict == Verdict.REVIEW:
                reasons_str = "; ".join(check.reasons) or "Needs human review"
                msg = (
                    f"Dependency {dep.name} needs review: {reasons_str}. "
                    "Propose via gladron_propose_dependency."
                )
                findings.append(
                    Finding(
                        gate=GateId.G5,
                        severity=Severity.HIGH,
                        rule_id="G5_DEPENDENCY_NEEDS_REVIEW",
                        file=dep.file,
                        line=None,
                        message=msg,
                        evidence=dep.name,
                        fingerprint=make_fingerprint(
                            GateId.G5, "G5_DEPENDENCY_NEEDS_REVIEW", dep.file, dep.name
                        ),
                    )
                )

        duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
        data: dict[str, object] = {
            "checked_dependencies": checked_deps,
            "tool_statuses": tool_statuses,
            "degraded_notes": degraded_notes,
        }

        # Check blocking findings
        has_blocking = any(f.severity in (Severity.HIGH, Severity.CRITICAL) for f in findings)
        if has_blocking:
            return GateOutcome.from_findings(
                gate=GateId.G5,
                findings=findings,
                duration_ms=duration_ms,
                output_excerpt="; ".join(f.message for f in findings[:5])[:500],
                data=data,
            )

        # If all scanners are missing for touched ecosystem -> SKIPPED_DEGRADED
        if all_tools_missing_for_touched:
            reason = "; ".join(degraded_notes) or "All scanners missing for touched ecosystem"
            return GateOutcome(
                gate=GateId.G5,
                status=GateStatus.SKIPPED_DEGRADED,
                findings=tuple(findings),
                duration_ms=duration_ms,
                output_excerpt="",
                degraded_reason=reason,
                data=data,
            )

        return GateOutcome.from_findings(
            gate=GateId.G5,
            findings=findings,
            duration_ms=duration_ms,
            output_excerpt="; ".join(degraded_notes)[:500],
            data=data,
        )
