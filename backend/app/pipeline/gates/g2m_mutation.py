"""Verification pipeline gate G2M: In-house AST Mutation Testing Gate."""

from __future__ import annotations

import hashlib
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal

from app.codemap.blast_radius import parse_diff_hunks
from app.core.enums import GateId, GateStatus, Severity
from app.core.ids import new_id
from app.core.paths import resolve_within
from app.core.types import Finding, make_fingerprint
from app.pipeline.gates.base import Gate, GateContext, Runner
from app.pipeline.gates.g0_anticheat import is_test_file
from app.pipeline.globs import normalize_repo_path
from app.pipeline.mutation import (
    Mutant,
    changed_lines_from_hunks,
    eligible_for_mutation,
    generate_mutants,
    mutation_score,
)
from app.pipeline.report import GateOutcome

__all__ = [
    "COPY_IGNORE",
    "MutantResult",
    "MutationGate",
    "make_sandbox_copy",
    "run_mutant",
]

COPY_IGNORE: Final[tuple[str, ...]] = (
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "graphify-out",
    ".gladron",
)


def make_sandbox_copy(worktree: Path, dest_root: Path) -> Path:
    """Create a temporary sandbox copy of the worktree ignoring virtualenvs and VCS."""
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_dir = dest_root / new_id()
    shutil.copytree(
        worktree,
        dest_dir,
        ignore=shutil.ignore_patterns(*COPY_IGNORE),
        symlinks=False,
    )
    return dest_dir


@dataclass(frozen=True, slots=True)
class MutantResult:
    """Outcome of testing a single mutant in the sandbox."""

    mutant: Mutant
    outcome: Literal["killed", "survived", "timeout", "error"]
    duration_s: float


def run_mutant(
    *,
    sandbox: Path,
    mutant: Mutant,
    test_cmd: Sequence[str],
    runner: Runner,
    timeout_s: float,
) -> MutantResult:
    """Write mutant to sandbox, run the test command, and restore original content."""
    target_file = resolve_within(mutant.file, [sandbox])
    original_content = target_file.read_text(encoding="utf-8")
    start = time.monotonic()
    outcome: Literal["killed", "survived", "timeout", "error"] = "error"
    try:
        target_file.write_text(mutant.mutated_source, encoding="utf-8")
        res = runner(test_cmd, cwd=sandbox, timeout_s=timeout_s)
        code = (
            res.returncode
            if getattr(res, "returncode", None) is not None
            else getattr(res, "exit_code", None)
        )
        if res.timed_out:
            outcome = "timeout"
        elif code == 0:
            outcome = "survived"
        elif code == 1:
            outcome = "killed"
        else:
            outcome = "error"
    finally:
        target_file.write_text(original_content, encoding="utf-8")

    duration = max(0.0, time.monotonic() - start)
    return MutantResult(mutant=mutant, outcome=outcome, duration_s=duration)


def _hash_worktree_files(root: Path, file_paths: Sequence[str]) -> str:
    """Compute deterministic SHA-256 hash of repository file contents."""
    h = hashlib.sha256()
    for rel_path in sorted(file_paths):
        h.update(rel_path.encode())
        p = root / rel_path
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def _build_test_cmd(ctx: GateContext, sandbox: Path) -> list[str]:
    """Construct a pytest command limited to module test files and contract tests."""
    py_bin = str(ctx.stack.python) if ctx.stack.python else "python"
    test_targets: list[str] = []

    # 1. Module test files from file_to_module
    for f_path, m_id in ctx.file_to_module.items():
        if m_id == ctx.module.id and is_test_file(f_path):
            norm = normalize_repo_path(f_path)
            if (sandbox / norm).exists():
                test_targets.append(norm)

    # 2. Changed test files or allowed_paths matching test files
    if not test_targets:
        for p in ctx.module.allowed_paths:
            if is_test_file(p):
                norm = normalize_repo_path(p)
                if (sandbox / norm).exists():
                    test_targets.append(norm)

    # 3. Contract tests directory
    contract_dir = sandbox / "tests" / "contract"
    if contract_dir.is_dir() or ctx.contract_tests is not None:
        test_targets.append("tests/contract")

    # 4. Fallback search in sandbox if no specific targets identified
    if not test_targets:
        if (sandbox / "tests").is_dir():
            test_targets.append("tests")
        elif (sandbox / "test").is_dir():
            test_targets.append("test")
        else:
            test_targets.extend(entry.name for entry in sandbox.glob("test_*.py"))
            test_targets.extend(entry.name for entry in sandbox.glob("*_test.py"))

    deduped: list[str] = []
    seen: set[str] = set()
    for t in test_targets:
        if t not in seen:
            seen.add(t)
            deduped.append(t)

    return [py_bin, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *deduped]


class MutationGate(Gate):
    """Gate G2M: In-house AST Mutation Testing Gate."""

    id: GateId = GateId.G2M
    required: bool = False

    def __init__(
        self,
        *,
        mode: Literal["off", "warn", "block"] = "warn",
        threshold: float = 0.6,
        budget_s: float = 120.0,
        per_mutant_timeout_s: float = 20.0,
        max_files: int = 8,
        sandbox_root: Path,
        clock: Callable[[], float] = time.monotonic,
        protected: Sequence[str] = (),
    ) -> None:
        self.mode = mode
        self.threshold = threshold
        self.budget_s = budget_s
        self.per_mutant_timeout_s = per_mutant_timeout_s
        self.max_files = max_files
        self.sandbox_root = sandbox_root
        self.clock = clock
        self.protected = tuple(protected)

    def run(self, ctx: GateContext) -> GateOutcome:
        start_time = self.clock()

        # 1. Mode check
        if self.mode == "off":
            return GateOutcome(
                gate=GateId.G2M,
                status=GateStatus.ADVISORY,
                findings=(),
                duration_ms=0,
                output_excerpt="",
                degraded_reason=None,
                data=MappingProxyType({"reason": "skipped: mode off"}),
            )

        # 1. Risk tag check: module must have 'logic' tag
        if "logic" not in ctx.module.risk_tags:
            return GateOutcome(
                gate=GateId.G2M,
                status=GateStatus.ADVISORY,
                findings=(),
                duration_ms=0,
                output_excerpt="",
                degraded_reason=None,
                data=MappingProxyType({"reason": "skipped: module not tagged logic"}),
            )

        # 2. Extract hunks and changed Python files eligible for mutation
        diff_text = ctx.git.diff_text(ctx.base_ref, ctx.head_sha, unified=0)
        hunks = parse_diff_hunks(diff_text)

        candidate_files: list[str] = []
        seen_files: set[str] = set()
        for hunk in hunks:
            try:
                norm = normalize_repo_path(hunk.file)
            except Exception:
                norm = hunk.file.replace("\\", "/")
            if norm not in seen_files:
                seen_files.add(norm)
                if (ctx.worktree / norm).is_file() and eligible_for_mutation(norm, self.protected):
                    candidate_files.append(norm)

        eligible_files = candidate_files[: self.max_files]
        if not eligible_files:
            return GateOutcome(
                gate=GateId.G2M,
                status=GateStatus.ADVISORY,
                findings=(),
                duration_ms=max(0, int((self.clock() - start_time) * 1000)),
                output_excerpt="",
                degraded_reason=None,
                data=MappingProxyType({"reason": "no mutable changes"}),
            )

        before_hash = _hash_worktree_files(ctx.worktree, eligible_files)
        sandbox: Path | None = None
        findings: list[Finding] = []
        status = GateStatus.ADVISORY
        data: dict[str, object] = {}

        try:
            # 3. Make ONE sandbox copy
            sandbox = make_sandbox_copy(ctx.worktree, self.sandbox_root)
            test_cmd = _build_test_cmd(ctx, sandbox)

            # Baseline check: verify unmodified sandbox passes tests
            baseline_res = ctx.run(test_cmd, cwd=sandbox, timeout_s=self.per_mutant_timeout_s)
            base_code = (
                baseline_res.returncode
                if getattr(baseline_res, "returncode", None) is not None
                else getattr(baseline_res, "exit_code", 0)
            )

            if baseline_res.timed_out or base_code != 0:
                combined_output = (baseline_res.stdout + "\n" + baseline_res.stderr).strip()
                finding = Finding(
                    gate=GateId.G2M,
                    rule_id="G2M_BASELINE_FAILED",
                    severity=Severity.MEDIUM,
                    file=None,
                    line=None,
                    message="Module tests failed in the baseline unmodified sandbox",
                    evidence=combined_output[-300:],
                    fingerprint=make_fingerprint(
                        GateId.G2M,
                        "G2M_BASELINE_FAILED",
                        None,
                        "Module tests failed in baseline",
                    ),
                )
                findings.append(finding)
                data["reason"] = "baseline failed"
                data["exit_code"] = base_code
                return GateOutcome(
                    gate=GateId.G2M,
                    status=GateStatus.ADVISORY,
                    findings=tuple(findings),
                    duration_ms=max(0, int((self.clock() - start_time) * 1000)),
                    output_excerpt=combined_output[-1000:],
                    degraded_reason=None,
                    data=MappingProxyType(data),
                )

            # 4. Generate all mutants across eligible files in deterministic order
            all_mutants: list[Mutant] = []
            for rel_file in sorted(eligible_files):
                f_path = sandbox / rel_file
                if not f_path.is_file():
                    continue
                content = f_path.read_text(encoding="utf-8")
                lines = changed_lines_from_hunks(hunks, rel_file)
                mutants = generate_mutants(content, rel_file, lines)
                all_mutants.extend(mutants)

            total_mutants = len(all_mutants)
            if total_mutants == 0:
                data["reason"] = "no mutable changes"
                return GateOutcome(
                    gate=GateId.G2M,
                    status=GateStatus.ADVISORY,
                    findings=(),
                    duration_ms=max(0, int((self.clock() - start_time) * 1000)),
                    output_excerpt="",
                    degraded_reason=None,
                    data=MappingProxyType(data),
                )

            # Run mutants in deterministic order until budget_s is exhausted
            results: list[MutantResult] = []
            not_run: list[Mutant] = []

            for mutant in all_mutants:
                now = self.clock()
                if (now - start_time) >= self.budget_s:
                    not_run.append(mutant)
                    continue

                mut_res = run_mutant(
                    sandbox=sandbox,
                    mutant=mutant,
                    test_cmd=test_cmd,
                    runner=ctx.run,
                    timeout_s=self.per_mutant_timeout_s,
                )
                results.append(mut_res)

            coverage_pct = (
                round((len(results) / total_mutants) * 100.0, 2)
                if total_mutants > 0
                else 100.0
            )
            data["coverage_pct"] = coverage_pct
            data["not_run_count"] = len(not_run)
            data["attempted_count"] = len(results)
            data["total_mutants"] = total_mutants

            # 5. Score via mutation_score (timeouts counted as killed)
            killed_count = sum(1 for r in results if r.outcome == "killed")
            survived_count = sum(1 for r in results if r.outcome == "survived")
            timeout_count = sum(1 for r in results if r.outcome == "timeout")
            error_count = sum(1 for r in results if r.outcome == "error")

            score = mutation_score(
                killed=killed_count,
                survived=survived_count,
                timed_out=timeout_count,
            )

            data["mutation_score"] = score
            data["threshold"] = self.threshold
            data["killed_count"] = killed_count
            data["survived_count"] = survived_count
            data["timeout_count"] = timeout_count
            data["error_count"] = error_count

            # Each SURVIVED mutant produces a Finding (at most 10 in findings, all in data)
            survived_results = [r for r in results if r.outcome == "survived"]
            data["survived_mutants"] = [r.mutant.mutant_id for r in survived_results]

            for sr in survived_results[:10]:
                m = sr.mutant
                msg = f"The tests did not fail when {m.description} at {m.file}:{m.line}"
                findings.append(
                    Finding(
                        gate=GateId.G2M,
                        rule_id="G2M_SURVIVING_MUTANT",
                        severity=Severity.MEDIUM,
                        file=m.file,
                        line=m.line,
                        message=msg,
                        evidence=f"mutant {m.mutant_id}",
                        fingerprint=make_fingerprint(
                            GateId.G2M,
                            "G2M_SURVIVING_MUTANT",
                            m.file,
                            f"mutant {m.mutant_id}",
                        ),
                    )
                )

            # Score below threshold finding
            if score < self.threshold:
                sev = Severity.HIGH if self.mode == "block" else Severity.MEDIUM
                low_msg = (
                    f"Mutation score {score:.2f} is below threshold {self.threshold:.2f} "
                    f"({killed_count} killed, {survived_count} survived, "
                    f"{timeout_count} timeout, {error_count} error)"
                )
                findings.append(
                    Finding(
                        gate=GateId.G2M,
                        rule_id="G2M_LOW_SCORE",
                        severity=sev,
                        file=None,
                        line=None,
                        message=low_msg,
                        evidence=f"score={score:.4f}, threshold={self.threshold:.4f}",
                        fingerprint=make_fingerprint(GateId.G2M, "G2M_LOW_SCORE", None, low_msg),
                    )
                )

            # 6. Status determination
            if self.mode == "block" and score < self.threshold:
                status = GateStatus.FAILED
            elif survived_count == 0 and score >= self.threshold:
                status = GateStatus.PASSED
            else:
                status = GateStatus.ADVISORY

        finally:
            # 7. Remove sandbox and assert worktree integrity
            if sandbox is not None and sandbox.exists():
                shutil.rmtree(sandbox, ignore_errors=True)

            after_hash = _hash_worktree_files(ctx.worktree, eligible_files)
            if before_hash != after_hash:
                findings.append(
                    Finding(
                        gate=GateId.G2M,
                        rule_id="G2M_WORKTREE_MODIFIED",
                        severity=Severity.CRITICAL,
                        file=None,
                        line=None,
                        message="Worktree files were modified during mutation testing",
                        evidence=f"before={before_hash}, after={after_hash}",
                        fingerprint=make_fingerprint(
                            GateId.G2M,
                            "G2M_WORKTREE_MODIFIED",
                            None,
                            "Worktree modified",
                        ),
                    )
                )
                status = GateStatus.FAILED

        duration_ms = max(0, int((self.clock() - start_time) * 1000))
        return GateOutcome(
            gate=GateId.G2M,
            status=status,
            findings=tuple(findings),
            duration_ms=duration_ms,
            output_excerpt="",
            degraded_reason=None,
            data=MappingProxyType(data),
        )
