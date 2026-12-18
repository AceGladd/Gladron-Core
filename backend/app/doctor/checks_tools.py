"""External tools, security scanners, and dependency audit diagnostic checks (M12.2)."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.core.config import load_policy
from app.doctor.engine import Check, CheckResult, CheckStatus, DoctorContext, FunctionCheck
from app.techintel.tech_lock import TechLock

logger = logging.getLogger(__name__)


def _is_strict_mode(ctx: DoctorContext) -> bool:
    gates = getattr(ctx.settings, "gates", None)
    if gates is not None and hasattr(gates, "strict_mode"):
        return bool(gates.strict_mode)
    policy_path = ctx.repo_root / "policy.toml"
    if policy_path.is_file():
        try:
            policy = load_policy(policy_path)
            return bool(policy.gates.strict_mode)
        except Exception:
            return False
    return False


@dataclass(frozen=True, slots=True)
class ToolDeps:
    """Dependencies and loaders required for external tools diagnostic checks."""

    tech_lock_loader: Callable[[], TechLock]
    npm_dir: Path | None


def check_tools_semgrep(ctx: DoctorContext, deps: ToolDeps) -> CheckResult:
    """Verify Semgrep SAST tool availability and version against tech-lock."""
    out = ctx.run_tool(["semgrep", "--version"], 20.0)
    is_strict = _is_strict_mode(ctx)

    if out.returncode == 127 or "not found" in out.stderr.lower() or out.timed_out:
        status = CheckStatus.FAIL if is_strict else CheckStatus.WARN
        return CheckResult(
            id="tools.semgrep",
            title="Semgrep SAST tool",
            group="tools",
            status=status,
            cause="semgrep missing (optional external tool); semgrep gate will be SKIPPED_DEGRADED",
        )

    lock = deps.tech_lock_loader()
    comp = lock.get("semgrep")
    pinned = comp.pinned if comp is not None else None
    if pinned:
        m = re.search(r"(\d+\.\d+\.\d+)", out.stdout)
        actual = m.group(1) if m else out.stdout.strip()
        if actual != pinned:
            return CheckResult(
                id="tools.semgrep",
                title="Semgrep SAST tool",
                group="tools",
                status=CheckStatus.WARN,
                cause=f"semgrep version mismatch: {actual} vs locked {pinned}",
                data={"version": actual, "pinned": pinned},
            )

    return CheckResult(
        id="tools.semgrep",
        title="Semgrep SAST tool",
        group="tools",
        status=CheckStatus.OK,
        cause="",
    )


def check_tools_gitleaks(ctx: DoctorContext, deps: ToolDeps) -> CheckResult:
    """Verify Gitleaks secret scanner tool availability and version against tech-lock."""
    out = ctx.run_tool(["gitleaks", "version"], 20.0)
    if out.returncode == 127 or "not found" in out.stderr.lower() or out.timed_out:
        out = ctx.run_tool(["gitleaks", "--version"], 20.0)

    is_strict = _is_strict_mode(ctx)
    if out.returncode == 127 or "not found" in out.stderr.lower() or out.timed_out:
        status = CheckStatus.FAIL if is_strict else CheckStatus.WARN
        return CheckResult(
            id="tools.gitleaks",
            title="Gitleaks secrets scanner",
            group="tools",
            status=status,
            cause="gitleaks missing (optional external tool); gitleaks gate will be SKIPPED_DEGRADED",
        )

    lock = deps.tech_lock_loader()
    comp = lock.get("gitleaks")
    pinned = comp.pinned if comp is not None else None
    if pinned:
        m = re.search(r"(\d+\.\d+\.\d+)", out.stdout)
        actual = m.group(1) if m else out.stdout.strip()
        clean_pinned = pinned.lstrip("v")
        if actual != clean_pinned and actual != pinned:
            return CheckResult(
                id="tools.gitleaks",
                title="Gitleaks secrets scanner",
                group="tools",
                status=CheckStatus.WARN,
                cause=f"gitleaks version mismatch: {actual} vs locked {pinned}",
                data={"version": actual, "pinned": pinned},
            )

    return CheckResult(
        id="tools.gitleaks",
        title="Gitleaks secrets scanner",
        group="tools",
        status=CheckStatus.OK,
        cause="",
    )


def check_tools_sca(ctx: DoctorContext, deps: ToolDeps) -> CheckResult:
    """Verify Software Composition Analysis (SCA) tools availability (pip-audit, npm audit)."""
    is_strict = _is_strict_mode(ctx)
    out = ctx.run_tool(["pip-audit", "--version"], 20.0)
    if out.returncode == 127 or "not found" in out.stderr.lower() or out.timed_out:
        out_osv = ctx.run_tool(["osv-scanner", "--version"], 20.0)
        if out_osv.returncode == 127 or "not found" in out_osv.stderr.lower() or out_osv.timed_out:
            status = CheckStatus.FAIL if is_strict else CheckStatus.WARN
            return CheckResult(
                id="tools.sca",
                title="SCA vulnerability scanner",
                group="tools",
                status=status,
                cause="SCA tools missing (optional external tool); sca gate will be SKIPPED_DEGRADED",
            )

    if deps.npm_dir is not None:
        out_npm = ctx.run_tool(["npm", "--version"], 20.0)
        if out_npm.returncode == 127 or "not found" in out_npm.stderr.lower() or out_npm.timed_out:
            status = CheckStatus.FAIL if is_strict else CheckStatus.WARN
            return CheckResult(
                id="tools.sca",
                title="SCA vulnerability scanner",
                group="tools",
                status=status,
                cause="npm missing for sca; sca gate will be SKIPPED_DEGRADED",
            )

    return CheckResult(
        id="tools.sca",
        title="SCA vulnerability scanner",
        group="tools",
        status=CheckStatus.OK,
        cause="",
    )


def check_tools_sbom(ctx: DoctorContext, deps: ToolDeps) -> CheckResult:
    """Verify SBOM generation capabilities (built-in g8_sbom gate and optional cyclonedx tool)."""
    try:
        import app.pipeline.gates.g8_sbom  # noqa: F401
    except Exception as exc:
        return CheckResult(
            id="tools.sbom",
            title="SBOM generation tool",
            group="tools",
            status=CheckStatus.WARN,
            cause=f"built-in g8_sbom gate import failed: {type(exc).__name__}",
        )

    lock = deps.tech_lock_loader()
    comp = lock.get("cyclonedx-bom") or lock.get("cyclonedx-py")
    if comp is not None:
        out = ctx.run_tool(["cyclonedx-py", "--version"], 20.0)
        if out.returncode == 127 or "not found" in out.stderr.lower() or out.timed_out:
            return CheckResult(
                id="tools.sbom",
                title="SBOM generation tool",
                group="tools",
                status=CheckStatus.WARN,
                cause="cyclonedx tool missing (optional external tool); sbom gate will be SKIPPED_DEGRADED",
            )

    return CheckResult(
        id="tools.sbom",
        title="SBOM generation tool",
        group="tools",
        status=CheckStatus.OK,
        cause="",
    )


def check_tools_playwright(ctx: DoctorContext, deps: ToolDeps) -> CheckResult:
    """Verify Playwright UI test runner availability."""
    _ = deps
    out = ctx.run_tool(["playwright", "--version"], 20.0)
    if out.returncode == 127:
        out = ctx.run_tool([sys.executable, "-m", "playwright", "--version"], 20.0)

    if out.returncode == 127 or "not found" in out.stderr.lower() or out.timed_out:
        return CheckResult(
            id="tools.playwright",
            title="Playwright UI testing tool",
            group="tools",
            status=CheckStatus.WARN,
            cause="playwright missing; ui gate will be SKIPPED_DEGRADED",
        )

    return CheckResult(
        id="tools.playwright",
        title="Playwright UI testing tool",
        group="tools",
        status=CheckStatus.OK,
        cause="",
    )


def check_tools_mutation(ctx: DoctorContext, deps: ToolDeps) -> CheckResult:
    """Verify AST mutation testing capabilities."""
    try:
        import app.pipeline.mutation  # noqa: F401
    except Exception as exc:
        return CheckResult(
            id="tools.mutation",
            title="AST mutation testing tool",
            group="tools",
            status=CheckStatus.WARN,
            cause=f"mutation tool missing; mutation gate will be SKIPPED_DEGRADED ({type(exc).__name__})",
        )

    lock = deps.tech_lock_loader()
    comp = lock.get("mutmut") or lock.get("cosmic-ray")
    if comp is not None:
        out = ctx.run_tool([comp.id, "--version"], 20.0)
        if out.returncode == 127 or "not found" in out.stderr.lower() or out.timed_out:
            return CheckResult(
                id="tools.mutation",
                title="AST mutation testing tool",
                group="tools",
                status=CheckStatus.WARN,
                cause=f"{comp.id} missing; mutation gate will be SKIPPED_DEGRADED",
            )

    return CheckResult(
        id="tools.mutation",
        title="AST mutation testing tool",
        group="tools",
        status=CheckStatus.OK,
        cause="",
    )


def check_self_dependency_audit(ctx: DoctorContext, deps: ToolDeps) -> CheckResult:
    """Run dependency vulnerability audit via pip-audit (and npm audit if npm_dir provided)."""
    out = ctx.run_tool([sys.executable, "-m", "pip_audit", "--format=json"], 30.0)
    if out.returncode == 127:
        out = ctx.run_tool(["pip-audit", "--format=json"], 30.0)

    if out.timed_out or (out.returncode == 127 and "not found" in out.stderr.lower()):
        return CheckResult(
            id="self.dependency_audit",
            title="Self dependency vulnerability audit",
            group="tools",
            status=CheckStatus.WARN,
            cause="pip-audit tool missing",
        )

    advisory_ids: list[str] = []
    has_high = False
    has_moderate = False

    if out.stdout.strip():
        try:
            audit_json = json.loads(out.stdout)
            deps_list = audit_json.get("dependencies", []) if isinstance(audit_json, dict) else []
            for d in deps_list:
                for v in d.get("vulns", []):
                    vid = str(v.get("id") or "UNKNOWN")
                    advisory_ids.append(vid)
                    sev = str(v.get("severity", "")).upper()
                    if sev in ("HIGH", "CRITICAL"):
                        has_high = True
                    else:
                        has_moderate = True
        except json.JSONDecodeError as exc:
            logger.debug("Failed parsing pip-audit output: %s", exc)

    if deps.npm_dir is not None and deps.npm_dir.is_dir():
        npm_out = ctx.run_tool(["npm", "audit", "--omit=dev", "--json"], 30.0)
        if npm_out.returncode == 127 or "not found" in npm_out.stderr.lower():
            return CheckResult(
                id="self.dependency_audit",
                title="Self dependency vulnerability audit",
                group="tools",
                status=CheckStatus.WARN,
                cause="npm tool missing for dependency audit",
            )
        if npm_out.stdout.strip():
            try:
                npm_json = json.loads(npm_out.stdout)
                vulns_dict = npm_json.get("vulnerabilities", {}) if isinstance(npm_json, dict) else {}
                for vname, vinfo in vulns_dict.items():
                    advisory_ids.append(str(vname))
                    sev = str(vinfo.get("severity", "")).upper()
                    if sev in ("HIGH", "CRITICAL"):
                        has_high = True
                    else:
                        has_moderate = True
            except json.JSONDecodeError as exc:
                logger.debug("Failed parsing npm audit output: %s", exc)

    data: dict[str, object] = {"advisories": advisory_ids[:5]}
    if has_high:
        return CheckResult(
            id="self.dependency_audit",
            title="Self dependency vulnerability audit",
            group="tools",
            status=CheckStatus.FAIL,
            cause=f"high/critical vulnerabilities found: {', '.join(advisory_ids[:5])}",
            data=data,
        )
    if has_moderate or advisory_ids:
        return CheckResult(
            id="self.dependency_audit",
            title="Self dependency vulnerability audit",
            group="tools",
            status=CheckStatus.WARN,
            cause=f"moderate/low vulnerabilities found: {', '.join(advisory_ids[:5])}",
            data=data,
        )

    return CheckResult(
        id="self.dependency_audit",
        title="Self dependency vulnerability audit",
        group="tools",
        status=CheckStatus.OK,
        cause="",
        data=data,
    )


def tool_checks(deps: ToolDeps) -> list[Check]:
    """Return all standard tools diagnostic checks wired with dependencies."""
    return [
        FunctionCheck(
            id="tools.semgrep",
            title="Semgrep SAST tool",
            group="tools",
            quick=False,
            fn=lambda ctx: check_tools_semgrep(ctx, deps),
        ),
        FunctionCheck(
            id="tools.gitleaks",
            title="Gitleaks secrets scanner",
            group="tools",
            quick=False,
            fn=lambda ctx: check_tools_gitleaks(ctx, deps),
        ),
        FunctionCheck(
            id="tools.sca",
            title="SCA vulnerability scanner",
            group="tools",
            quick=False,
            fn=lambda ctx: check_tools_sca(ctx, deps),
        ),
        FunctionCheck(
            id="tools.sbom",
            title="SBOM generation tool",
            group="tools",
            quick=False,
            fn=lambda ctx: check_tools_sbom(ctx, deps),
        ),
        FunctionCheck(
            id="tools.playwright",
            title="Playwright UI testing tool",
            group="tools",
            quick=False,
            fn=lambda ctx: check_tools_playwright(ctx, deps),
        ),
        FunctionCheck(
            id="tools.mutation",
            title="AST mutation testing tool",
            group="tools",
            quick=False,
            fn=lambda ctx: check_tools_mutation(ctx, deps),
        ),
        FunctionCheck(
            id="self.dependency_audit",
            title="Self dependency vulnerability audit",
            group="tools",
            quick=False,
            fn=lambda ctx: check_self_dependency_audit(ctx, deps),
        ),
    ]
