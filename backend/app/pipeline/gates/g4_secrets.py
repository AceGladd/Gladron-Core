"""Verification pipeline gate G4: Secrets detection with heuristics and gitleaks."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

from app.core.enums import GateId, GateStatus, Severity
from app.core.git_guard import iter_added_lines
from app.core.redactor import Redactor, get_redactor, high_entropy_tokens
from app.core.types import Finding, make_fingerprint
from app.pipeline.devsecops import ToolStatus, degraded_message, detect_tool
from app.pipeline.gates.base import Gate, GateContext, Runner
from app.pipeline.report import GateOutcome
from app.techintel.tech_lock import TechLock

_HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX_64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{64}$")
_UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_LOCK_HASH_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\b(sha256|integrity|hash)\b")


def _is_lock_file(path: str) -> bool:
    norm = path.replace("\\", "/").lower()
    name = Path(norm).name
    return (
        name == "package-lock.json"
        or norm.endswith(".lock")
        or norm.endswith(".sum")
        or name in ("yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock")
    )


def _finding_dedup_key(f: Finding) -> tuple[str | None, int | None, str]:
    rid = f.rule_id.upper()
    for kw in (
        "AWS",
        "GOOGLE",
        "GITHUB",
        "SLACK",
        "JWT",
        "PRIVATE_KEY",
        "OPENAI",
        "BEARER",
        "ASSIGNMENT",
        "HIGH_ENTROPY",
        "COMMIT_MESSAGE",
    ):
        if kw in rid:
            return (f.file, f.line, kw)
    clean = re.sub(r"^(GITLEAKS_|HEUR_SECRET_|HEUR_)", "", rid)
    return (f.file, f.line, clean)


def parse_gitleaks_json(text: str) -> list[Finding]:
    """Parse gitleaks JSON report into standardized Findings without leaking secrets."""
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid gitleaks JSON: {exc}") from exc

    if not isinstance(data, list):
        return []

    findings: list[Finding] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        rule_id_raw = str(item.get("RuleID") or "unknown")
        rule_id = f"GITLEAKS_{rule_id_raw}"
        raw_file = str(item.get("File") or "")
        file_path = raw_file.replace("\\", "/") if raw_file else None

        start_line = item.get("StartLine")
        line_num: int | None = None
        if isinstance(start_line, int) and start_line > 0:
            line_num = start_line

        desc = str(item.get("Description") or rule_id_raw)
        message = f"possible secret detected by gitleaks ({desc})"

        raw_commit = str(item.get("Commit") or "unknown").strip()
        short_commit = raw_commit[:12] if raw_commit != "unknown" else "unknown"
        evidence = f"commit {short_commit}"

        # Note: Secret and Match fields are intentionally ignored to prevent credential leakage
        findings.append(
            Finding(
                gate=GateId.G4,
                severity=Severity.CRITICAL,
                rule_id=rule_id,
                file=file_path,
                line=line_num,
                message=message,
                evidence=evidence,
                fingerprint=make_fingerprint(GateId.G4, rule_id, file_path, message),
            )
        )
    return findings


def heuristic_secret_scan(
    diff_text: str,
    *,
    redactor: Redactor | None = None,
) -> list[Finding]:
    """Scan unified diff text for secrets using pattern matches and entropy heuristics."""
    active_redactor = redactor if redactor is not None else get_redactor()
    findings: list[Finding] = []

    for path, line_num, line in iter_added_lines(diff_text):
        norm_path = path.replace("\\", "/")

        # Skip lines longer than 5000 chars and binary diffs
        if len(line) > 5000:
            continue
        if "\x00" in line or line.startswith("GIT binary patch") or "Binary files" in line:
            continue

        # 1. Pattern hits from redactor
        for hit in active_redactor.find_patterns(line):
            pattern_upper = hit.name.upper()
            rule_id = f"HEUR_SECRET_{pattern_upper}"
            msg = f"possible secret detected by heuristic ({hit.name})"
            span_len = hit.end - hit.start
            evidence = f"{span_len} chars at column {hit.start + 1}"
            findings.append(
                Finding(
                    gate=GateId.G4,
                    severity=Severity.CRITICAL,
                    rule_id=rule_id,
                    file=norm_path,
                    line=line_num,
                    message=msg,
                    evidence=evidence,
                    fingerprint=make_fingerprint(GateId.G4, rule_id, norm_path, msg),
                )
            )

        # 2. High-entropy tokens
        # Skip high-entropy checks inside lines containing sha256/integrity/hash in lock files
        is_lock_hash_line = _is_lock_file(norm_path) and bool(_LOCK_HASH_RE.search(line))
        if is_lock_hash_line:
            continue

        for token in high_entropy_tokens(line):
            # Skip 40-hex (git sha), 64-hex (sha256), and UUID
            if _HEX_40_RE.match(token) or _HEX_64_RE.match(token) or _UUID_RE.match(token):
                continue

            col = line.find(token)
            col_idx = col + 1 if col >= 0 else 1
            rule_id = "HEUR_HIGH_ENTROPY"
            msg = "high-entropy token detected (possible secret or key)"
            evidence = f"{len(token)} chars at column {col_idx}"
            findings.append(
                Finding(
                    gate=GateId.G4,
                    severity=Severity.HIGH,
                    rule_id=rule_id,
                    file=norm_path,
                    line=line_num,
                    message=msg,
                    evidence=evidence,
                    fingerprint=make_fingerprint(GateId.G4, rule_id, norm_path, msg),
                )
            )

    return findings


class SecretsGate(Gate):
    """Secrets detection gate verifying commits with heuristics and gitleaks."""

    id: GateId = GateId.G4
    required: bool = True

    def __init__(
        self,
        *,
        redactor: Redactor | None = None,
        tool_detector: Callable[[Runner, TechLock | None], ToolStatus] | None = None,
    ) -> None:
        self._redactor = redactor
        self._tool_detector = tool_detector

    def run(self, ctx: GateContext) -> GateOutcome:
        """Execute secrets inspection over diff, commit messages, and via gitleaks."""
        start_time = time.perf_counter()
        active_redactor = self._redactor if self._redactor is not None else get_redactor()

        # (1) Diff heuristic scan (always runs)
        diff = ctx.git.diff_text(ctx.base_ref, ctx.head_sha, unified=0)
        heuristic_findings = heuristic_secret_scan(diff, redactor=active_redactor)

        # (5) Scan commit messages in the revision range
        commit_msg_findings: list[Finding] = []
        try:
            log_res = ctx.git.run("log", "--format=%B", f"{ctx.base_ref}..{ctx.head_sha}")
            msg_text = log_res.stdout
            for hit in active_redactor.find_patterns(msg_text):
                rule_id = "G4_SECRET_IN_COMMIT_MESSAGE"
                msg = f"Secret detected in commit message ({hit.name})"
                span_len = hit.end - hit.start
                evidence = f"{span_len} chars at offset {hit.start}"
                commit_msg_findings.append(
                    Finding(
                        gate=GateId.G4,
                        severity=Severity.CRITICAL,
                        rule_id=rule_id,
                        file=None,
                        line=None,
                        message=msg,
                        evidence=evidence,
                        fingerprint=make_fingerprint(GateId.G4, rule_id, None, msg),
                    )
                )
        except Exception as exc:
            ctx.progress(f"Failed to scan commit messages for secrets: {exc}")

        # (2) Detect gitleaks
        if self._tool_detector is not None:
            tool_status = self._tool_detector(ctx.run, ctx.tech_lock)
        else:
            tool_status = detect_tool("gitleaks", runner=ctx.run, lock=ctx.tech_lock)

        data: dict[str, object] = {
            "tool": {
                "name": tool_status.name,
                "available": tool_status.available,
                "version": tool_status.version,
                "path": tool_status.path,
            }
        }

        # If gitleaks is available
        if tool_status.available:
            tmp_dir = ctx.worktree / ".gladron" / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            report_path = tmp_dir / f"gitleaks_{ctx.head_sha[:8]}_{int(time.time()*1000)}.json"

            cmd = [
                "gitleaks",
                "detect",
                "--no-banner",
                "--redact",
                "--report-format",
                "json",
                "--report-path",
                str(report_path),
                "--log-opts",
                f"{ctx.base_ref}..{ctx.head_sha}",
                "--source",
                str(ctx.worktree),
            ]
            res = ctx.run(cmd, cwd=ctx.worktree)
            duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))

            if res.timed_out:
                msg = "Gitleaks scan timed out"
                runner_error = Finding(
                    gate=GateId.G4,
                    severity=Severity.HIGH,
                    rule_id="G4_RUNNER_ERROR",
                    file=None,
                    line=None,
                    message=msg,
                    evidence="",
                    fingerprint=make_fingerprint(GateId.G4, "G4_RUNNER_ERROR", None, msg),
                )
                return GateOutcome.from_findings(
                    gate=GateId.G4,
                    findings=[runner_error],
                    duration_ms=duration_ms,
                    output_excerpt=msg,
                    data=data,
                )

            if res.returncode not in (0, 1):
                err_text = res.stderr[:200] or res.stdout[:200]
                msg = f"Gitleaks failed with exit code {res.returncode}: {err_text}"
                runner_error = Finding(
                    gate=GateId.G4,
                    severity=Severity.HIGH,
                    rule_id="G4_RUNNER_ERROR",
                    file=None,
                    line=None,
                    message=msg,
                    evidence=err_text[:160],
                    fingerprint=make_fingerprint(GateId.G4, "G4_RUNNER_ERROR", None, msg),
                )
                return GateOutcome.from_findings(
                    gate=GateId.G4,
                    findings=[runner_error],
                    duration_ms=duration_ms,
                    output_excerpt=msg,
                    data=data,
                )

            gitleaks_findings: list[Finding] = []
            if report_path.is_file():
                try:
                    report_text = report_path.read_text(encoding="utf-8")
                    gitleaks_findings = parse_gitleaks_json(report_text)
                except Exception as exc:
                    ctx.progress(f"Failed to read/parse gitleaks report: {exc}")

            # Merge findings de-duplicated by (file, line, rule family)
            all_raw = [*commit_msg_findings, *heuristic_findings, *gitleaks_findings]
            merged: list[Finding] = []
            seen_keys: set[tuple[str | None, int | None, str]] = set()
            for f in all_raw:
                key = _finding_dedup_key(f)
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged.append(f)

            return GateOutcome.from_findings(
                gate=GateId.G4,
                findings=merged,
                duration_ms=duration_ms,
                output_excerpt="; ".join(f.message for f in merged[:5])[:500],
                data=data,
            )

        # Gitleaks is not available
        all_raw = [*commit_msg_findings, *heuristic_findings]
        duration_ms = max(0, int((time.perf_counter() - start_time) * 1000))

        if all_raw:
            return GateOutcome(
                gate=GateId.G4,
                status=GateStatus.FAILED,
                findings=tuple(all_raw),
                duration_ms=duration_ms,
                output_excerpt=f"Heuristic secret scan found {len(all_raw)} leak(s)",
                degraded_reason=None,
                data=data,
            )

        reason = degraded_message("gitleaks", "gitleaks executable not available on PATH")
        return GateOutcome(
            gate=GateId.G4,
            status=GateStatus.SKIPPED_DEGRADED,
            findings=(),
            duration_ms=duration_ms,
            output_excerpt="",
            degraded_reason=reason,
            data=data,
        )
