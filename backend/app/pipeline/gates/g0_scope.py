"""Gate G0: Scope validation, protected path enforcement, config integrity, and diff size verification."""

from __future__ import annotations

import hashlib
import time
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from app.core.enums import GateId, ModuleKind, Severity
from app.core.types import Finding, make_fingerprint
from app.git.repo import GitRepo
from app.pipeline.gates.base import Gate, GateContext, ModuleView
from app.pipeline.globs import matches_any, normalize_repo_path
from app.pipeline.manifests import DepDiff, diff_manifests, is_manifest
from app.pipeline.report import GateOutcome

__all__ = [
    "ALWAYS_ALLOWED",
    "CONFIG_FILES",
    "CONFIG_TABLES",
    "FROZEN_MESSAGE",
    "ScopeGate",
    "check_config_tampering",
    "check_diff_size",
    "check_frozen_contract",
    "check_scope",
    "dependency_changes",
]

ALWAYS_ALLOWED: Final[tuple[str, ...]] = (".gladron/handoff/**",)

CONFIG_FILES: Final[tuple[str, ...]] = (
    "pytest.ini",
    "tox.ini",
    "conftest.py",
    ".semgrepignore",
    ".gitleaks.toml",
    "vitest.config.*",
    "jest.config.*",
    "tsconfig.json",
    "mypy.ini",
    "ruff.toml",
    ".ruff.toml",
    "setup.cfg",
    ".coveragerc",
)

CONFIG_TABLES: Final[tuple[str, ...]] = (
    "tool.pytest",
    "tool.mypy",
    "tool.ruff",
    "tool.coverage",
    "tool.bandit",
)

FROZEN_MESSAGE: Final[str] = "The contract is frozen. Open an Architecture Revision Request."


def _is_explicit_listing(path: str, allowed_paths: Sequence[str]) -> bool:
    """Return True if path is explicitly named in allowed_paths (exact match, not a glob)."""
    for ap in allowed_paths:
        if "*" in ap or "?" in ap:
            continue
        try:
            if normalize_repo_path(ap) == path:
                return True
        except Exception:
            if ap == path:
                return True
    return False


def check_scope(
    *,
    changed: Sequence[str],
    module: ModuleView,
    protected: Sequence[str],
) -> list[Finding]:
    """Check that changed files stay within module allowed_paths and do not violate protected paths."""
    findings: list[Finding] = []
    is_maint_or_contract = module.kind in (
        ModuleKind.MAINT,
        ModuleKind.CONTRACT,
        "maint",
        "contract",
    )

    for file_str in changed:
        try:
            norm_file = normalize_repo_path(file_str)
        except Exception:
            norm_file = file_str.replace("\\", "/")

        # Check allowed module scope
        in_module_scope = matches_any(norm_file, module.allowed_paths)
        in_always_allowed = matches_any(norm_file, ALWAYS_ALLOWED)

        if not (in_module_scope or in_always_allowed):
            msg = f"File '{norm_file}' is outside allowed_paths for module {module.order_index}"
            findings.append(
                Finding(
                    gate=GateId.G0,
                    rule_id="G0_OUTSIDE_SCOPE",
                    severity=Severity.HIGH,
                    file=norm_file,
                    line=None,
                    message=msg,
                    evidence=f"allowed_paths={module.allowed_paths}",
                    fingerprint=make_fingerprint(GateId.G0, "G0_OUTSIDE_SCOPE", norm_file, msg),
                )
            )

        # Check protected paths (e.g. settings + tests/contract/**)
        if matches_any(norm_file, protected):
            explicit_exemption = (
                is_maint_or_contract
                and _is_explicit_listing(norm_file, module.allowed_paths)
            )
            if not explicit_exemption:
                msg = f"Protected path '{norm_file}' modified without explicit authorization"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        rule_id="G0_PROTECTED_PATH",
                        severity=Severity.CRITICAL,
                        file=norm_file,
                        line=None,
                        message=msg,
                        evidence=f"module_kind={module.kind}, allowed_paths={module.allowed_paths}",
                        fingerprint=make_fingerprint(GateId.G0, "G0_PROTECTED_PATH", norm_file, msg),
                    )
                )

    return findings


def check_frozen_contract(
    *,
    repo: Path,
    frozen: Mapping[str, str],
    changed: Sequence[str],
    module: ModuleView,
) -> list[Finding]:
    """Verify that frozen contract files are not modified; skipped for CONTRACT modules."""
    if module.kind in (ModuleKind.CONTRACT, "contract"):
        return []

    findings: list[Finding] = []
    norm_frozen: dict[str, str] = {}
    for k, v in frozen.items():
        try:
            norm_frozen[normalize_repo_path(k)] = v
        except Exception:
            norm_frozen[k.replace("\\", "/")] = v

    flagged: set[str] = set()

    for file_str in changed:
        try:
            norm_file = normalize_repo_path(file_str)
        except Exception:
            norm_file = file_str.replace("\\", "/")

        if norm_file in norm_frozen:
            flagged.add(norm_file)
            findings.append(
                Finding(
                    gate=GateId.G0,
                    rule_id="G0_FROZEN_CONTRACT",
                    severity=Severity.CRITICAL,
                    file=norm_file,
                    line=None,
                    message=FROZEN_MESSAGE,
                    evidence=f"frozen_sha256={norm_frozen[norm_file]}",
                    fingerprint=make_fingerprint(GateId.G0, "G0_FROZEN_CONTRACT", norm_file, FROZEN_MESSAGE),
                )
            )

    for f_path, expected_hash in norm_frozen.items():
        if f_path not in flagged:
            full_path = repo / f_path
            if full_path.is_file():
                actual_hash = hashlib.sha256(full_path.read_bytes()).hexdigest()
                if actual_hash != expected_hash:
                    flagged.add(f_path)
                    findings.append(
                        Finding(
                            gate=GateId.G0,
                            rule_id="G0_FROZEN_CONTRACT",
                            severity=Severity.CRITICAL,
                            file=f_path,
                            line=None,
                            message=FROZEN_MESSAGE,
                            evidence=f"expected_sha256={expected_hash}, actual_sha256={actual_hash}",
                            fingerprint=make_fingerprint(
                                GateId.G0, "G0_FROZEN_CONTRACT", f_path, FROZEN_MESSAGE
                            ),
                        )
                    )

    return findings


def check_config_tampering(
    *,
    git: GitRepo,
    base: str,
    head: str,
    changed: Sequence[str],
    module: ModuleView,
) -> list[Finding]:
    """Check for configuration tampering on scanner/test configs and pyproject tool tables."""
    findings: list[Finding] = []

    for file_str in changed:
        try:
            norm_file = normalize_repo_path(file_str)
        except Exception:
            norm_file = file_str.replace("\\", "/")

        base_name = Path(norm_file).name

        # Check configuration files by filename
        if matches_any(base_name, CONFIG_FILES) and not _is_explicit_listing(norm_file, module.allowed_paths):
            msg = f"Configuration file '{norm_file}' modified without explicit authorization"
            findings.append(
                    Finding(
                        gate=GateId.G0,
                        rule_id="G0_CONFIG_TAMPER",
                        severity=Severity.HIGH,
                        file=norm_file,
                        line=None,
                        message=msg,
                        evidence=f"allowed_paths={module.allowed_paths}",
                        fingerprint=make_fingerprint(GateId.G0, "G0_CONFIG_TAMPER", norm_file, msg),
                    )
                )

        # Check pyproject.toml table changes
        if base_name.lower() == "pyproject.toml":
            base_content = git.show_file(base, norm_file)
            head_content = git.show_file(head, norm_file)

            base_data: dict[str, object] = {}
            if base_content:
                try:
                    base_data = tomllib.loads(base_content)
                except Exception:
                    base_data = {}

            head_data: dict[str, object] = {}
            if head_content:
                try:
                    head_data = tomllib.loads(head_content)
                except Exception:
                    head_data = {}

            for tbl in CONFIG_TABLES:
                parts = tbl.split(".")
                cur_b: object = base_data
                for p in parts:
                    if isinstance(cur_b, Mapping) and p in cur_b:
                        cur_b = cur_b[p]
                    else:
                        cur_b = None
                        break

                cur_h: object = head_data
                for p in parts:
                    if isinstance(cur_h, Mapping) and p in cur_h:
                        cur_h = cur_h[p]
                    else:
                        cur_h = None
                        break

                if cur_b != cur_h:
                    msg = f"Protected config table '{tbl}' in {norm_file} was modified"
                    findings.append(
                        Finding(
                            gate=GateId.G0,
                            rule_id="G0_CONFIG_TAMPER",
                            severity=Severity.HIGH,
                            file=norm_file,
                            line=None,
                            message=msg,
                            evidence=f"table={tbl}",
                            fingerprint=make_fingerprint(GateId.G0, "G0_CONFIG_TAMPER", norm_file, msg),
                        )
                    )

    return findings


def check_diff_size(
    numstat: Sequence[tuple[str, int, int]],
    *,
    max_files: int = 60,
    max_added: int = 3000,
) -> list[Finding]:
    """Check that total changed files and added lines do not exceed safety limits."""
    findings: list[Finding] = []
    total_files = len(numstat)
    if total_files > max_files:
        msg = f"Diff touched {total_files} files, exceeding limit of {max_files}"
        findings.append(
            Finding(
                gate=GateId.G0,
                rule_id="G0_DIFF_TOO_LARGE",
                severity=Severity.HIGH,
                file=None,
                line=None,
                message=msg,
                evidence=f"total_files={total_files}, max_files={max_files}",
                fingerprint=make_fingerprint(GateId.G0, "G0_DIFF_TOO_LARGE", None, msg),
            )
        )

    total_added = sum(added for _, added, _ in numstat)
    if total_added > max_added:
        msg = f"Diff added {total_added} lines, exceeding limit of {max_added}"
        findings.append(
            Finding(
                gate=GateId.G0,
                rule_id="G0_DIFF_TOO_LARGE",
                severity=Severity.HIGH,
                file=None,
                line=None,
                message=msg,
                evidence=f"total_added={total_added}, max_added={max_added}",
                fingerprint=make_fingerprint(GateId.G0, "G0_DIFF_TOO_LARGE", None, msg),
            )
        )

    return findings


def dependency_changes(
    git: GitRepo,
    base: str,
    head: str,
    changed: Sequence[str],
) -> DepDiff:
    """Read manifest files at both git refs and compute added, changed, and removed dependencies."""
    manifest_paths: list[str] = []
    for f in changed:
        if is_manifest(f):
            try:
                norm = normalize_repo_path(f)
            except Exception:
                norm = f.replace("\\", "/")
            if norm not in manifest_paths:
                manifest_paths.append(norm)

    base_map: dict[str, str | None] = {}
    head_map: dict[str, str | None] = {}
    for p in manifest_paths:
        base_map[p] = git.show_file(base, p)
        head_map[p] = git.show_file(head, p)

    return diff_manifests(base_map, head_map)


class ScopeGate(Gate):
    """Gate G0 implementation verifying scope boundaries, config integrity, and contracts."""

    id: GateId = GateId.G0
    required: bool = True

    def run(self, ctx: GateContext) -> GateOutcome:
        """Run all Gate 0 checks over the attempt commit range."""
        start = time.perf_counter()
        changed = ctx.git.changed_files(ctx.base_ref, ctx.head_sha)
        numstat = ctx.git.numstat(ctx.base_ref, ctx.head_sha)
        protected = getattr(ctx.settings, "protected_paths", ())

        findings: list[Finding] = []
        findings.extend(
            check_scope(
                changed=changed,
                module=ctx.module,
                protected=protected,
            )
        )
        findings.extend(
            check_frozen_contract(
                repo=ctx.worktree,
                frozen=ctx.frozen_files,
                changed=changed,
                module=ctx.module,
            )
        )
        findings.extend(
            check_config_tampering(
                git=ctx.git,
                base=ctx.base_ref,
                head=ctx.head_sha,
                changed=changed,
                module=ctx.module,
            )
        )
        findings.extend(check_diff_size(numstat))

        duration_ms = max(0, int((time.perf_counter() - start) * 1000))
        return GateOutcome.from_findings(
            gate=self.id,
            findings=findings,
            duration_ms=duration_ms,
        )
