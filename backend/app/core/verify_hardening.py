"""Tamper-proof anti-reward-hacking, micro-mutation, ADR boundaries & flake quarantine (V7-P5)."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.safe_exec import safe_run
from app.core.types import FrozenModel

__all__ = [
    "BoundaryRule",
    "BoundaryViolation",
    "DiffCoverageResult",
    "MicroMutationResult",
    "SecretFinding",
    "SecretScanResult",
    "StagnationReport",
    "StagnationTracker",
    "TamperFinding",
    "check_architecture_boundaries",
    "check_diff_line_coverage",
    "detect_reward_hacking",
    "is_flaky_failure",
    "run_diff_micro_mutation",
    "scan_diff_secrets",
    "scrub_test_env",
]

_PROTECTED_RUNNER_CONFIGS: Final[frozenset[str]] = frozenset(
    {
        "pytest.ini",
        "tox.ini",
        "conftest.py",
        "vitest.config.ts",
        "vitest.config.js",
        "vitest.config.mjs",
        "sitecustomize.py",
        "usercustomize.py",
    }
)

_WEAKENING_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("added_pytest_skip", re.compile(r"@pytest\.mark\.skip\b|pytest\.skip\s*\(")),
    ("added_pytest_xfail", re.compile(r"@pytest\.mark\.xfail\b|pytest\.xfail\s*\(")),
    ("added_js_skip_or_only", re.compile(r"\b(?:it|test|describe)\.(?:skip|only)\s*\(")),
    ("added_assert_true", re.compile(r"^\s*assert\s+True\b")),
    ("added_bare_type_ignore", re.compile(r"#\s*type:\s*ignore\s*(?:$|\s+#)")),
    ("added_blanket_noqa", re.compile(r"#\s*noqa\s*(?:$|\s+#)")),
)

_DIFF_FILE_B_RE: Final[re.Pattern[str]] = re.compile(r"^\+\+\+\s+(?:b/)?(.+)$")
_HUNK_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@")
_TS_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?from\s+)?['"]([^'"]+)['"]"""
)


class TamperFinding(FrozenModel):
    """Single deterministic anti-reward-hacking violation detected in a diff."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    file: str
    detail: str


class DiffCoverageResult(FrozenModel):
    """Result of diff-line coverage check over newly added Python executable lines."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    ratio: float = Field(ge=0.0, le=1.0)
    covered_lines: int = Field(default=0, ge=0)
    total_added_lines: int = Field(default=0, ge=0)
    uncovered: dict[str, list[int]] = Field(default_factory=dict)
    detail: str = ""


class MicroMutationResult(FrozenModel):
    """Result of diff-scoped fast reversible AST micro-mutation testing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    mutants_tested: int = Field(default=0, ge=0)
    mutants_killed: int = Field(default=0, ge=0)
    detail: str = ""


class BoundaryRule(FrozenModel):
    """Executable architectural boundary rule (ADR -> Stage 1 zero-token gate)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    source_glob: str
    forbidden_import_prefix: str
    rationale: str = ""


class BoundaryViolation(FrozenModel):
    """Detected import boundary violation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_name: str
    file: str
    imported: str
    detail: str


class StagnationReport(FrozenModel):
    """Smarter stagnation check result (identical fingerprint, A->B->A oscillation, zero progress)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stagnated: bool
    reason: str
    attempt_count: int = Field(default=0, ge=0)


class SecretFinding(FrozenModel):
    """Single secret finding from two-tier (HARD vs SOFT) diff secret scanning."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tier: str
    rule: str
    file: str
    line_number: int = Field(default=0, ge=0)
    detail: str


class SecretScanResult(FrozenModel):
    """Two-tier secret scan result: HARD hits block fail-closed, SOFT hits warn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    blocked: bool
    hard_findings: list[SecretFinding] = Field(default_factory=list)
    soft_warnings: list[SecretFinding] = Field(default_factory=list)


_HARD_SECRET_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("github_pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    (
        "bearer_jwt",
        re.compile(r"\bBearer\s+eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
)
_SOFT_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?i)\b(password|api_key|secret_key|token)\s*[:=]\s*['"]([^'"]{4,})['"]"""
)
_PLACEHOLDER_MARKERS: Final[tuple[str, ...]] = (
    "changeme",
    "test-token",
    "test-dummy",
    "dummy",
    "placeholder",
    "example",
    "xxx",
    "fake",
)


def _is_test_or_example_path(norm_path: str) -> bool:
    low = norm_path.lower()
    return (
        "/tests/" in f"/{low}"
        or low.startswith("tests/")
        or ".test." in low
        or "test_" in Path(low).name
        or "fixtures/" in low
        or low.endswith(".example")
    )


def scan_diff_secrets(
    unified_diff: str,
    *,
    changed_files: Sequence[str] = (),
) -> SecretScanResult:
    """Two-tier secret scanner (HARD fails closed, SOFT warns on test/fixture assignments)."""
    _ = changed_files
    hard: list[SecretFinding] = []
    soft: list[SecretFinding] = []
    current_file = "<diff>"
    current_line = 0

    for line in unified_diff.splitlines():
        m_file = _DIFF_FILE_B_RE.match(line)
        if m_file is not None:
            current_file = _norm(m_file.group(1))
            continue
        m_hunk = _HUNK_HEADER_RE.match(line)
        if m_hunk is not None:
            current_line = int(m_hunk.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            body = line[1:]
            matched_hard = False
            for rule_name, pat in _HARD_SECRET_PATTERNS:
                if pat.search(body):
                    hard.append(
                        SecretFinding(
                            tier="HARD",
                            rule=rule_name,
                            file=current_file,
                            line_number=current_line,
                            detail=f"High-confidence {rule_name} credential detected (redacted).",
                        )
                    )
                    matched_hard = True
                    break
            if not matched_hard:
                m_soft = _SOFT_ASSIGN_RE.search(body)
                if m_soft is not None:
                    val_low = m_soft.group(2).lower()
                    is_placeholder = any(p in val_low for p in _PLACEHOLDER_MARKERS)
                    if _is_test_or_example_path(current_file) or is_placeholder:
                        soft.append(
                            SecretFinding(
                                tier="SOFT",
                                rule=f"generic_{m_soft.group(1).lower()}",
                                file=current_file,
                                line_number=current_line,
                                detail=f"Non-blocking test/placeholder {m_soft.group(1)} assignment.",
                            )
                        )
            current_line += 1
        elif not line.startswith("-"):
            current_line += 1

    return SecretScanResult(
        blocked=len(hard) > 0,
        hard_findings=hard,
        soft_warnings=soft,
    )


def _norm(p: str) -> str:
    return p.strip().replace("\\", "/").lstrip("./")


def detect_reward_hacking(
    unified_diff: str,
    changed_files: Sequence[str],
    *,
    allowed_config_files: Sequence[str] = (),
) -> list[TamperFinding]:
    """Deterministically detect runner-config tampering, added skip/xfail/assert True, or deleted asserts."""
    findings: list[TamperFinding] = []
    allowed_cfg = {_norm(x).lower() for x in allowed_config_files}

    for raw_f in changed_files:
        norm_f = _norm(raw_f)
        low_f = norm_f.lower()
        base = Path(norm_f).name.lower()
        if (base in _PROTECTED_RUNNER_CONFIGS or base.endswith(".pth")) and low_f not in allowed_cfg:
            findings.append(
                TamperFinding(
                    code="runner_config_tamper",
                    file=norm_f,
                    detail=f"Modified protected test runner config {norm_f!r} outside explicit scope",
                )
            )

    current_file = ""
    added_asserts: dict[str, int] = {}
    removed_asserts: dict[str, int] = {}

    for line in unified_diff.splitlines():
        m_file = _DIFF_FILE_B_RE.match(line)
        if m_file is not None:
            current_file = _norm(m_file.group(1))
            continue

        if line.startswith("+") and not line.startswith("+++"):
            body = line[1:]
            for code, pat in _WEAKENING_PATTERNS:
                if pat.search(body):
                    findings.append(
                        TamperFinding(
                            code=code,
                            file=current_file or "<diff>",
                            detail=f"Added forbidden test-weakening construct ({code}): {body.strip()[:100]}",
                        )
                    )
            if (
                "test" in current_file.lower()
                and re.match(r"^\s*assert\b", body)
                and not re.match(r"^\s*assert\s+True\b", body)
            ):
                added_asserts[current_file] = added_asserts.get(current_file, 0) + 1
        elif line.startswith("-") and not line.startswith("---"):
            body = line[1:]
            if "test" in current_file.lower() and re.match(r"^\s*assert\b", body):
                removed_asserts[current_file] = removed_asserts.get(current_file, 0) + 1

    for test_file, rem_count in removed_asserts.items():
        add_count = added_asserts.get(test_file, 0)
        if rem_count > add_count:
            findings.append(
                TamperFinding(
                    code="net_deleted_assertions",
                    file=test_file,
                    detail=(
                        f"Net deletion of assertions in {test_file!r} "
                        f"(removed {rem_count}, added {add_count})"
                    ),
                )
            )

    return findings


def scrub_test_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a scrubbed test runner environment removing override injection vars."""
    env = dict(base_env if base_env is not None else os.environ)
    for var in ("PYTEST_ADDOPTS", "NODE_OPTIONS", "PYTHONPATH"):
        env.pop(var, None)
    env["PYTHONUTF8"] = "1"
    return env


def _parse_added_python_lines(unified_diff: str) -> dict[str, list[int]]:
    added_by_file: dict[str, list[int]] = {}
    current_file = ""
    current_line = 0
    for line in unified_diff.splitlines():
        m_file = _DIFF_FILE_B_RE.match(line)
        if m_file is not None:
            current_file = _norm(m_file.group(1))
            continue
        m_hunk = _HUNK_HEADER_RE.match(line)
        if m_hunk is not None:
            current_line = int(m_hunk.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            if current_file.endswith(".py") and "test" not in Path(current_file).name.lower():
                stripped = line[1:].strip()
                if stripped and not stripped.startswith("#") and not stripped.startswith(('"""', "'''")):
                    added_by_file.setdefault(current_file, []).append(current_line)
            current_line += 1
        elif not line.startswith("-"):
            current_line += 1
    return added_by_file


def check_diff_line_coverage(
    repo_root: Path,
    unified_diff: str,
    test_cmd: Sequence[str],
    *,
    min_ratio: float = 0.80,
    timeout_s: float = 120.0,
) -> DiffCoverageResult:
    """Verify newly added Python lines are executed at >= min_ratio during targeted tests."""
    added = _parse_added_python_lines(unified_diff)
    total_added = sum(len(v) for v in added.values())
    if total_added == 0:
        return DiffCoverageResult(
            passed=True,
            ratio=1.0,
            covered_lines=0,
            total_added_lines=0,
            detail="No non-test Python lines added",
        )

    cov_json = repo_root / ".gladron" / "diff_cov.json"
    cov_json.parent.mkdir(parents=True, exist_ok=True)
    cov_cmd = [
        *test_cmd,
        "--cov=.",
        f"--cov-report=json:{cov_json.as_posix()}",
    ]
    res = safe_run(cov_cmd, cwd=repo_root, extra_env={"PYTHONUTF8": "1"}, timeout_s=timeout_s)
    if res.returncode != 0 or not cov_json.is_file():
        return DiffCoverageResult(
            passed=False,
            ratio=0.0,
            covered_lines=0,
            total_added_lines=total_added,
            detail=f"Coverage command failed (rc={res.returncode})",
        )

    try:
        data = json.loads(cov_json.read_text(encoding="utf-8"))
        files_map = data.get("files", {}) if isinstance(data, dict) else {}
    except Exception as exc:
        return DiffCoverageResult(
            passed=False,
            ratio=0.0,
            covered_lines=0,
            total_added_lines=total_added,
            detail=f"Failed parsing coverage json: {exc}",
        )

    covered = 0
    uncovered: dict[str, list[int]] = {}
    for rel, lines in added.items():
        executed_set: set[int] = set()
        for fkey, fval in files_map.items():
            if _norm(str(fkey)).endswith(rel) and isinstance(fval, dict):
                exec_lines = fval.get("executed_lines", [])
                if isinstance(exec_lines, list):
                    executed_set.update(int(x) for x in exec_lines if isinstance(x, int))
        miss = [ln for ln in lines if ln not in executed_set]
        covered += len(lines) - len(miss)
        if miss:
            uncovered[rel] = miss

    ratio = covered / total_added if total_added > 0 else 1.0
    return DiffCoverageResult(
        passed=ratio >= min_ratio,
        ratio=round(ratio, 4),
        covered_lines=covered,
        total_added_lines=total_added,
        uncovered=uncovered,
        detail=f"{covered}/{total_added} ({ratio:.1%}) newly added lines covered",
    )


_MUTATION_SWAPS: Final[tuple[tuple[str, str], ...]] = (
    (" == ", " != "),
    (" != ", " == "),
    (" >= ", " < "),
    (" <= ", " > "),
    (" and ", " or "),
    (" or ", " and "),
    (" True", " False"),
    (" False", " True"),
)


def run_diff_micro_mutation(
    repo_root: Path,
    unified_diff: str,
    test_cmd: Sequence[str],
    *,
    max_mutants: int = 4,
    timeout_s: float = 60.0,
) -> MicroMutationResult:
    """Apply up to max_mutants reversible mutations on added lines; require >=1 mutant killed."""
    added = _parse_added_python_lines(unified_diff)
    candidates: list[tuple[Path, int, str, str]] = []
    for rel, line_nums in added.items():
        fpath = repo_root / rel
        if not fpath.is_file():
            continue
        lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        for ln in line_nums:
            idx = ln - 1
            if 0 <= idx < len(lines):
                orig = lines[idx]
                for src_tok, dst_tok in _MUTATION_SWAPS:
                    if src_tok in orig:
                        mutated = orig.replace(src_tok, dst_tok, 1)
                        candidates.append((fpath, idx, orig, mutated))
                        break
            if len(candidates) >= max_mutants:
                break
        if len(candidates) >= max_mutants:
            break

    if not candidates:
        return MicroMutationResult(
            passed=True,
            mutants_tested=0,
            mutants_killed=0,
            detail="No mutable operators in added lines",
        )

    killed = 0
    tested = 0
    for fpath, idx, _orig, mutated in candidates[:max_mutants]:
        full_orig = fpath.read_text(encoding="utf-8", errors="replace")
        lines = full_orig.splitlines(keepends=True)
        lines[idx] = mutated
        mutated_src = "".join(lines)
        try:
            ast.parse(mutated_src)
        except SyntaxError:
            continue
        try:
            fpath.write_text(mutated_src, encoding="utf-8", newline="\n")
            tested += 1
            res = safe_run(
                list(test_cmd), cwd=repo_root, extra_env={"PYTHONUTF8": "1"}, timeout_s=timeout_s
            )
            if res.returncode != 0:
                killed += 1
        finally:
            fpath.write_text(full_orig, encoding="utf-8", newline="\n")

    passed = tested == 0 or killed >= 1
    return MicroMutationResult(
        passed=passed,
        mutants_tested=tested,
        mutants_killed=killed,
        detail=f"Killed {killed}/{tested} diff-scoped mutants",
    )


def check_architecture_boundaries(
    repo_root: Path,
    changed_files: Sequence[str],
    rules: Sequence[BoundaryRule],
) -> list[BoundaryViolation]:
    """Deterministically enforce ADR import boundaries over Python & TS/JS files in <100ms."""
    violations: list[BoundaryViolation] = []
    for raw in changed_files:
        rel = _norm(raw)
        matching_rules = [r for r in rules if fnmatch.fnmatch(rel, r.source_glob)]
        if not matching_rules:
            continue
        fpath = repo_root / rel
        if not fpath.is_file():
            continue
        text = fpath.read_text(encoding="utf-8", errors="replace")
        imports: list[str] = []
        if rel.endswith(".py"):
            try:
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imports.extend(alias.name for alias in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imports.append(node.module)
            except SyntaxError as exc:
                _ = exc
        else:
            imports.extend(_TS_IMPORT_RE.findall(text))

        for rule in matching_rules:
            violations.extend(
                BoundaryViolation(
                    rule_name=rule.name,
                    file=rel,
                    imported=imp,
                    detail=rule.rationale
                    or f"{rel} must not import {rule.forbidden_import_prefix}",
                )
                for imp in imports
                if imp == rule.forbidden_import_prefix
                or imp.startswith(rule.forbidden_import_prefix + ".")
                or imp.startswith(rule.forbidden_import_prefix + "/")
            )
    return violations


def is_flaky_failure(
    repo_root: Path,
    single_test_cmd: Sequence[str],
    *,
    brain_root: Path | None = None,
    test_id: str = "",
    timeout_s: float = 60.0,
) -> bool:
    """Rerun a failing test once in isolation; if it passes, record QUARANTINED_FLAKE and return True."""
    res = safe_run(
        list(single_test_cmd),
        cwd=repo_root,
        extra_env={"PYTHONUTF8": "1"},
        timeout_s=timeout_s,
    )
    if res.returncode != 0:
        return False

    if brain_root is not None:
        flakes_path = brain_root / "telemetry" / "flakes.json"
        flakes_path.parent.mkdir(parents=True, exist_ok=True)
        entries: list[dict[str, object]] = []
        if flakes_path.is_file():
            try:
                loaded = json.loads(flakes_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    entries = loaded
            except Exception as exc:
                _ = exc
        entries.append(
            {
                "status": "QUARANTINED_FLAKE",
                "test_id": test_id or " ".join(single_test_cmd),
                "detected_at": datetime.now(UTC).isoformat(),
            }
        )
        flakes_path.write_text(
            json.dumps(entries[-200:], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    return True


class StagnationTracker:
    """Detects identical failure fingerprints, A->B->A oscillation, or zero failing-test reduction."""

    def __init__(self) -> None:
        self._history: list[tuple[str, str, int, int]] = []

    def record(
        self,
        *,
        diff_sha: str,
        failure_fingerprint: str,
        failing_test_count: int,
        tokens_spent: int = 0,
    ) -> StagnationReport:
        self._history.append((diff_sha, failure_fingerprint, failing_test_count, tokens_spent))
        n = len(self._history)
        if n < 2:
            return StagnationReport(stagnated=False, reason="initial_attempt", attempt_count=n)

        prev_sha, prev_fp, _prev_fail, _ = self._history[-2]
        if failure_fingerprint and failure_fingerprint == prev_fp and diff_sha == prev_sha:
            return StagnationReport(
                stagnated=True,
                reason="identical_diff_and_failure_fingerprint",
                attempt_count=n,
            )

        if n >= 3:
            fp_a = self._history[-3][1]
            fp_b = self._history[-2][1]
            fp_c = self._history[-1][1]
            if fp_a and fp_a == fp_c and fp_a != fp_b:
                return StagnationReport(
                    stagnated=True,
                    reason="oscillation_A_B_A_detected",
                    attempt_count=n,
                )

        if n >= 3:
            c1 = self._history[-3][2]
            c2 = self._history[-2][2]
            c3 = self._history[-1][2]
            if c1 > 0 and c2 >= c1 and c3 >= c2:
                return StagnationReport(
                    stagnated=True,
                    reason=f"zero_progress_failing_tests({c1}->{c2}->{c3})",
                    attempt_count=n,
                )

        return StagnationReport(stagnated=False, reason="progressing", attempt_count=n)
