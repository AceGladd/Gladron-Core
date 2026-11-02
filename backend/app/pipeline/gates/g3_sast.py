"""Verification pipeline gate G3: Static Application Security Testing (SAST)."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

from app.core.enums import GateId, GateStatus, Severity
from app.core.types import Finding, make_fingerprint
from app.pipeline.devsecops import ToolStatus, degraded_message, detect_tool
from app.pipeline.gates.base import Gate, GateContext, Runner
from app.pipeline.report import GateOutcome
from app.techintel.tech_lock import TechLock

CODE_EXTENSIONS: Final[frozenset[str]] = frozenset({
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
})

_SEVERITY_MAP: Final[Mapping[str, Severity]] = {
    "ERROR": Severity.HIGH,
    "WARNING": Severity.MEDIUM,
    "INFO": Severity.LOW,
}

# Heuristic patterns
_RE_SUBPROCESS_SHELL = re.compile(r"\bshell\s*=\s*True\b")
_RE_EVAL_EXEC = re.compile(r"(?<!\bdef\s)(?<!\.)\b(eval|exec)\s*\(")
_RE_SQL_FSTRING = re.compile(r"(?:\.|\b)execute\s*\(\s*f[\"']")
_RE_SQL_PERCENT = re.compile(r"""(?:\.|\b)execute\s*\(\s*["'].*?["']\s*%""")
_RE_SQL_FORMAT = re.compile(r"(?:\.|\b)execute\s*\([^)]*\.format\s*\(")
_RE_SECRET_ASSIGN = re.compile(
    r"""(?i)\b(api[_-]?key|secret|token|passwd|password)\b\s*[:=]\s*["']([^"']{16,})["']"""
)
_RE_YAML_LOAD = re.compile(r"\byaml\.load\s*\(")
_RE_PICKLE_LOADS = re.compile(r"\b_?pickle\.loads?\s*\(")
_RE_JS_EVAL = re.compile(r"(?:(?<!\.)\beval\s*\(|window\.eval\s*\()")
_RE_JS_INNERHTML = re.compile(r"\.innerHTML\s*=")
_RE_JS_CHILD_PROCESS = re.compile(r"(?:\bchild_process\.)?exec\s*\([^)]*(?:\+|`[^`]*\$\{)")


def _default_rules_dir() -> Path:
    """Resolve the default semgrep_rules directory."""
    pkg_rules = Path(__file__).resolve().parent.parent / "semgrep_rules"
    if pkg_rules.is_dir():
        return pkg_rules
    cwd_rules = Path.cwd() / "semgrep_rules"
    if cwd_rules.is_dir():
        return cwd_rules
    return pkg_rules


def parse_semgrep_json(text: str) -> list[Finding]:
    """Parse semgrep JSON scan results into standardized Findings."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid semgrep JSON: {exc}") from exc

    results = data.get("results")
    if not isinstance(results, list):
        return []

    findings: list[Finding] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        check_id = str(item.get("check_id") or "unknown")
        raw_path = str(item.get("path") or "")
        path = raw_path.replace("\\", "/") if raw_path else None

        start = item.get("start")
        line: int | None = None
        if isinstance(start, dict):
            raw_line = start.get("line")
            if isinstance(raw_line, int) and raw_line > 0:
                line = raw_line

        extra = item.get("extra")
        extra_dict = extra if isinstance(extra, dict) else {}
        base_message = str(extra_dict.get("message") or "Semgrep security finding").strip()
        raw_sev = str(extra_dict.get("severity") or "ERROR").upper()
        severity = _SEVERITY_MAP.get(raw_sev, Severity.HIGH)

        metadata = extra_dict.get("metadata")
        cwe_str: str | None = None
        if isinstance(metadata, dict):
            cwe_val = metadata.get("cwe")
            if isinstance(cwe_val, list):
                cwe_str = ", ".join(str(c) for c in cwe_val)
            elif cwe_val is not None:
                cwe_str = str(cwe_val)

        message = f"{base_message} [{cwe_str}]" if cwe_str else base_message

        last_seg = check_id.split(".")[-1]
        rule_id = f"SEMGREP_{last_seg}"

        lines = extra_dict.get("lines")
        evidence = str(lines).strip()[:160] if lines else rule_id

        findings.append(
            Finding(
                gate=GateId.G3,
                severity=severity,
                rule_id=rule_id,
                file=path,
                line=line,
                message=message[:4000],
                evidence=evidence[:4000],
                fingerprint=make_fingerprint(GateId.G3, rule_id, path, message[:4000]),
            )
        )

    return findings


def _make_heuristic_finding(
    rule_id: str,
    msg: str,
    norm_path: str,
    line_no: int,
    evidence: str,
) -> Finding:
    return Finding(
        gate=GateId.G3,
        severity=Severity.HIGH,
        rule_id=rule_id,
        file=norm_path,
        line=line_no,
        message=msg,
        evidence=evidence,
        fingerprint=make_fingerprint(GateId.G3, rule_id, norm_path, msg),
    )


def heuristic_scan(files: Mapping[str, str]) -> list[Finding]:
    """Scan code files with regex-based heuristics for critical vulnerabilities."""
    findings: list[Finding] = []

    for rel_path, content in files.items():
        norm_path = rel_path.replace("\\", "/")
        ext = Path(norm_path).suffix.lower()
        is_js = ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
        is_py = ext in {".py", ".pyi"}

        for line_no, raw_line in enumerate(content.splitlines(), start=1):
            line_str = raw_line.strip()
            if not line_str or line_str.startswith("#") or line_str.startswith("//"):
                continue

            evidence = line_str[:160]

            # 1. subprocess shell=True
            if _RE_SUBPROCESS_SHELL.search(line_str):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_SUBPROCESS_SHELL_TRUE",
                        "subprocess invocation with shell=True detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 2. eval / exec in Python
            if is_py and _RE_EVAL_EXEC.search(line_str):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_EVAL_EXEC",
                        "Dynamic execution via eval/exec detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 3. SQL string formatting
            if is_py and (
                _RE_SQL_FSTRING.search(line_str)
                or _RE_SQL_PERCENT.search(line_str)
                or _RE_SQL_FORMAT.search(line_str)
            ):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_SQL_STRING_FORMAT",
                        "SQL query formatted with string interpolation or formatting",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 4. Hardcoded secret assignment
            if _RE_SECRET_ASSIGN.search(line_str):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_HARDCODED_SECRET",
                        "Hardcoded credential assignment detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 5. yaml.load without Loader
            if is_py and _RE_YAML_LOAD.search(line_str) and "Loader=" not in line_str:
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_YAML_UNSAFE_LOAD",
                        "Unsafe yaml.load invocation without safe Loader detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 6. pickle loads
            if is_py and _RE_PICKLE_LOADS.search(line_str):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_PICKLE_LOADS",
                        "Pickle deserialization detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 7. JS eval
            if is_js and _RE_JS_EVAL.search(line_str):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_JS_EVAL",
                        "JavaScript eval invocation detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 8. JS innerHTML
            if is_js and _RE_JS_INNERHTML.search(line_str):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_JS_INNERHTML",
                        "Direct innerHTML assignment detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

            # 9. JS child_process exec concatenation
            if is_js and _RE_JS_CHILD_PROCESS.search(line_str):
                findings.append(
                    _make_heuristic_finding(
                        "HEUR_JS_CHILD_PROCESS",
                        "Command concatenation in child_process.exec detected",
                        norm_path,
                        line_no,
                        evidence,
                    )
                )

    return findings


class SastGate(Gate):
    """Static Application Security Testing gate invoking semgrep or fallback heuristics."""

    id: GateId = GateId.G3
    required: bool = True

    def __init__(
        self,
        *,
        config: str = "auto",
        rules_dir: Path | None = None,
        offline: bool = False,
        tool_detector: Callable[[Runner, TechLock | None], ToolStatus] | None = None,
    ) -> None:
        self.config = config
        self.rules_dir = rules_dir if rules_dir is not None else _default_rules_dir()
        self.offline = offline
        self._tool_detector = tool_detector

    def run(self, ctx: GateContext) -> GateOutcome:
        """Execute SAST scan over changed files and module allowed paths."""
        start_time = time.perf_counter()

        # Scope: changed files and module allowed_paths limited to code suffixes
        changed = ctx.git.changed_files(ctx.base_ref, ctx.head_sha)
        candidate_files: set[str] = set()

        for f in changed:
            norm_f = f.replace("\\", "/").strip()
            if Path(norm_f).suffix.lower() in CODE_EXTENSIONS and (ctx.worktree / norm_f).is_file():
                candidate_files.add(norm_f)

        for ap in ctx.module.allowed_paths:
            norm_ap = ap.replace("\\", "/").strip()
            if (
                "*" not in norm_ap
                and "?" not in norm_ap
                and Path(norm_ap).suffix.lower() in CODE_EXTENSIONS
                and (ctx.worktree / norm_ap).is_file()
            ):
                candidate_files.add(norm_ap)

        files_to_scan = sorted(candidate_files)

        # Detect semgrep
        if self._tool_detector is not None:
            tool_status = self._tool_detector(ctx.run, ctx.tech_lock)
        else:
            tool_status = detect_tool("semgrep", runner=ctx.run, lock=ctx.tech_lock)

        data: dict[str, object] = {
            "tool": {
                "name": tool_status.name,
                "available": tool_status.available,
                "version": tool_status.version,
                "path": tool_status.path,
                "expected_version": tool_status.expected_version,
                "version_matches_lock": tool_status.version_matches_lock,
            }
        }

        if tool_status.available:
            if not files_to_scan:
                duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
                return GateOutcome(
                    gate=GateId.G3,
                    status=GateStatus.PASSED,
                    findings=(),
                    duration_ms=duration_ms,
                    output_excerpt="",
                    degraded_reason=None,
                    data=data,
                )

            config_arg = (
                str(self.rules_dir)
                if (self.offline or self.config == "local")
                else self.config
            )

            batch_size = 100
            all_findings: list[Finding] = []
            runner_error: Finding | None = None
            output_excerpts: list[str] = []

            for i in range(0, len(files_to_scan), batch_size):
                batch = files_to_scan[i : i + batch_size]
                cmd = [
                    "semgrep",
                    "scan",
                    "--json",
                    "--quiet",
                    "--metrics",
                    "off",
                    "--config",
                    config_arg,
                    "--timeout",
                    "60",
                    *batch,
                ]
                res = ctx.run(cmd, cwd=ctx.worktree)
                if res.timed_out:
                    msg = "Semgrep scan timed out after 60s"
                    runner_error = Finding(
                        gate=GateId.G3,
                        severity=Severity.HIGH,
                        rule_id="G3_RUNNER_ERROR",
                        file=None,
                        line=None,
                        message=msg,
                        evidence="",
                        fingerprint=make_fingerprint(GateId.G3, "G3_RUNNER_ERROR", None, msg),
                    )
                    break

                if res.returncode not in (0, 1):
                    err_snippet = res.stderr[:200] or res.stdout[:200]
                    msg = f"Semgrep failed with exit code {res.returncode}: {err_snippet}"
                    runner_error = Finding(
                        gate=GateId.G3,
                        severity=Severity.HIGH,
                        rule_id="G3_RUNNER_ERROR",
                        file=None,
                        line=None,
                        message=msg,
                        evidence=err_snippet[:160],
                        fingerprint=make_fingerprint(GateId.G3, "G3_RUNNER_ERROR", None, msg),
                    )
                    break

                try:
                    batch_findings = parse_semgrep_json(res.stdout)
                    all_findings.extend(batch_findings)
                except Exception as exc:
                    msg = f"Failed to parse Semgrep JSON output: {exc}"
                    runner_error = Finding(
                        gate=GateId.G3,
                        severity=Severity.HIGH,
                        rule_id="G3_RUNNER_ERROR",
                        file=None,
                        line=None,
                        message=msg,
                        evidence=res.stdout[:160],
                        fingerprint=make_fingerprint(GateId.G3, "G3_RUNNER_ERROR", None, msg),
                    )
                    break

                if res.stdout:
                    output_excerpts.append(res.stdout[:200])

            duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
            if runner_error is not None:
                return GateOutcome.from_findings(
                    gate=GateId.G3,
                    findings=[runner_error],
                    duration_ms=duration_ms,
                    output_excerpt=runner_error.message,
                    data=data,
                )

            return GateOutcome.from_findings(
                gate=GateId.G3,
                findings=all_findings,
                duration_ms=duration_ms,
                output_excerpt="; ".join(output_excerpts)[:500],
                data=data,
            )

        # Semgrep is not available: fallback to heuristic scan
        files_map: dict[str, str] = {}
        for f in files_to_scan:
            p = ctx.worktree / f
            if p.is_file():
                try:
                    files_map[f] = p.read_text(encoding="utf-8")
                except OSError as exc:
                    ctx.progress(f"Failed to read {f} for heuristic SAST scan: {exc}")

        heuristic_findings = heuristic_scan(files_map)
        duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))

        if heuristic_findings:
            return GateOutcome(
                gate=GateId.G3,
                status=GateStatus.FAILED,
                findings=tuple(heuristic_findings),
                duration_ms=duration_ms,
                output_excerpt=f"Heuristic scan found {len(heuristic_findings)} violation(s)",
                degraded_reason=None,
                data=data,
            )

        reason = degraded_message("semgrep", "semgrep executable is not available on PATH")
        return GateOutcome(
            gate=GateId.G3,
            status=GateStatus.SKIPPED_DEGRADED,
            findings=(),
            duration_ms=duration_ms,
            output_excerpt="",
            degraded_reason=reason,
            data=data,
        )
