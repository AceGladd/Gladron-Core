"""Halt report generation, loop diagnostics, AI suggestions, and human triage briefing.

This module compiles diagnostic halt reports when a module stops (due to maximum attempts,
stalls, policy violations, or infrastructure errors), summarizing attempts, gate findings,
loop patterns, forensic analyses, and recommended recovery actions for the human triage console.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError
from app.core.redactor import get_redactor
from app.db import models_core
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage
from app.memory.brain_store import BrainStore

__all__ = [
    "ALLOWED_SUGGESTION_PREFIXES",
    "AttemptRow",
    "HaltReportData",
    "Suggestions",
    "collect_halt_data",
    "default_suggestions_for",
    "latest_halt_report",
    "render_halt_report",
    "suggest_next_steps",
    "write_halt_report",
]

ALLOWED_SUGGESTION_PREFIXES: Final[tuple[str, ...]] = (
    "Whisper a hint about ",
    "Retry from ladder level ",
    "Edit acceptance criterion ",
    "Add a rule about ",
    "Skip this module",
    "Force-pass after manual review",
)

SEVERITY_WEIGHT: Final[dict[str, int]] = {
    "CRITICAL": 5,
    "HIGH": 4,
    "MEDIUM": 3,
    "LOW": 2,
    "INFO": 1,
}


@dataclass(frozen=True, slots=True)
class AttemptRow:
    """Tabular summary of a single module verification attempt."""

    number: int
    ladder_level: int
    adapter: str | None
    commit_sha: str | None
    fingerprint: str
    failure_class: str | None
    top_findings: tuple[str, ...]
    changed_files: tuple[str, ...]
    passed: bool | None


@dataclass(frozen=True, slots=True)
class HaltReportData:
    """Complete diagnostic payload describing a module execution halt."""

    project_name: str
    module_order: int
    module_title: str
    reason: Literal["max_attempts", "stalled", "policy", "infra"]
    attempts: tuple[AttemptRow, ...]
    loop_analysis: str
    forensic: str | None
    suggestions: tuple[str, ...]
    branch: str
    checkpoint_tag: str
    inspect_commands: tuple[str, ...]


class Suggestions(BaseModel):
    """Structured recovery recommendations for the triage console."""

    items: list[str] = Field(default_factory=list, max_length=5)


def default_suggestions_for(
    reason: Literal["max_attempts", "stalled", "policy", "infra"],
    has_repeated_fingerprints: bool,
) -> tuple[str, ...]:
    """Generate a deterministic fallback list of next actions based on reason and loops."""
    if reason == "max_attempts":
        if has_repeated_fingerprints:
            return (
                "Whisper a hint about breaking the repetitive failure loop",
                "Retry from ladder level 3",
                "Edit acceptance criterion 1",
                "Add a rule about avoiding the repeated failure pattern",
                "Force-pass after manual review",
            )
        return (
            "Whisper a hint about resolving the remaining findings",
            "Retry from ladder level 2",
            "Edit acceptance criterion 1",
            "Skip this module",
            "Force-pass after manual review",
        )
    if reason == "stalled":
        return (
            "Whisper a hint about making incremental progress",
            "Retry from ladder level 3",
            "Edit acceptance criterion 1",
            "Skip this module",
        )
    if reason == "policy":
        return (
            "Add a rule about adhering to security and architectural constraints",
            "Whisper a hint about policy boundaries",
            "Retry from ladder level 4",
            "Force-pass after manual review",
        )
    # infra
    return (
        "Retry from ladder level 2",
        "Whisper a hint about infrastructure setup",
        "Skip this module",
    )


def _format_finding(gate: str, sev: str, rule: str, file: str | None, line: int | None) -> str:
    """Format single finding as '[G? SEV] rule at file:line'."""
    loc = ""
    if file and line is not None:
        loc = f" at {file}:{line}"
    elif file:
        loc = f" at {file}"
    return f"[{gate} {sev}] {rule}{loc}"


def _build_deterministic_loop_analysis(attempts: tuple[AttemptRow, ...]) -> str:
    """Produce deterministic text analyzing looping patterns, progress, and file diff scope."""
    lines: list[str] = []

    # 1. Repeated fingerprints check
    fp_map: dict[str, list[int]] = {}
    for att in attempts:
        fp = att.fingerprint.strip()
        if fp:
            fp_map.setdefault(fp, []).append(att.number)

    repeated_entries = [
        (fp, nums) for fp, nums in fp_map.items() if len(nums) > 1
    ]
    repeated_entries.sort(key=lambda pair: pair[1])
    for fp, nums in repeated_entries:
        nums_str = ", ".join(str(n) for n in nums)
        lines.append(f"fingerprint {fp} repeated in attempts {nums_str}")

    # 2. Progress / Findings trajectory check
    first_att_findings: tuple[str, ...] | None = None
    last_att_findings: tuple[str, ...] | None = None
    if attempts:
        first_att_findings = attempts[0].top_findings
        last_att_findings = attempts[-1].top_findings

    if first_att_findings is not None and last_att_findings is not None:
        count_first = len(first_att_findings)
        count_last = len(last_att_findings)
        if count_first > count_last:
            lines.append(f"progress: findings reduced from {count_first} to {count_last}")
        elif count_last > count_first:
            lines.append(f"no progress: findings increased from {count_first} to {count_last}")
        elif count_first > 0:
            lines.append(f"no progress: findings remained at {count_first}")
        else:
            lines.append("no progress: 0 findings recorded")

    # 3. File change scoping across trailing attempts
    if len(attempts) >= 2:
        start_num = attempts[1].number
        end_num = attempts[-1].number
        trailing_files: set[str] = set()
        for att in attempts[1:]:
            trailing_files.update(att.changed_files)
        sorted_files = sorted(trailing_files)
        if sorted_files:
            file_list_str = ", ".join(sorted_files)
            lines.append(f"attempts {start_num}-{end_num} changed only files {file_list_str}")
        else:
            lines.append(f"attempts {start_num}-{end_num} changed no files")

    return "\n".join(lines) if lines else "no failure loops or attempt patterns detected"


def collect_halt_data(
    session_factory: sessionmaker[Session] | Callable[[], Session],
    project_id: str,
    module_id: str,
    reason: Literal["max_attempts", "stalled", "policy", "infra"],
    *,
    git_changed_files: Callable[[str, str], list[str]],
    forensic: str | None = None,
) -> HaltReportData:
    """Collect attempts, gate results, diffs, and inspect commands for a halted module."""
    with session_factory() as session:
        proj = session.get(models_core.Project, project_id)
        if proj is None:
            raise NotFoundError(f"project {project_id} not found")

        mod = session.get(models_core.Module, module_id)
        if mod is None:
            raise NotFoundError(f"module {module_id} not found")

        project_name = proj.name
        module_order = mod.order_index
        module_title = mod.title
        branch = mod.branch_name or f"gladron/mod-{module_order}"
        checkpoint_tag = mod.checkpoint_ref or f"gladron/checkpoint-{module_order}"

        attempts_db = (
            session.query(models_core.Attempt)
            .filter(models_core.Attempt.module_id == module_id)
            .order_by(models_core.Attempt.number.asc())
            .all()
        )

        attempt_rows: list[AttemptRow] = []
        base_ref = checkpoint_tag

        for att in attempts_db:
            # Query and rank gate findings
            grs = (
                session.query(models_core.GateResult)
                .filter(models_core.GateResult.attempt_id == att.id)
                .all()
            )

            raw_findings: list[tuple[int, str]] = []
            for gr in grs:
                f_list = gr.findings_json if isinstance(gr.findings_json, list) else []
                for item in f_list:
                    if isinstance(item, dict):
                        gate = str(item.get("gate", gr.gate.value))
                        sev = str(item.get("severity", "INFO")).upper()
                        rule = str(item.get("rule_id", item.get("rule", "")))
                        file = item.get("file")
                        line_val = item.get("line")
                        line_num = (
                            int(line_val)
                            if isinstance(line_val, (int, str)) and str(line_val).isdigit()
                            else None
                        )
                        weight = SEVERITY_WEIGHT.get(sev, 0)
                        formatted = _format_finding(gate, sev, rule, file, line_num)
                        raw_findings.append((weight, formatted))

            # Sort descending by severity weight, then ascending alphabetically by formatted string
            raw_findings.sort(key=lambda t: (-t[0], t[1]))
            top_findings = tuple(t[1] for t in raw_findings[:3])

            # Resolve changed files
            changed: tuple[str, ...] = ()
            if att.commit_sha:
                try:
                    c_list = git_changed_files(base_ref, att.commit_sha)
                    changed = tuple(sorted(c_list))
                except Exception:
                    changed = ()
                base_ref = att.commit_sha

            fclass = att.failure_class.value if att.failure_class else None
            fp = att.failure_fingerprint or ""

            attempt_rows.append(
                AttemptRow(
                    number=att.number,
                    ladder_level=att.ladder_level,
                    adapter=att.worker_adapter,
                    commit_sha=att.commit_sha,
                    fingerprint=fp,
                    failure_class=fclass,
                    top_findings=top_findings,
                    changed_files=changed,
                    passed=att.passed,
                )
            )

    attempts_tuple = tuple(attempt_rows)
    loop_analysis = _build_deterministic_loop_analysis(attempts_tuple)

    # Determine if any fingerprint was repeated across attempts
    fp_counts: dict[str, int] = {}
    for r in attempts_tuple:
        if r.fingerprint.strip():
            fp_counts[r.fingerprint.strip()] = fp_counts.get(r.fingerprint.strip(), 0) + 1
    has_repeats = any(c > 1 for c in fp_counts.values())

    suggestions = default_suggestions_for(reason, has_repeats)

    inspect_commands = (
        f"git log --oneline {checkpoint_tag}..{branch}",
        f"git diff {checkpoint_tag}..{branch} --stat",
        f"git checkout {branch}",
    )

    return HaltReportData(
        project_name=project_name,
        module_order=module_order,
        module_title=module_title,
        reason=reason,
        attempts=attempts_tuple,
        loop_analysis=loop_analysis,
        forensic=forensic,
        suggestions=suggestions,
        branch=branch,
        checkpoint_tag=checkpoint_tag,
        inspect_commands=inspect_commands,
    )


async def suggest_next_steps(
    router: LLMRouter | None,
    project_id: str,
    data: HaltReportData,
) -> tuple[str, ...]:
    """Obtain structured recovery actions from LLMRouter, filtered against action vocabulary."""
    # Detect repeated fingerprints for fallback
    fp_counts: dict[str, int] = {}
    for r in data.attempts:
        if r.fingerprint.strip():
            fp_counts[r.fingerprint.strip()] = fp_counts.get(r.fingerprint.strip(), 0) + 1
    has_repeats = any(c > 1 for c in fp_counts.values())
    fallback = default_suggestions_for(data.reason, has_repeats)

    if router is None:
        return fallback

    # Prepare fenced data representation
    data_dict = {
        "project_name": data.project_name,
        "module_order": data.module_order,
        "module_title": data.module_title,
        "reason": data.reason,
        "loop_analysis": data.loop_analysis,
        "forensic": data.forensic,
        "attempts": [
            {
                "number": a.number,
                "ladder_level": a.ladder_level,
                "commit_sha": a.commit_sha,
                "failure_class": a.failure_class,
                "fingerprint": a.fingerprint,
                "top_findings": list(a.top_findings),
                "changed_files": list(a.changed_files),
            }
            for a in data.attempts
        ],
    }
    fenced_payload = json.dumps(data_dict, indent=2)

    prompt = (
        "You are an expert diagnostic assistant for the Gladron development lifecycle. "
        "A module has halted. Analyze the failure data and recommend up to 5 next steps.\n\n"
        "Allowed Action Vocabulary Rules:\n"
        "Every suggested item MUST strictly begin with one of the following exact prefixes:\n"
        '- "Whisper a hint about <topic>"\n'
        '- "Retry from ladder level <n>"\n'
        '- "Edit acceptance criterion <n>"\n'
        '- "Add a rule about <topic>"\n'
        '- "Skip this module"\n'
        '- "Force-pass after manual review"\n\n'
        "Any suggestion that does not start with one of these prefixes will be rejected.\n\n"
        f"Halt Data:\n```json\n{fenced_payload}\n```"
    )

    try:
        messages = [LLMMessage(role="user", content=prompt)]
        result: Suggestions = await router.complete_structured(
            project_id=project_id,
            purpose="diagnose",
            messages=messages,
            schema_model=Suggestions,
        )

        filtered: list[str] = []
        for raw_item in result.items:
            item = raw_item.strip()
            if not item or len(item) > 250:
                continue
            if any(item.startswith(prefix) for prefix in ALLOWED_SUGGESTION_PREFIXES):
                filtered.append(item)

        return tuple(filtered) if filtered else fallback
    except Exception:
        return fallback


def render_halt_report(data: HaltReportData) -> str:
    """Render a comprehensive, redacted Markdown halt report within 40,000 characters."""
    parts: list[str] = []

    # 1. Header
    parts.append(f"# Halt Report: Module {data.module_order} — {data.module_title}\n")
    parts.append(f"- **Project**: {data.project_name}")
    parts.append(f"- **Reason**: {data.reason}")
    parts.append(f"- **Branch**: `{data.branch}`")
    parts.append(f"- **Checkpoint**: `{data.checkpoint_tag}`\n")

    # 2. Attempts table
    parts.append("## Attempts Table\n")
    parts.append("| Attempt | Level | Adapter | Commit | Failure Class | Fingerprint | Top Findings |")
    parts.append("|---|---|---|---|---|---|---|")
    for att in data.attempts:
        sha_str = att.commit_sha[:8] if att.commit_sha else "none"
        fp_str = att.fingerprint[:8] if att.fingerprint else "none"
        adapter_str = att.adapter or "none"
        class_str = att.failure_class or "none"
        findings_str = "; ".join(att.top_findings) if att.top_findings else "none"
        parts.append(
            f"| {att.number} | {att.ladder_level} | {adapter_str} | "
            f"{sha_str} | {class_str} | {fp_str} | {findings_str} |"
        )
    parts.append("")

    # 3. Loop analysis
    parts.append("## Loop Analysis\n")
    parts.append(data.loop_analysis)
    parts.append("")

    # 4. Forensic (when present)
    if data.forensic:
        parts.append("## Forensic Analysis\n")
        parts.append(data.forensic)
        parts.append("")

    # 5. What changed between attempts
    parts.append("## What Changed Between Attempts\n")
    for att in data.attempts:
        files_str = ", ".join(att.changed_files) if att.changed_files else "none"
        parts.append(f"- Attempt {att.number}: {files_str}")
    parts.append("")

    # 6. Suggested next steps
    parts.append("## Suggested Next Steps\n")
    parts.extend(f"- {step}" for step in data.suggestions)
    parts.append("")

    # 7. How to inspect (commands)
    parts.append("## How to Inspect\n")
    parts.append("```bash")
    parts.extend(data.inspect_commands)
    parts.append("```\n")

    # 8. Actions available (triage console reference)
    parts.append("## Actions Available\n")
    parts.append("- **Whisper**: Append a short hint to the prompt for the next attempt.")
    parts.append("- **Retry from Level**: Reset counters and restart verification from ladder level 2..5.")
    parts.append("- **Time Machine**: Reset git branch to pre-module checkpoint and restart.")
    parts.append(
        "- **Manual Fix & Continue**: Commit fixes manually on module branch and resume verification."
    )
    parts.append("- **Force Pass**: Deliberately mark module as PASSED with written justification.")
    parts.append("- **Skip Module**: Mark module as SKIPPED and proceed to the next module.")
    parts.append(
        "- **Edit Module & Retry**: Modify acceptance criteria or constraints and restart fresh cycle."
    )
    parts.append("- **Abort**: Cancel worker tasks and abort execution.")

    raw_text = "\n".join(parts)
    redacted = get_redactor().redact(raw_text)

    # Enforce maximum character limit of 40,000 characters
    if len(redacted) > 40_000:
        redacted = redacted[:40_000]

    return redacted


def write_halt_report(brain: BrainStore, data: HaltReportData, text: str) -> str:
    """Atomically write halt report Markdown file into the brain store and return relative path."""
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S_%fZ")
    rel_path = f"halt-reports/mod-{data.module_order}-{ts}.md"
    brain.write_text(rel_path, text)
    return rel_path


def latest_halt_report(brain: BrainStore, module_order: int) -> tuple[str, str] | None:
    """Locate and read the most recent halt report Markdown file for a module in the brain store."""
    files = brain.list_files("halt-reports", suffix=".md")
    prefix = f"halt-reports/mod-{module_order}-"
    matching = [f for f in files if f.startswith(prefix)]
    if not matching:
        return None
    latest_file = sorted(matching)[-1]
    content = brain.read_text(latest_file)
    return latest_file, content
