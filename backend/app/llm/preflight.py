"""Preflight verification gates: module invariants, path safety, and ambiguity detection."""

from __future__ import annotations

import fnmatch
import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from app.codemap.provider import CodeGraph
from app.core.enums import GateId, ModuleKind, ModuleStatus, Severity
from app.core.types import Finding, FrozenModel, make_fingerprint
from app.llm.contract_tests import ContractTestSet
from app.llm.plan import ModuleView
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage
from app.memory.context_builder import fence_untrusted
from app.techintel.tech_lock import TechLock


@dataclass(frozen=True, slots=True)
class PreflightReport:
    """Consolidated preflight diagnostics, findings, advisory notes, and checks run."""

    passed: bool
    findings: tuple[Finding, ...]
    advisory_notes: tuple[str, ...]
    checks_run: tuple[str, ...]


def _paths_overlap(p1: str, p2: str) -> bool:
    """Check whether two path globs overlap in repository file space."""
    p1_norm = p1.replace("\\", "/").strip()
    p2_norm = p2.replace("\\", "/").strip()
    if p1_norm == p2_norm or p2_norm in p1_norm or p1_norm in p2_norm:
        return True
    if fnmatch.fnmatch(p1_norm, p2_norm) or fnmatch.fnmatch(p2_norm, p1_norm):
        return True
    p1_clean = p1_norm.rstrip("/*")
    p2_clean = p2_norm.rstrip("/*")
    if p1_clean and p2_clean:
        if p1_clean.startswith(p2_clean + "/") or p2_clean.startswith(p1_clean + "/"):
            return True
        if p1_clean == p2_clean:
            return True
    return False


def _is_repo_path_creatable(path_entry: str, repo: Path) -> bool:
    """Check if the parent directory of path_entry exists or is creatable under repo."""
    try:
        target = repo / path_entry
        parent = target.parent
        if parent.is_dir():
            return True
        resolved_parent = parent.resolve()
        resolved_repo = repo.resolve()
        try:
            resolved_parent.relative_to(resolved_repo)
        except ValueError:
            return False
        curr = parent
        while curr != repo and curr != curr.parent:
            if curr.exists() and not curr.is_dir():
                return False
            curr = curr.parent
        return True
    except Exception:
        return False


def run_preflight(
    *,
    module: ModuleView,
    dependency_statuses: Mapping[str, ModuleStatus],
    graph: CodeGraph | None,
    repo: Path,
    tech_lock: TechLock | None,
    contract_tests: ContractTestSet | None,
    frozen_paths: Collection[str],
    open_arr_count: int,
    prompt_tokens: int,
    budget_tokens: int,
    referenced_names: Collection[str] = (),
) -> PreflightReport:
    """Execute preflight checks in deterministic priority order and produce a PreflightReport."""
    findings: list[Finding] = []
    advisory_notes: list[str] = []
    checks_run: list[str] = []

    # 1. P0_DEPENDENCY_NOT_PASSED
    checks_run.append("P0_DEPENDENCY_NOT_PASSED")
    for dep_id, status in dependency_statuses.items():
        if status != ModuleStatus.PASSED:
            status_val = status.value if hasattr(status, "value") else str(status)
            msg = f"Dependency module {dep_id} has status {status_val}, expected PASSED"
            findings.append(
                Finding(
                    gate=GateId.P0,
                    severity=Severity.HIGH,
                    rule_id="P0_DEPENDENCY_NOT_PASSED",
                    message=msg,
                    fingerprint=make_fingerprint(GateId.P0, "P0_DEPENDENCY_NOT_PASSED", None, msg),
                )
            )

    # 2. P0_PATHS_INVALID
    checks_run.append("P0_PATHS_INVALID")
    if not module.allowed_paths:
        msg = "Module allowed_paths must not be empty"
        findings.append(
            Finding(
                gate=GateId.P0,
                severity=Severity.HIGH,
                rule_id="P0_PATHS_INVALID",
                message=msg,
                fingerprint=make_fingerprint(GateId.P0, "P0_PATHS_INVALID", None, msg),
            )
        )

    for p in module.allowed_paths:
        normalized = p.replace("\\", "/")
        parts = normalized.split("/")
        is_escaping = (
            ".." in parts
            or normalized.startswith("/")
            or bool(re.match(r"^[a-zA-Z]:", p))
        )
        if is_escaping:
            msg = f"Path glob {p!r} escapes repository boundary"
            findings.append(
                Finding(
                    gate=GateId.P0,
                    severity=Severity.HIGH,
                    rule_id="P0_PATHS_INVALID",
                    file=p,
                    message=msg,
                    fingerprint=make_fingerprint(GateId.P0, "P0_PATHS_INVALID", p, msg),
                )
            )

        # Overlapping frozen contract path for non-contract module
        if module.kind != ModuleKind.CONTRACT and str(module.kind).lower() != "contract":
            for fp in frozen_paths:
                if _paths_overlap(p, fp):
                    msg = f"Path glob {p!r} overlaps frozen contract path {fp!r}"
                    findings.append(
                        Finding(
                            gate=GateId.P0,
                            severity=Severity.HIGH,
                            rule_id="P0_PATHS_INVALID",
                            file=p,
                            message=msg,
                            fingerprint=make_fingerprint(GateId.P0, "P0_PATHS_INVALID", p, msg),
                        )
                    )

    # 3. P0_PIN_MISSING
    checks_run.append("P0_PIN_MISSING")
    if module.allowed_dependencies:
        if tech_lock is None:
            msg = "Tech lock is missing while module declares allowed_dependencies"
            findings.append(
                Finding(
                    gate=GateId.P0,
                    severity=Severity.HIGH,
                    rule_id="P0_PIN_MISSING",
                    message=msg,
                    fingerprint=make_fingerprint(GateId.P0, "P0_PIN_MISSING", None, msg),
                )
            )
        else:
            for dep in module.allowed_dependencies:
                if tech_lock.get(dep) is None:
                    msg = f"Dependency {dep!r} is not pinned in the tech lock"
                    findings.append(
                        Finding(
                            gate=GateId.P0,
                            severity=Severity.HIGH,
                            rule_id="P0_PIN_MISSING",
                            message=msg,
                            fingerprint=make_fingerprint(GateId.P0, "P0_PIN_MISSING", None, msg),
                        )
                    )

    # 4. P0_CONTRACT_TESTS_MISSING and P0_CONTRACT_TESTS_FEW
    checks_run.append("P0_CONTRACT_TESTS_MISSING")
    if module.kind != ModuleKind.MAINT and str(module.kind).lower() != "maint":
        if contract_tests is None:
            msg = f"Contract tests are missing for module {module.order_index} ({module.kind})"
            findings.append(
                Finding(
                    gate=GateId.P0,
                    severity=Severity.HIGH,
                    rule_id="P0_CONTRACT_TESTS_MISSING",
                    message=msg,
                    fingerprint=make_fingerprint(
                        GateId.P0,
                        "P0_CONTRACT_TESTS_MISSING",
                        None,
                        msg,
                    ),
                )
            )
        else:
            num_files = len(contract_tests.files)
            threshold = math.ceil(len(module.acceptance_criteria) / 2)
            if num_files < threshold:
                msg = (
                    f"Module has {num_files} contract test files, but requires at least "
                    f"{threshold} (half of {len(module.acceptance_criteria)} acceptance criteria)"
                )
                findings.append(
                    Finding(
                        gate=GateId.P0,
                        severity=Severity.MEDIUM,
                        rule_id="P0_CONTRACT_TESTS_FEW",
                        message=msg,
                        fingerprint=make_fingerprint(
                            GateId.P0,
                            "P0_CONTRACT_TESTS_FEW",
                            None,
                            msg,
                        ),
                    )
                )

    # 5. P0_OPEN_ARR
    checks_run.append("P0_OPEN_ARR")
    if open_arr_count > 0:
        msg = f"Open Architecture Revision Requests present ({open_arr_count})"
        findings.append(
            Finding(
                gate=GateId.P0,
                severity=Severity.HIGH,
                rule_id="P0_OPEN_ARR",
                message=msg,
                fingerprint=make_fingerprint(GateId.P0, "P0_OPEN_ARR", None, msg),
            )
        )

    # 6. P0_PROMPT_TOO_LARGE
    checks_run.append("P0_PROMPT_TOO_LARGE")
    if prompt_tokens > budget_tokens:
        msg = f"Prompt tokens ({prompt_tokens}) exceed budget ({budget_tokens})"
        findings.append(
            Finding(
                gate=GateId.P0,
                severity=Severity.HIGH,
                rule_id="P0_PROMPT_TOO_LARGE",
                message=msg,
                fingerprint=make_fingerprint(GateId.P0, "P0_PROMPT_TOO_LARGE", None, msg),
            )
        )

    # 7. P0_SYMBOL_UNKNOWN
    checks_run.append("P0_SYMBOL_UNKNOWN")
    if graph is None:
        advisory_notes.append("symbol checks skipped: no map")
    else:
        for name in referenced_names:
            matches = graph.find(name)
            if not matches:
                msg = f"Referenced symbol {name!r} not found in code graph"
                findings.append(
                    Finding(
                        gate=GateId.P0,
                        severity=Severity.MEDIUM,
                        rule_id="P0_SYMBOL_UNKNOWN",
                        message=msg,
                        fingerprint=make_fingerprint(GateId.P0, "P0_SYMBOL_UNKNOWN", None, msg),
                    )
                )

    # 8. P0_REPO_PATH_MISSING
    checks_run.append("P0_REPO_PATH_MISSING")
    for path_entry in module.allowed_paths:
        if any(c in path_entry for c in ("*", "?", "[")):
            continue
        if not _is_repo_path_creatable(path_entry, repo):
            msg = f"Path {path_entry!r} parent directory does not exist and is not creatable under repository"
            findings.append(
                Finding(
                    gate=GateId.P0,
                    severity=Severity.MEDIUM,
                    rule_id="P0_REPO_PATH_MISSING",
                    file=path_entry,
                    message=msg,
                    fingerprint=make_fingerprint(GateId.P0, "P0_REPO_PATH_MISSING", path_entry, msg),
                )
            )

    # Deterministic output order by rule_id then message
    sorted_findings = tuple(sorted(findings, key=lambda f: (f.rule_id, f.message)))
    passed = not any(f.severity in (Severity.HIGH, Severity.CRITICAL) for f in sorted_findings)

    return PreflightReport(
        passed=passed,
        findings=sorted_findings,
        advisory_notes=tuple(advisory_notes),
        checks_run=tuple(checks_run),
    )


class Ambiguities(FrozenModel):
    """Schema model for preflight task prompt ambiguity detection."""

    items: list[str] = Field(default_factory=list, max_length=5)

    @field_validator("items")
    @classmethod
    def validate_items(cls, v: list[str]) -> list[str]:
        if len(v) > 5:
            raise ValueError("items cannot exceed 5 entries")
        for idx, item in enumerate(v):
            if len(item) > 200:
                raise ValueError(f"item[{idx}] cannot exceed 200 characters")
        return v


class AmbiguityChecker:
    """Checks task prompts for ambiguities via structured LLM calls."""

    def __init__(
        self,
        router: LLMRouter | None,
        mode: Literal["off", "local", "router"],
    ) -> None:
        self.router = router
        self.mode = mode

    async def check(self, project_id: str, task_prompt: str) -> list[str]:
        """Check task prompt for ambiguities, returning items as advisory notes."""
        if self.mode == "off" or self.router is None:
            return []

        prompt_text = (
            "Analyze the following task prompt for missing specifications, contradictions, or ambiguities.\n"
            "Return up to 5 concise ambiguity items (each at most 200 characters).\n\n"
            f"{fence_untrusted('task-prompt', task_prompt)}\n"
        )
        system_text = (
            "You are a preflight ambiguity detector.\n"
            "Identify underspecified requirements, ambiguities, or contradictions in the provided prompt.\n"
            "Return JSON matching the Ambiguities schema."
        )

        try:
            resp: Ambiguities = await self.router.complete_structured(
                project_id,
                "preflight",
                [
                    LLMMessage(role="system", content=system_text),
                    LLMMessage(role="user", content=prompt_text),
                ],
                Ambiguities,
            )
            return list(resp.items)
        except Exception:
            return []
