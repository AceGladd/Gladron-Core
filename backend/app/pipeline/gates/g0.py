"""Gate G0 PolicyGate: scope, anticheat, stubs, architecture, dependencies, and hook integrity."""

from __future__ import annotations

import contextlib
import dataclasses
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal

import tree_sitter

from app.codemap.fitness import (
    ArchitectureRules,
    load_architecture,
    merge_adr_enforce,
    run_fitness,
)
from app.core.enums import GateId, Severity
from app.core.types import Finding, make_fingerprint
from app.git.hooks import HookStatus, hook_status
from app.git.repo import GitRepo
from app.memory.adr import EnforceRules
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.gates.g0_anticheat import check_anticheat, is_test_file
from app.pipeline.gates.g0_scope import (
    check_config_tampering,
    check_diff_size,
    check_frozen_contract,
    check_scope,
    dependency_changes,
)
from app.pipeline.globs import matches_any
from app.pipeline.report import GateOutcome
from app.pipeline.stubs import SUFFIX_LANG, scan_source_for_stubs

__all__ = [
    "PolicyGate",
]


def _default_architecture_rules() -> ArchitectureRules:
    """Fallback architecture rules with standard defaults and empty layers."""
    return ArchitectureRules(
        layers=(),
        forbidden_import_patterns=("subprocess", "os.system", "pickle", "marshal"),
        forbidden_import_allowed_in=(),
        forbid_cycles=False,
        credential_types=frozenset({"SecretVault"}),
        credential_name_patterns=("api_key", "secret", "token", "password"),
        sinks=frozenset({"logging", "logger", "print"}),
    )


def _is_exact_pin(spec: str, ecosystem: str) -> bool:
    """Check if dependency specification represents an exact version pin."""
    s = spec.strip()
    if not s:
        return False
    if s.startswith("==") or s.startswith("==="):
        return True
    if ecosystem == "npm" and not any(op in s for op in ("^", "~", ">", "<", "*", "x", " ")):
        return bool(re.match(r"^\d", s))
    return False


def _pin_from_spec(spec: str) -> str:
    """Extract raw version string from an exact pin specifier."""
    return spec.lstrip("=").strip()


def _batch_show_files(git: GitRepo, ref: str, paths: Sequence[str]) -> dict[str, str]:
    """Batch retrieve file contents from git ref using a single cat-file process."""
    if not paths:
        return {}
    clean_paths = [p.replace("\\", "/") for p in paths]
    input_text = "".join(f"{ref}:{p}\n" for p in clean_paths)
    try:
        res = git.run("cat-file", "--batch", input_text=input_text, check=False)
        if res.returncode != 0:
            fallback: dict[str, str] = {}
            for p in clean_paths:
                c = git.show_file(ref, p)
                if c is not None:
                    fallback[p] = c
            return fallback
    except Exception:
        fallback = {}
        for p in clean_paths:
            c = git.show_file(ref, p)
            if c is not None:
                fallback[p] = c
        return fallback

    out = res.stdout
    results: dict[str, str] = {}
    idx = 0
    for p in clean_paths:
        newline_idx = out.find("\n", idx)
        if newline_idx == -1:
            break
        header = out[idx:newline_idx]
        idx = newline_idx + 1
        if " missing" in header:
            continue
        parts = header.split()
        if len(parts) >= 3 and parts[1] == "blob":
            try:
                size = int(parts[2])
            except ValueError:
                continue
            content = out[idx : idx + size]
            idx += size
            if idx < len(out) and out[idx] == "\n":
                idx += 1
            results[p] = content
    return results


class PolicyGate(Gate):
    """Gate 0 policy gate enforcing scope, anticheat, stubs, architecture, deps, and hooks."""

    id: GateId = GateId.G0
    required: bool = True

    def __init__(
        self,
        *,
        adr_rules: Callable[[str], EnforceRules],
        architecture: ArchitectureRules | None = None,
        parsers: Mapping[str, tree_sitter.Parser] | None = None,
        hook_checker: Callable[[GitRepo], list[HookStatus]] | None = None,
        stub_scope: Literal["changed", "owned"] = "changed",
    ) -> None:
        self.adr_rules = adr_rules
        self.architecture = architecture
        self.parsers = parsers
        self.hook_checker = hook_checker
        self.stub_scope = stub_scope

    def run(self, ctx: GateContext) -> GateOutcome:
        """Run all Gate G0 policy checks against the attempt commit range."""
        start = time.perf_counter()
        changed = ctx.git.changed_files(ctx.base_ref, ctx.head_sha)
        numstat = ctx.git.numstat(ctx.base_ref, ctx.head_sha)
        name_status = ctx.git.name_status(ctx.base_ref, ctx.head_sha)

        raw_protected = getattr(ctx.settings, "protected_paths", ())
        protected: Sequence[str] = (
            raw_protected if isinstance(raw_protected, (list, tuple)) else ()
        )

        findings: list[Finding] = []

        # (1) Scope, frozen contract, config tampering, diff size from g0_scope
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

        # (2) Anticheat detection
        findings.extend(
            check_anticheat(
                git=ctx.git,
                base=ctx.base_ref,
                head=ctx.head_sha,
                name_status=name_status,
                parsers=self.parsers,
            )
        )

        # (3) Stubs scanning
        owned_files = sorted([f for f, m in ctx.file_to_module.items() if m == ctx.module.id])
        candidate_paths: set[str] = set()

        if self.stub_scope == "owned" and owned_files:
            for path in owned_files:
                candidate_paths.add(path)
            for path in changed:
                if is_test_file(path):
                    candidate_paths.add(path)
        else:
            for path in changed:
                if (
                    is_test_file(path)
                    or not ctx.module.allowed_paths
                    or matches_any(path, ctx.module.allowed_paths)
                ):
                    candidate_paths.add(path)

        # Batch retrieve HEAD contents for candidate paths and changed files
        files_to_read = sorted(candidate_paths | set(changed))
        head_contents = _batch_show_files(ctx.git, ctx.head_sha, files_to_read)

        for path in sorted(candidate_paths):
            ext = Path(path).suffix.lower()
            if ext in SUFFIX_LANG:
                content = head_contents.get(path)
                if content is not None:
                    findings.extend(scan_source_for_stubs(content, path))

        # (4) Architecture fitness
        arch_file = ctx.worktree / "architecture.toml"
        if arch_file.is_file():
            arch = load_architecture(arch_file)
        elif self.architecture is not None:
            arch = self.architecture
        else:
            arch = _default_architecture_rules()

        adr = self.adr_rules(ctx.project_id)
        merged_arch = merge_adr_enforce(arch, adr)

        sources: dict[str, str] = {
            path: head_contents[path] for path in changed if path in head_contents
        }

        findings.extend(
            run_fitness(
                graph=ctx.graph,
                sources=sources,
                rules=merged_arch,
                changed_files=changed,
            )
        )

        # (5) Dependencies verification
        diff = dependency_changes(ctx.git, ctx.base_ref, ctx.head_sha, changed)
        forbidden_deps = {name.lower().replace("_", "-") for name in adr.forbidden_dependencies}
        allowed_norm = {d.lower().replace("_", "-") for d in ctx.allowed_dependencies}

        for dep in diff.added:
            norm_name = dep.name.lower().replace("_", "-")
            if norm_name in forbidden_deps:
                msg = f"Dependency '{dep.name}' is forbidden by ADR"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.CRITICAL,
                        rule_id="G0_FORBIDDEN_DEPENDENCY",
                        file=dep.file,
                        line=None,
                        message=msg,
                        evidence=f"ADR forbids: {sorted(adr.forbidden_dependencies)}",
                        fingerprint=make_fingerprint(
                            GateId.G0, "G0_FORBIDDEN_DEPENDENCY", dep.file, msg
                        ),
                    )
                )
            else:
                is_allowed = norm_name in allowed_norm
                pin = (
                    ctx.tech_lock.pinned_version(dep.name)
                    if ctx.tech_lock is not None
                    else None
                )
                if not is_allowed and pin is None:
                    msg = (
                        f"Dependency '{dep.name}' is not approved. "
                        "Use gladron_propose_dependency to request approval."
                    )
                    findings.append(
                        Finding(
                            gate=GateId.G0,
                            severity=Severity.HIGH,
                            rule_id="G0_UNAPPROVED_DEPENDENCY",
                            file=dep.file,
                            line=None,
                            message=msg,
                            evidence=dep.spec,
                            fingerprint=make_fingerprint(
                                GateId.G0, "G0_UNAPPROVED_DEPENDENCY", dep.file, msg
                            ),
                        )
                    )
                elif pin is not None and _is_exact_pin(dep.spec, dep.ecosystem):
                    if _pin_from_spec(dep.spec) != _pin_from_spec(pin):
                        msg = (
                            f"Dependency '{dep.name}' pin '{dep.spec}' "
                            f"does not match lock pin '{pin}'"
                        )
                        findings.append(
                            Finding(
                                gate=GateId.G0,
                                severity=Severity.HIGH,
                                rule_id="G0_PIN_MISMATCH",
                                file=dep.file,
                                line=None,
                                message=msg,
                                evidence=f"manifest: {dep.spec}, lock: {pin}",
                                fingerprint=make_fingerprint(
                                    GateId.G0, "G0_PIN_MISMATCH", dep.file, msg
                                ),
                            )
                        )

        for _old_dep, new_dep in diff.changed:
            norm_name = new_dep.name.lower().replace("_", "-")
            if norm_name in forbidden_deps:
                msg = f"Dependency '{new_dep.name}' is forbidden by ADR"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.CRITICAL,
                        rule_id="G0_FORBIDDEN_DEPENDENCY",
                        file=new_dep.file,
                        line=None,
                        message=msg,
                        evidence=f"ADR forbids: {sorted(adr.forbidden_dependencies)}",
                        fingerprint=make_fingerprint(
                            GateId.G0, "G0_FORBIDDEN_DEPENDENCY", new_dep.file, msg
                        ),
                    )
                )
            else:
                is_allowed = norm_name in allowed_norm
                pin = (
                    ctx.tech_lock.pinned_version(new_dep.name)
                    if ctx.tech_lock is not None
                    else None
                )
                if not is_allowed and pin is None:
                    msg = (
                        f"Dependency '{new_dep.name}' is not approved. "
                        "Use gladron_propose_dependency to request approval."
                    )
                    findings.append(
                        Finding(
                            gate=GateId.G0,
                            severity=Severity.HIGH,
                            rule_id="G0_UNAPPROVED_DEPENDENCY",
                            file=new_dep.file,
                            line=None,
                            message=msg,
                            evidence=new_dep.spec,
                            fingerprint=make_fingerprint(
                                GateId.G0, "G0_UNAPPROVED_DEPENDENCY", new_dep.file, msg
                            ),
                        )
                    )
                elif pin is not None and _is_exact_pin(new_dep.spec, new_dep.ecosystem):
                    if _pin_from_spec(new_dep.spec) != _pin_from_spec(pin):
                        msg = (
                            f"Dependency '{new_dep.name}' pin '{new_dep.spec}' "
                            f"does not match lock pin '{pin}'"
                        )
                        findings.append(
                            Finding(
                                gate=GateId.G0,
                                severity=Severity.HIGH,
                                rule_id="G0_PIN_MISMATCH",
                                file=new_dep.file,
                                line=None,
                                message=msg,
                                evidence=f"manifest: {new_dep.spec}, lock: {pin}",
                                fingerprint=make_fingerprint(
                                    GateId.G0, "G0_PIN_MISMATCH", new_dep.file, msg
                                ),
                            )
                        )

        # (6) Hook integrity verification
        checker = self.hook_checker if self.hook_checker is not None else hook_status
        statuses = checker(ctx.git)
        for s in statuses:
            if not s.installed or not s.managed:
                msg = f"Required git hook '{s.name}' is tampered or not installed/managed"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.CRITICAL,
                        rule_id="G0_HOOK_TAMPER",
                        file=None,
                        line=None,
                        message=msg,
                        evidence=f"installed={s.installed}, managed={s.managed}",
                        fingerprint=make_fingerprint(GateId.G0, "G0_HOOK_TAMPER", None, msg),
                    )
                )

        core_hooks_tampered = False
        with contextlib.suppress(Exception):
            res = ctx.git.run("config", "--local", "--get", "core.hooksPath", check=False)
            if res.returncode == 0 and res.stdout.strip():
                core_hooks_tampered = True
                msg = f"core.hooksPath is set in repo config: {res.stdout.strip()}"
                findings.append(
                    Finding(
                        gate=GateId.G0,
                        severity=Severity.CRITICAL,
                        rule_id="G0_HOOK_TAMPER",
                        file=None,
                        line=None,
                        message=msg,
                        evidence=res.stdout.strip(),
                        fingerprint=make_fingerprint(GateId.G0, "G0_HOOK_TAMPER", None, msg),
                    )
                )

        if not core_hooks_tampered:
            cfg_file = ctx.git.git_common_dir() / "config"
            if cfg_file.is_file():
                cfg_text = cfg_file.read_text(encoding="utf-8", errors="replace")
                if re.search(r"^\s*hookspath\s*=", cfg_text, re.IGNORECASE | re.MULTILINE):
                    msg = "core.hooksPath is set in git config file"
                    findings.append(
                        Finding(
                            gate=GateId.G0,
                            severity=Severity.CRITICAL,
                            rule_id="G0_HOOK_TAMPER",
                            file=None,
                            line=None,
                            message=msg,
                            evidence="config file contains hooksPath",
                            fingerprint=make_fingerprint(
                                GateId.G0, "G0_HOOK_TAMPER", None, msg
                            ),
                        )
                    )

        # (7) GateOutcome packaging
        data: dict[str, object] = {
            "changed_files": list(changed),
            "dependency_diff": dataclasses.asdict(diff),
            "owned_files": owned_files,
        }
        duration_ms = max(0, int((time.perf_counter() - start) * 1000))
        return GateOutcome.from_findings(
            gate=self.id,
            findings=findings,
            duration_ms=duration_ms,
            data=data,
        )
