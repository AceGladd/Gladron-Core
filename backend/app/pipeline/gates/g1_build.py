"""Build, type-checking, and lint verification gate (G1)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from app.core.enums import GateId, Severity
from app.core.errors import ExecError
from app.core.redactor import get_redactor
from app.core.types import Finding, make_fingerprint
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.report import GateOutcome

STYLE_RUFF_PREFIXES = ("E", "W", "I", "UP", "RUF", "C", "D", "N", "Q", "RET", "SIM")
HIGH_RUFF_PREFIXES = ("F", "S", "B")

MYPY_PATTERN = re.compile(
    r"^([^:\n\r]+):(\d+)(?::\d+)?: error:\s*(.*?)(?:\s+\[([a-z0-9\-]+)\])?$",
    re.MULTILINE,
)

TSC_PATTERN = re.compile(
    r"^([^(:\n\r]+)\((\d+),\d+\):\s*error\s+([A-Z0-9]+):\s*(.*)$",
    re.MULTILINE,
)


def _norm_file(path_str: str, worktree: Path | None = None) -> str:
    path_obj = Path(path_str)
    if worktree is not None and path_obj.is_absolute() and path_obj.is_relative_to(worktree):
        return path_obj.relative_to(worktree).as_posix()
    return path_str.replace("\\", "/")


def parse_ruff_json(text: str, worktree: Path | None = None) -> list[Finding]:
    """Parse ruff JSON reporter output into standardized G1 findings."""
    clean_text = text.strip()
    if not clean_text:
        return []

    try:
        data = json.loads(clean_text)
    except Exception:
        return []

    if not isinstance(data, list):
        return []

    findings: list[Finding] = []
    for item in data:
        if not isinstance(item, dict):
            continue

        raw_code = str(item.get("code") or "RUFF")
        code = raw_code.strip()
        message = str(item.get("message") or "Ruff violation").strip()
        filename = _norm_file(str(item.get("filename") or ""), worktree)

        loc = item.get("location")
        row: int | None = None
        if isinstance(loc, dict):
            raw_row = loc.get("row")
            if isinstance(raw_row, int) and raw_row > 0:
                row = raw_row

        severity = Severity.MEDIUM
        for hp in HIGH_RUFF_PREFIXES:
            if code.startswith(hp):
                severity = Severity.HIGH
                break
        else:
            for sp in STYLE_RUFF_PREFIXES:
                if code.startswith(sp):
                    severity = Severity.MEDIUM
                    break

        rule_id = f"RUFF_{code}"
        findings.append(
            Finding(
                gate=GateId.G1,
                severity=severity,
                rule_id=rule_id,
                file=filename if filename else None,
                line=row,
                message=message[:4000],
                evidence=rule_id,
                fingerprint=make_fingerprint(GateId.G1, rule_id, filename, message),
            )
        )

    return findings


def parse_mypy_text(text: str, worktree: Path | None = None) -> list[Finding]:
    """Parse mypy console error output into standardized G1 findings, ignoring notes."""
    findings: list[Finding] = []
    for match in MYPY_PATTERN.finditer(text):
        filename = _norm_file(match.group(1).strip(), worktree)
        line = int(match.group(2))
        message = match.group(3).strip()
        code = match.group(4)
        rule_id = f"MYPY_{code}" if code else "MYPY_error"

        findings.append(
            Finding(
                gate=GateId.G1,
                severity=Severity.HIGH,
                rule_id=rule_id,
                file=filename,
                line=line,
                message=message[:4000],
                evidence=match.group(0)[:500],
                fingerprint=make_fingerprint(GateId.G1, rule_id, filename, message),
            )
        )

    return findings


def parse_tsc_text(text: str, worktree: Path | None = None) -> list[Finding]:
    """Parse TypeScript compiler error lines into standardized G1 findings."""
    findings: list[Finding] = []
    for match in TSC_PATTERN.finditer(text):
        filename = _norm_file(match.group(1).strip(), worktree)
        line = int(match.group(2))
        code = match.group(3).strip()
        message = match.group(4).strip()
        rule_id = f"TSC_{code}"

        findings.append(
            Finding(
                gate=GateId.G1,
                severity=Severity.HIGH,
                rule_id=rule_id,
                file=filename,
                line=line,
                message=message[:4000],
                evidence=match.group(0)[:500],
                fingerprint=make_fingerprint(GateId.G1, rule_id, filename, message),
            )
        )

    return findings


def parse_generic_failure(cmd: str, exit_code: int, tail: str) -> Finding:
    """Construct a generic build failure finding for unparseable or custom tool crashes."""
    clean_tail = get_redactor().redact(tail)[-500:]
    cmd_name = Path(cmd.strip().split()[0]).name if cmd.strip() else "build"
    message = f"Command '{cmd_name}' failed with exit code {exit_code}"
    return Finding(
        gate=GateId.G1,
        severity=Severity.HIGH,
        rule_id="BUILD_FAILED",
        file=None,
        line=None,
        message=message,
        evidence=clean_tail,
        fingerprint=make_fingerprint(GateId.G1, "BUILD_FAILED", None, message),
    )


class BuildGate(Gate):
    """G1 Gate: executes build, type-checking, and lint commands."""

    id: GateId = GateId.G1
    required: bool = True

    def run(self, ctx: GateContext) -> GateOutcome:
        start_time = time.perf_counter()
        build_cmds = ctx.stack.build_cmds
        type_cmds = ctx.stack.type_cmds
        lint_cmds = ctx.stack.lint_cmds

        all_cmds: list[tuple[str, tuple[str, ...]]] = [
            ("build", c) for c in build_cmds
        ] + [
            ("type", c) for c in type_cmds
        ] + [
            ("lint", c) for c in lint_cmds
        ]

        if not all_cmds:
            return GateOutcome.skipped(GateId.G1, "no build/lint/type commands detected")

        findings: list[Finding] = []
        degraded_reasons: list[str] = []
        executed_count = 0
        output_chunks: list[str] = []

        for category, cmd_tuple in all_cmds:
            cmd = list(cmd_tuple)
            # Ruff JSON flag injection
            if (
                category == "lint"
                and any("ruff" in arg.lower() for arg in cmd)
                and not any("--output-format" in arg for arg in cmd)
            ):
                cmd.extend(["--output-format", "json"])

            tool_name = Path(cmd[0]).name if cmd else "tool"

            try:
                res = ctx.run(cmd, cwd=ctx.worktree)
            except ExecError as exc:
                degraded_reasons.append(f"Tool not installed: {tool_name} ({exc})")
                continue

            output = (res.stdout + "\n" + res.stderr).strip()
            if output:
                output_chunks.append(output[-1000:])

            # Detect missing tool execution (not a failure)
            is_missing = (
                res.returncode == 127
                or "No module named ruff" in res.stderr
                or "No module named mypy" in res.stderr
                or "not recognized as an internal or external command" in res.stderr.lower()
            )
            if is_missing:
                degraded_reasons.append(f"Tool not installed: {tool_name}")
                continue

            executed_count += 1

            if res.returncode != 0:
                combined_output = res.stdout if res.stdout.strip() else res.stderr
                parsed_findings: list[Finding] = []

                if any("ruff" in arg.lower() for arg in cmd):
                    parsed_findings = parse_ruff_json(res.stdout, ctx.worktree)
                elif any("mypy" in arg.lower() for arg in cmd):
                    parsed_findings = parse_mypy_text(combined_output, ctx.worktree)
                elif any("tsc" in arg.lower() for arg in cmd):
                    parsed_findings = parse_tsc_text(combined_output, ctx.worktree)

                if not parsed_findings:
                    parsed_findings = [
                        parse_generic_failure(" ".join(cmd), res.returncode or 1, combined_output)
                    ]

                findings.extend(parsed_findings)

        duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))
        output_excerpt = "\n---\n".join(output_chunks)[:8000]

        if executed_count == 0 and degraded_reasons:
            return GateOutcome.skipped(GateId.G1, "; ".join(degraded_reasons))

        data: dict[str, Any] = {}
        if degraded_reasons:
            data["degraded_reasons"] = degraded_reasons

        return GateOutcome.from_findings(
            GateId.G1,
            findings,
            duration_ms=duration_ms,
            output_excerpt=output_excerpt,
            data=data,
        )
