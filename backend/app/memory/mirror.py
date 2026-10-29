"""Mirror active project rules, directives, code-map, and tech-lock into target repository files."""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.core.enums import AdrStatus
from app.core.errors import ConfigError, NotFoundError, ValidationFailure
from app.core.paths import resolve_within
from app.memory.adr import AdrService
from app.memory.brain_store import BrainStore
from app.memory.context_builder import TRUNCATION_MARKER
from app.memory.rules import Rule, RulesStore, render_for_prompt

logger = logging.getLogger(__name__)

MARKER_BEGIN: Final[str] = "<!-- GLADRON:BEGIN generated-rules -->"
MARKER_END: Final[str] = "<!-- GLADRON:END generated-rules -->"
BLOCK_NOTE: Final[str] = (
    "<!-- Gladron Core regenerates this block (rules, code-map instructions, tech-lock summary). "
    "Do not edit between the markers. -->"
)
ALLOWED_TARGETS: Final[tuple[str, ...]] = (
    "AGENTS.md",
    ".agents/rules/gladron-rules.md",
)
STANDING_DIRECTIVES: Final[tuple[str, ...]] = (
    "Optimize for performance and memory.",
    "Secure by default; validate every input.",
    "Never write or print secrets.",
    "Tests are mandatory for every behavior.",
    "Consult the code map before reading or searching many files.",
    "Respect the accepted ADRs and the frozen contract.",
    "Use only the pinned versions of the tech lock.",
    "Never push; commit locally and write the handoff file.",
)

__all__ = [
    "ALLOWED_TARGETS",
    "BLOCK_NOTE",
    "MARKER_BEGIN",
    "MARKER_END",
    "STANDING_DIRECTIVES",
    "MirrorInputs",
    "MirrorWriter",
    "merge_block",
    "render_block",
]


@dataclass(frozen=True, slots=True)
class MirrorInputs:
    """Inputs required to render the generated mirror block."""

    rules: Sequence[Rule]
    codemap_text: str | None = None
    techlock_text: str | None = None
    adr_lines: Sequence[str] = ()


def _sanitize(text: str) -> str:
    """Strip markers and HTML comments so content cannot forge or prematurely close the block."""
    cleaned = text.replace(MARKER_BEGIN, "").replace(MARKER_END, "")
    return cleaned.replace("<!--", "").replace("-->", "")


def _cleanup_temp_file(tmp_path_str: str) -> None:
    """Safely remove a temporary file on write failure without masking primary exceptions."""
    try:
        Path(tmp_path_str).unlink(missing_ok=True)
    except OSError as err:
        logger.debug("Failed to remove temporary file %s: %s", tmp_path_str, err)


def render_block(inputs: MirrorInputs) -> str:
    """Render deterministic generated-rules block in LF format."""
    rules_body = _sanitize(render_for_prompt(inputs.rules))
    directives_body = "\n".join(f"- {_sanitize(d)}" for d in STANDING_DIRECTIVES)

    if not inputs.codemap_text or not inputs.codemap_text.strip():
        codemap_body = "No code map available; use normal search."
    else:
        cm_sanitized = _sanitize(inputs.codemap_text.strip())
        codemap_body = (
            cm_sanitized[:4000] + TRUNCATION_MARKER
            if len(cm_sanitized) > 4000
            else cm_sanitized
        )

    if not inputs.techlock_text or not inputs.techlock_text.strip():
        techlock_body = "No tech lock for this project."
    else:
        tl_sanitized = _sanitize(inputs.techlock_text.strip())
        techlock_body = (
            tl_sanitized[:4000] + TRUNCATION_MARKER
            if len(tl_sanitized) > 4000
            else tl_sanitized
        )

    sections: list[str] = [
        f"## Active rules\n{rules_body}",
        f"## Standing quality directives\n{directives_body}",
        f"## Code map\n{codemap_body}",
        f"## Tech lock\n{techlock_body}",
    ]

    if inputs.adr_lines:
        lines = inputs.adr_lines[:12]
        clean_lines = [_sanitize(line.strip()) for line in lines if line.strip()]
        if clean_lines:
            adr_body = "\n".join(clean_lines)
            sections.append(f"## Accepted architecture decisions\n{adr_body}")

    content = "\n\n".join(sections)
    return f"{MARKER_BEGIN}\n{BLOCK_NOTE}\n\n{content}\n{MARKER_END}\n"


def merge_block(existing: str, block: str) -> str:
    """Merge or replace the generated-rules block in existing file content."""
    is_crlf = "\r\n" in existing
    effective_block = (
        block.replace("\r\n", "\n").replace("\n", "\r\n")
        if is_crlf
        else block.replace("\r\n", "\n")
    )

    begin_count = existing.count(MARKER_BEGIN)
    end_count = existing.count(MARKER_END)

    if begin_count == 0 and end_count == 0:
        if not existing.strip():
            return effective_block
        sep = "\r\n\r\n" if is_crlf else "\n\n"
        return existing.rstrip("\r\n") + sep + effective_block

    if begin_count == 1 and end_count == 1:
        begin_idx = existing.find(MARKER_BEGIN)
        end_idx = existing.find(MARKER_END)
        if end_idx < begin_idx:
            msg = "MARKER_END appears before MARKER_BEGIN in existing content"
            raise ValidationFailure(msg)

        end_after = end_idx + len(MARKER_END)
        if effective_block.endswith("\r\n") and existing[end_after:].startswith("\r\n"):
            end_after += 2
        elif effective_block.endswith("\n") and existing[end_after:].startswith("\n"):
            end_after += 1

        prefix = existing[:begin_idx]
        suffix = existing[end_after:]
        return prefix + effective_block + suffix

    msg = (
        f"malformed marker block: found {begin_count} BEGIN marker(s) "
        f"and {end_count} END marker(s)"
    )
    raise ValidationFailure(msg)


class MirrorWriter:
    """Manages writing generated rules and directives to target repository files."""

    def __init__(
        self,
        *,
        repo_for: Callable[[str], Path],
        brain_for: Callable[[str], BrainStore],
        adrs: AdrService | None = None,
        targets: Sequence[str] = ("AGENTS.md",),
    ) -> None:
        for t in targets:
            if t not in ALLOWED_TARGETS:
                msg = f"Target '{t}' is not in ALLOWED_TARGETS: {ALLOWED_TARGETS}"
                raise ConfigError(msg)
        self._repo_for = repo_for
        self._brain_for = brain_for
        self._adrs = adrs
        self._targets = tuple(targets)

    def build_inputs(
        self,
        project_id: str,
        *,
        codemap_text: str | None = None,
        techlock_text: str | None = None,
    ) -> MirrorInputs:
        brain = self._brain_for(project_id)
        store = RulesStore(brain)
        active_rules = store.list_active(scopes=())
        adr_lines: list[str] = []
        if self._adrs is not None:
            accepted = self._adrs.list(project_id, status=AdrStatus.ACCEPTED)
            adr_lines.extend(f"{doc.key}: {doc.title}" for doc in accepted)
        return MirrorInputs(
            rules=active_rules,
            codemap_text=codemap_text,
            techlock_text=techlock_text,
            adr_lines=tuple(adr_lines),
        )

    def write(self, project_id: str, inputs: MirrorInputs) -> list[str]:
        repo = self._repo_for(project_id)
        if not repo.exists() or not repo.is_dir():
            msg = f"Repository root does not exist or is not a directory: {repo}"
            raise NotFoundError(msg)

        block = render_block(inputs)
        changed: list[str] = []

        for target in self._targets:
            target_path = resolve_within(repo / target, [repo])
            if target == "AGENTS.md":
                if target_path.exists():
                    existing = target_path.read_text(encoding="utf-8")
                    new_content = merge_block(existing, block)
                else:
                    new_content = merge_block("", block)
            elif target == ".agents/rules/gladron-rules.md":
                new_content = block
            else:
                msg = f"Unhandled target: {target}"
                raise ConfigError(msg)

            new_bytes = new_content.encode("utf-8")
            if target_path.exists():
                current_bytes = target_path.read_bytes()
                if current_bytes == new_bytes:
                    continue

            target_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_file = tempfile.mkstemp(
                dir=target_path.parent,
                prefix="mirror_",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(new_bytes)
                    f.flush()
                    os.fsync(f.fileno())
                Path(tmp_file).replace(target_path)
            except BaseException:
                _cleanup_temp_file(tmp_file)
                raise

            rel_posix = target_path.relative_to(repo).as_posix()
            changed.append(rel_posix)

        return changed
