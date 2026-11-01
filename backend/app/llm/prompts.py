"""Worker task prompt compilation, verification, and GUI nudge generation."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import sha256_hex
from app.db.models_core import Module
from app.llm.forensic import ForensicLite, VerifiedForensic
from app.memory.context_builder import (
    ContextBuilder,
    ContextRequest,
    SectionReport,
    estimate_tokens,
)

__all__ = [
    "FIX_FOOTER",
    "LADDER_HEADERS",
    "NUDGE_TEMPLATE",
    "TASK_FOOTER",
    "TASK_HEADER",
    "TEMPLATE_VERSION",
    "CompiledPrompt",
    "FixReport",
    "Lesson",
    "PromptCompiler",
    "build_gui_nudge",
    "render_forensic",
]

TEMPLATE_VERSION: Final[str] = "v1"

TASK_HEADER: Final[str] = (
    "# TASK: Module {order_index} — {title}\n"
    "Attempt {attempt} of 5. Template {template}.\n"
)

TASK_FOOTER: Final[str] = (
    "## Your job\n"
    "Implement exactly this module and nothing else. "
    "Write complete, production-ready code: "
    "no placeholders (no TODO, no pass-only bodies, no NotImplementedError, no commented-out code). "
    "Add tests for every behavior. "
    "Run the project's checks locally and fix failures before committing. "
    "Respect the frozen contract, the accepted ADRs and the tech lock. "
    "Use the code map before reading many files. "
    "When finished: commit with the required message, write the handoff file, do NOT push, then stop.\n"
)

LADDER_HEADERS: Final[Mapping[int, str]] = {
    2: (
        "# FIX: Module {order_index} — {title}\n"
        "Attempt {attempt} of 5 — targeted fix. "
        "Only the failures below are in scope. "
        "Do not change interfaces that other modules use.\n"
    ),
    3: (
        "# FIX: Module {order_index} — {title}\n"
        "Attempt {attempt} of 5 — root-cause fix. "
        "The Brain analyzed the failure; follow the analysis and avoid the listed dead ends.\n"
    ),
    4: (
        "# RESTART: Module {order_index} — {title}\n"
        "Attempt {attempt} of 5 — clean restart. "
        "The branch was reset to the checkpoint. "
        "Start over, applying the lessons below.\n"
    ),
    5: (
        "# MINIMAL: Module {order_index} — {title}\n"
        "Attempt {attempt} of 5 — reduced scope. "
        "Deliver the smallest slice that satisfies the acceptance criteria. "
        "If you are blocked, call gladron_ask_brain instead of guessing.\n"
    ),
}

FIX_FOOTER: Final[str] = (
    "## Your job\n"
    "Fix ONLY what is described above. "
    "Keep existing behavior and tests intact; never delete, skip or weaken tests. "
    "Write complete code with no placeholders. "
    "Run the checks locally, commit with the required fix message, "
    "update the handoff file, do NOT push, then stop.\n"
)

NUDGE_TEMPLATE: Final[str] = (
    "Gladron task ready. "
    "Open the file {path} in this workspace, read it completely and execute it exactly. "
    "Do not push. "
    "When finished, write the handoff file named in the task and stop."
)


@dataclass(frozen=True, slots=True)
class Lesson:
    """Historical takeaway from a failed attempt."""

    attempt: int
    text: str


@dataclass(frozen=True, slots=True)
class FixReport:
    """Aggregated failure diagnostics, forensic findings, and guidance for fixes."""

    findings_markdown: str
    test_output_tail: str
    forensic: VerifiedForensic | ForensicLite | None
    lessons: tuple[Lesson, ...]
    do_not: tuple[str, ...]
    whisper: str | None
    preserve_note: str | None


@dataclass(frozen=True, slots=True)
class CompiledPrompt:
    """Fully assembled, audited prompt text ready for execution by a worker agent."""

    text: str
    sha256: str
    tokens: int
    template_version: str
    sections: tuple[SectionReport, ...]
    truncated_sections: tuple[str, ...]


class PromptCompiler:
    """Compiles worker task prompts with strict budget allocation and audit reports."""

    def __init__(
        self,
        *,
        builder: ContextBuilder,
        session_factory: sessionmaker[Session],
        template_version: str = TEMPLATE_VERSION,
    ) -> None:
        self._builder = builder
        self._session_factory = session_factory
        self.template_version = template_version

    def build_task_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int = 1,
        budget_tokens: int = 24000,
        scopes: Collection[str] = ("all",),
        explain_missing: bool = False,
        preflight_notes: Sequence[str] = (),
    ) -> CompiledPrompt:
        """Compile a full worker prompt for the given module under the token budget."""
        with self._session_factory() as session:
            module = session.scalar(
                select(Module).where(
                    Module.project_id == project_id,
                    Module.id == module_id,
                )
            )
            if module is None:
                raise NotFoundError(
                    f"Module {module_id!r} not found for project {project_id!r}",
                    details={"project_id": project_id, "module_id": module_id},
                )
            order_index = module.order_index
            title = module.title

        header = TASK_HEADER.format(
            order_index=order_index,
            title=title,
            attempt=attempt,
            template=self.template_version,
        )
        footer = TASK_FOOTER
        notes_str = (
            "\n\n## Brain notes (advisory)\n" + "\n".join(f"- {n}" for n in preflight_notes)
            if preflight_notes
            else ""
        )
        fixed_overhead = estimate_tokens(header + footer + notes_str)
        inner_budget = max(100, budget_tokens - fixed_overhead)

        request = ContextRequest(
            project_id=project_id,
            module_id=module_id,
            purpose="task",
            attempt=attempt,
            budget_tokens=inner_budget,
            extras={"scopes": tuple(scopes), "explain_missing": explain_missing},
        )
        built = self._builder.build(request)

        text = header + built.text + notes_str + "\n\n" + footer
        sha = sha256_hex(text.encode("utf-8"))
        tokens = estimate_tokens(text)
        truncated_sections = tuple(
            s.name for s in built.sections if s.truncated or s.dropped
        )

        return CompiledPrompt(
            text=text,
            sha256=sha,
            tokens=tokens,
            template_version=self.template_version,
            sections=built.sections,
            truncated_sections=truncated_sections,
        )

    def build_fix_prompt(
        self,
        project_id: str,
        module_id: str,
        *,
        attempt: int,
        ladder_level: int,
        report: FixReport,
        budget_tokens: int = 24000,
        scopes: Collection[str] = ("all",),
    ) -> CompiledPrompt:
        """Compile a fix prompt tailored to the specified ladder level and failure report."""
        if ladder_level not in (2, 3, 4, 5):
            raise ValidationFailure(
                f"ladder_level must be between 2 and 5, got {ladder_level}",
                details={"ladder_level": ladder_level},
            )

        with self._session_factory() as session:
            module = session.scalar(
                select(Module).where(
                    Module.project_id == project_id,
                    Module.id == module_id,
                )
            )
            if module is None:
                raise NotFoundError(
                    f"Module {module_id!r} not found for project {project_id!r}",
                    details={"project_id": project_id, "module_id": module_id},
                )
            order_index = module.order_index
            title = module.title

        header = LADDER_HEADERS[ladder_level].format(
            order_index=order_index,
            title=title,
            attempt=attempt,
        )
        if report.whisper is not None and report.whisper.strip():
            header += f"Human note: {report.whisper.strip()}\n"

        level_body = ""
        if ladder_level == 4:
            lesson_lines = [
                f"- Attempt {les.attempt}: {les.text[:300].strip()}"
                for les in report.lessons[:8]
            ]
            if lesson_lines:
                level_body = "\n\n## Lessons from attempts 1..n\n" + "\n".join(lesson_lines)
            else:
                level_body = "\n\n## Lessons from attempts 1..n\nNone recorded."
        elif ladder_level == 5:
            level_body = (
                "\n\n## Scope\n"
                "Implement only the acceptance criteria that can be satisfied with the smallest change; "
                "list any criterion you could not satisfy in the handoff open_questions."
            )

        preserve_body = (
            f"\n\n## Backward compatibility\n{report.preserve_note.strip()}"
            if report.preserve_note is not None and report.preserve_note.strip()
            else ""
        )

        extra_body = level_body + preserve_body
        fixed_overhead = estimate_tokens(header + extra_body + FIX_FOOTER)
        inner_budget = max(100, budget_tokens - fixed_overhead)

        if ladder_level == 4:
            findings_text = "(see lessons)"
            tail_text = "(see lessons)"
        else:
            findings_text = report.findings_markdown[:12000]
            tail_text = report.test_output_tail[-6000:]

        failure_dict: dict[str, object] = {
            "attempt": attempt,
            "findings_markdown": findings_text,
            "test_output_tail": tail_text,
            "forensic": render_forensic(report.forensic),
            "do_not": list(report.do_not),
            "human_whisper": report.whisper,
        }

        request = ContextRequest(
            project_id=project_id,
            module_id=module_id,
            purpose="fix",
            attempt=attempt,
            budget_tokens=inner_budget,
            extras={
                "scopes": tuple(scopes),
                "failure": failure_dict,
            },
        )
        built = self._builder.build(request)

        text = header + built.text + extra_body + "\n\n" + FIX_FOOTER
        sha = sha256_hex(text.encode("utf-8"))
        tokens = estimate_tokens(text)
        truncated_sections = tuple(
            s.name for s in built.sections if s.truncated or s.dropped
        )

        return CompiledPrompt(
            text=text,
            sha256=sha,
            tokens=tokens,
            template_version=self.template_version,
            sections=built.sections,
            truncated_sections=truncated_sections,
        )


def render_forensic(forensic: VerifiedForensic | ForensicLite | None) -> str | None:
    """Render structured forensic diagnosis into a human-readable markdown block."""
    if forensic is None:
        return None
    if isinstance(forensic, VerifiedForensic):
        analysis = forensic.analysis
        lines: list[str] = [
            f"Root cause: {analysis.root_cause}",
            f"Symptom: {analysis.symptom}",
            "Why chain:",
        ]
        for idx, step in enumerate(analysis.causal_chain, 1):
            lines.append(f"{idx}. {step}")
        lines.append("Evidence:")
        lines.extend(f"- {ev.file}:{ev.line} — {ev.snippet}" for ev in analysis.evidence)
        lines.append(f"Fix directive: {analysis.fix_directive}")
        return "\n".join(lines)
    files_str = ", ".join(forensic.files)
    symbols_str = ", ".join(forensic.failing_symbols)
    lines = [
        f"Summary: {forensic.summary}",
        f"Files: {files_str}",
        f"Symbols: {symbols_str}",
    ]
    return "\n".join(lines)


def build_gui_nudge(task_path: str) -> str:
    """Validate relative task path and build standard GUI nudge notification."""
    if not isinstance(task_path, str) or not task_path:
        raise ValidationFailure("task_path must be a non-empty string")
    if len(task_path) > 200:
        raise ValidationFailure("task_path must not exceed 200 characters")

    # Reject quotes
    if any(ch in task_path for ch in ('"', "'", "`")):
        raise ValidationFailure("task_path must not contain quote characters")

    # Reject control characters
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in task_path):
        raise ValidationFailure("task_path must not contain control characters")

    # Reject absolute paths (POSIX / or Windows \ or drive letter)
    if task_path.startswith("/") or task_path.startswith("\\"):
        raise ValidationFailure("task_path must be a relative path")
    if re.match(r"^[a-zA-Z]:", task_path):
        raise ValidationFailure("task_path must be a relative path without drive letter")

    # Reject directory traversal
    parts = [p for p in re.split(r"[\\/]", task_path) if p]
    if ".." in parts:
        raise ValidationFailure("task_path must not contain directory traversal ('..')")

    result = NUDGE_TEMPLATE.format(path=task_path)
    if len(result) >= 500:
        raise ValidationFailure("Nudge text must be under 500 characters")
    return result
