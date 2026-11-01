"""Worker task prompt compilation, verification, and GUI nudge generation."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError, ValidationFailure
from app.core.ids import sha256_hex
from app.db.models_core import Module
from app.memory.context_builder import (
    ContextBuilder,
    ContextRequest,
    SectionReport,
    estimate_tokens,
)

__all__ = [
    "NUDGE_TEMPLATE",
    "TASK_FOOTER",
    "TASK_HEADER",
    "TEMPLATE_VERSION",
    "CompiledPrompt",
    "PromptCompiler",
    "build_gui_nudge",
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

NUDGE_TEMPLATE: Final[str] = (
    "Gladron task ready. "
    "Open the file {path} in this workspace, read it completely and execute it exactly. "
    "Do not push. "
    "When finished, write the handoff file named in the task and stop."
)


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
