"""Adaptive surgical patcher: size/ratio policy, anchored SEARCH/REPLACE, AST guard, atomic commit."""

from __future__ import annotations

import ast
import difflib
import functools
import re
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, Literal

import tree_sitter
from pydantic import Field, field_validator

from app.codemap.builtin_ts import load_parsers
from app.core.errors import GladronError, PathEscapeError
from app.core.paths import resolve_within
from app.core.types import FrozenModel

PatchMode = Literal["search_replace", "full", "delete"]

_FILE_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r'^<<<FILE\s+path="([^"]+)"\s+mode="(search_replace|full|delete)">>>$'
)
_SEARCH_MARKER: Final[str] = "<<<SEARCH>>>"
_REPLACE_MARKER: Final[str] = "<<<REPLACE>>>"
_END_PATCH_MARKER: Final[str] = "<<<END_PATCH>>>"

_TS_EXT_TO_LANG: Final[Mapping[str, str]] = {
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "tsx",
    ".mjs": "javascript",
    ".cjs": "javascript",
}


class PatchApplyError(GladronError):
    """Raised when a patch block is malformed, ambiguous, or fails to match disk content."""

    code = "PATCH_APPLY_ERROR"

    def __init__(
        self,
        message: str,
        *,
        path: str = "",
        candidate_lines: Sequence[int] = (),
        snippet: str = "",
        details: Mapping[str, object] | None = None,
    ) -> None:
        merged: dict[str, object] = dict(details) if details else {}
        if path:
            merged["path"] = path
        if candidate_lines:
            merged["candidate_lines"] = list(candidate_lines)
        if snippet:
            merged["snippet"] = snippet
        super().__init__(message, details=merged)
        self.path: str = path
        self.candidate_lines: tuple[int, ...] = tuple(candidate_lines)
        self.snippet: str = snippet


class SyntaxValidationError(GladronError):
    """Raised when staged patched content fails Python AST or tree-sitter syntax validation."""

    code = "SYNTAX_VALIDATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        path: str,
        line: int | None = None,
        column: int | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        merged: dict[str, object] = dict(details) if details else {}
        merged["path"] = path
        if line is not None:
            merged["line"] = line
        if column is not None:
            merged["column"] = column
        super().__init__(message, details=merged)
        self.path: str = path
        self.line: int | None = line
        self.column: int | None = column


class PatchStrategyPolicy(FrozenModel):
    """Adaptive policy deciding between full file rewrite vs anchored SEARCH/REPLACE."""

    full_rewrite_max_lines: int = Field(default=150, ge=1)
    full_rewrite_min_change_ratio: float = Field(default=0.60, gt=0.0, le=1.0)

    def recommend_mode(
        self,
        existing_content: str | None,
        *,
        estimated_changed_lines: int = 0,
    ) -> Literal["full", "search_replace"]:
        """Recommend 'full' for new/small/heavily-changed files and 'search_replace' otherwise."""
        if existing_content is None:
            return "full"
        total_lines = len(existing_content.splitlines())
        if total_lines <= self.full_rewrite_max_lines:
            return "full"
        ratio = max(0, estimated_changed_lines) / total_lines
        if ratio >= self.full_rewrite_min_change_ratio:
            return "full"
        return "search_replace"


def select_patch_mode(
    *,
    existing_content: str | None,
    estimated_changed_lines: int = 0,
    policy: PatchStrategyPolicy | None = None,
) -> Literal["full", "search_replace"]:
    """Convenience wrapper applying PatchStrategyPolicy to recommend 'full' vs 'search_replace'."""
    active = policy if policy is not None else PatchStrategyPolicy()
    return active.recommend_mode(existing_content, estimated_changed_lines=estimated_changed_lines)


class SearchReplaceHunk(FrozenModel):
    """Single anchored exact-search replacement hunk."""

    search: str = Field(min_length=1)
    replace: str

    @field_validator("search")
    @classmethod
    def _validate_search_not_empty(cls, value: str) -> str:
        if not value:
            raise ValueError("search block must not be empty")
        return value


class FilePatch(FrozenModel):
    """Structured patch instruction for one repository-relative file."""

    path: str = Field(min_length=1)
    mode: PatchMode
    hunks: list[SearchReplaceHunk] = Field(default_factory=list)
    content: str | None = None


class PatchBatchResult(FrozenModel):
    """Summary of an atomically committed multi-file patch transaction."""

    applied_files: list[str]
    deleted_files: list[str]
    hunks_applied: int
    strategy_used: dict[str, PatchMode]


def parse_patch_blocks(text: str) -> list[FilePatch]:
    """Parse structured <<<FILE ...>>> ... <<<END_PATCH>>> blocks into FilePatch objects."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    patches: list[FilePatch] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx].strip()
        match = _FILE_HEADER_RE.match(line)
        if match is None:
            idx += 1
            continue

        rel_path = match.group(1).strip()
        raw_mode = match.group(2)
        mode: PatchMode
        if raw_mode == "search_replace":
            mode = "search_replace"
        elif raw_mode == "full":
            mode = "full"
        else:
            mode = "delete"

        idx += 1
        block_lines: list[str] = []
        found_end = False
        while idx < total:
            if lines[idx].strip() == _END_PATCH_MARKER:
                found_end = True
                idx += 1
                break
            block_lines.append(lines[idx])
            idx += 1

        if not found_end:
            raise PatchApplyError(
                f"Unclosed patch block for {rel_path!r}: missing {_END_PATCH_MARKER}",
                path=rel_path,
            )

        if mode == "delete":
            patches.append(FilePatch(path=rel_path, mode="delete"))
            continue

        if mode == "full":
            full_text = "\n".join(block_lines)
            if full_text and not full_text.endswith("\n"):
                full_text += "\n"
            patches.append(FilePatch(path=rel_path, mode="full", content=full_text))
            continue

        hunks = _parse_search_replace_hunks(rel_path, block_lines)
        if not hunks:
            raise PatchApplyError(
                f"Patch block for {rel_path!r} with mode='search_replace' contains no SEARCH/REPLACE hunks",
                path=rel_path,
            )
        patches.append(FilePatch(path=rel_path, mode="search_replace", hunks=hunks))

    if not patches:
        raise PatchApplyError("No valid <<<FILE ...>>> patch blocks found in input")
    return patches


def _parse_search_replace_hunks(rel_path: str, block_lines: Sequence[str]) -> list[SearchReplaceHunk]:
    hunks: list[SearchReplaceHunk] = []
    i = 0
    n = len(block_lines)
    while i < n:
        stripped = block_lines[i].strip()
        if not stripped:
            i += 1
            continue
        if stripped != _SEARCH_MARKER:
            raise PatchApplyError(
                f"Unexpected line in search_replace block for {rel_path!r}: expected {_SEARCH_MARKER}",
                path=rel_path,
            )
        i += 1
        search_lines: list[str] = []
        found_replace = False
        while i < n:
            if block_lines[i].strip() == _REPLACE_MARKER:
                found_replace = True
                i += 1
                break
            search_lines.append(block_lines[i])
            i += 1
        if not found_replace:
            raise PatchApplyError(
                f"Malformed hunk for {rel_path!r}: missing {_REPLACE_MARKER}",
                path=rel_path,
            )

        replace_lines: list[str] = []
        while i < n and block_lines[i].strip() != _SEARCH_MARKER:
            replace_lines.append(block_lines[i])
            i += 1

        search_text = "\n".join(search_lines)
        if not search_text:
            raise PatchApplyError(
                f"Empty SEARCH block in patch for {rel_path!r}",
                path=rel_path,
            )
        replace_text = "\n".join(replace_lines)
        hunks.append(SearchReplaceHunk(search=search_text, replace=replace_text))
    return hunks


def _format_disk_snippet(file_lines: Sequence[str], center_line_1based: int, radius: int = 2) -> str:
    """Return a bounded 5-line numbered snippet from disk around center_line_1based."""
    if not file_lines:
        return "(empty file)"
    total = len(file_lines)
    clamped = max(1, min(total, center_line_1based))
    start = max(1, clamped - radius)
    end = min(total, start + (radius * 2))
    start = max(1, end - (radius * 2))
    rendered: list[str] = []
    for ln in range(start, end + 1):
        marker = ">" if ln == clamped else " "
        rendered.append(f"{marker} {ln:4d} | {file_lines[ln - 1]}")
    return "\n".join(rendered)


def _find_exact_offsets(content: str, needle: str) -> list[int]:
    offsets: list[int] = []
    start = 0
    while True:
        pos = content.find(needle, start)
        if pos == -1:
            break
        offsets.append(pos)
        start = pos + 1
    return offsets


def _find_nearest_lines(file_lines: Sequence[str], search_lines: Sequence[str]) -> tuple[list[int], str]:
    """Use difflib ONLY for failure diagnostics to suggest nearest line numbers & 5-line snippet."""
    if not file_lines:
        return [], "(empty file)"
    win = max(1, len(search_lines))
    search_joined = "\n".join(line.strip() for line in search_lines)
    scored: list[tuple[float, int]] = []
    max_start = max(0, len(file_lines) - win)
    for start_idx in range(max_start + 1):
        chunk = "\n".join(line.strip() for line in file_lines[start_idx : start_idx + win])
        ratio = difflib.SequenceMatcher(None, search_joined, chunk).ratio()
        scored.append((ratio, start_idx + 1))
    scored.sort(key=lambda item: (-item[0], item[1]))
    top_lines = [line_no for _, line_no in scored[:3]]
    snippet = _format_disk_snippet(file_lines, top_lines[0])
    return top_lines, snippet


def _apply_single_hunk(content: str, hunk: SearchReplaceHunk, rel_path: str) -> str:
    """Apply one SEARCH/REPLACE hunk using strict 2-tier exact matching with zero fuzzy writes."""
    # Tier 1: Exact substring match occurring exactly once
    exact_offsets = _find_exact_offsets(content, hunk.search)
    if len(exact_offsets) == 1:
        pos = exact_offsets[0]
        return content[:pos] + hunk.replace + content[pos + len(hunk.search) :]

    norm_content = content.replace("\r\n", "\n").replace("\r", "\n")
    file_lines = norm_content.split("\n")

    if len(exact_offsets) > 1:
        line_nums = [content[:pos].count("\n") + 1 for pos in exact_offsets]
        snippet = _format_disk_snippet(file_lines, line_nums[0])
        raise PatchApplyError(
            f"Ambiguous SEARCH block in {rel_path!r}: matched {len(line_nums)} locations "
            f"at lines {line_nums}. Include more surrounding context.\n{snippet}",
            path=rel_path,
            candidate_lines=line_nums,
            snippet=snippet,
        )

    # Tier 2: Normalized LF + trailing-whitespace-stripped exact line match occurring once
    norm_search = hunk.search.replace("\r\n", "\n").replace("\r", "\n")
    norm_replace = hunk.replace.replace("\r\n", "\n").replace("\r", "\n")
    search_lines = norm_search.split("\n")
    replace_lines = norm_replace.split("\n")

    stripped_file = [ln.rstrip(" \t") for ln in file_lines]
    stripped_search = [ln.rstrip(" \t") for ln in search_lines]
    win = len(stripped_search)

    line_matches = [
        idx
        for idx in range(len(stripped_file) - win + 1)
        if stripped_file[idx : idx + win] == stripped_search
    ]

    if len(line_matches) == 1:
        start_idx = line_matches[0]
        updated_lines = [*file_lines[:start_idx], *replace_lines, *file_lines[start_idx + win :]]
        return "\n".join(updated_lines)

    if len(line_matches) > 1:
        line_nums = [idx + 1 for idx in line_matches]
        snippet = _format_disk_snippet(file_lines, line_nums[0])
        raise PatchApplyError(
            f"Ambiguous SEARCH block (normalized) in {rel_path!r}: matched {len(line_nums)} "
            f"locations at lines {line_nums}. Include more surrounding context.\n{snippet}",
            path=rel_path,
            candidate_lines=line_nums,
            snippet=snippet,
        )

    # Tier 3: Zero matches -> fail cleanly with nearest line hints & actual 5-line disk snippet
    nearest_lines, snippet = _find_nearest_lines(file_lines, search_lines)
    raise PatchApplyError(
        f"SEARCH block not found in {rel_path!r}. Nearest disk lines {nearest_lines}:\n{snippet}",
        path=rel_path,
        candidate_lines=nearest_lines,
        snippet=snippet,
    )


@functools.lru_cache(maxsize=1)
def _cached_ts_parsers() -> Mapping[str, tree_sitter.Parser]:
    return load_parsers()


def _find_first_ts_error(node: tree_sitter.Node) -> tuple[int, int] | None:
    if node.type == "ERROR" or node.is_missing:
        row, col = node.start_point
        return row + 1, col + 1
    for child in node.children:
        if child.has_error:
            found = _find_first_ts_error(child)
            if found is not None:
                return found
    return None


def validate_syntax(path: Path, content: str, *, display_path: str | None = None) -> None:
    """Validate Python via ast.parse and TS/TSX/JS/JSX via tree-sitter before writing to disk."""
    label = display_path or path.as_posix()
    suffix = path.suffix.lower()

    if suffix == ".py":
        try:
            ast.parse(content, filename=label)
        except SyntaxError as exc:
            line = exc.lineno
            col = exc.offset
            raise SyntaxValidationError(
                f"Python syntax error in {label}:{line}:{col}: {exc.msg}",
                path=label,
                line=line,
                column=col,
            ) from exc
        return

    ts_lang = _TS_EXT_TO_LANG.get(suffix)
    if ts_lang is not None:
        parsers = _cached_ts_parsers()
        parser = parsers.get(ts_lang) or parsers.get("tsx") or parsers.get("typescript")
        if parser is None:
            return
        tree = parser.parse(content.encode("utf-8"))
        if tree.root_node.has_error:
            loc = _find_first_ts_error(tree.root_node)
            line = loc[0] if loc is not None else 1
            col = loc[1] if loc is not None else 1
            raise SyntaxValidationError(
                f"Syntax error in {label}:{line}:{col} (tree-sitter {ts_lang} parse failed)",
                path=label,
                line=line,
                column=col,
            )


def _validate_target_path(repo_root: Path, rel_path: str) -> tuple[Path, str]:
    resolved_root = repo_root.resolve()
    target = resolve_within(rel_path, [resolved_root])
    if target == resolved_root:
        raise PathEscapeError(
            "Patch path must target a file, not the repository root",
            details={"path": rel_path},
        )
    norm_rel = target.relative_to(resolved_root).as_posix()
    return target, norm_rel


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.gladron_tmp_{uuid.uuid4().hex}"
    try:
        tmp_path.write_text(content, encoding="utf-8", newline="\n")
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def apply_patches(
    repo_root: Path,
    patches: Sequence[FilePatch],
    *,
    validate_ast: bool = True,
) -> PatchBatchResult:
    """Validate, syntax-check, and atomically commit a batch of FilePatch edits with full rollback."""
    if not patches:
        return PatchBatchResult(
            applied_files=[],
            deleted_files=[],
            hunks_applied=0,
            strategy_used={},
        )

    resolved_root = repo_root.resolve()
    # Stage all target contents in memory BEFORE touching disk
    staged: dict[Path, str | None] = {}
    display_names: dict[Path, str] = {}
    strategy_used: dict[str, PatchMode] = {}
    hunks_applied = 0

    for patch in patches:
        target, norm_rel = _validate_target_path(resolved_root, patch.path)
        display_names[target] = norm_rel
        strategy_used[norm_rel] = patch.mode

        if patch.mode == "delete":
            if target not in staged and not target.exists():
                raise PatchApplyError(f"Cannot delete non-existent file: {norm_rel}", path=norm_rel)
            staged[target] = None
            continue

        if patch.mode == "full":
            if patch.content is None:
                raise PatchApplyError(f"Full patch for {norm_rel!r} missing content", path=norm_rel)
            staged[target] = patch.content.replace("\r\n", "\n").replace("\r", "\n")
            continue

        # search_replace mode
        if not patch.hunks:
            raise PatchApplyError(f"search_replace patch for {norm_rel!r} has no hunks", path=norm_rel)

        if target in staged:
            current = staged[target]
            if current is None:
                raise PatchApplyError(
                    f"Cannot apply search_replace to deleted file {norm_rel!r}",
                    path=norm_rel,
                )
        else:
            if not target.is_file():
                raise PatchApplyError(
                    f"Target file does not exist for search_replace: {norm_rel}",
                    path=norm_rel,
                )
            current = target.read_text(encoding="utf-8")

        updated = current
        for hunk in patch.hunks:
            updated = _apply_single_hunk(updated, hunk, norm_rel)
            hunks_applied += 1
        staged[target] = updated

    # Pre-commit AST/syntax guard across ALL staged non-deleted files BEFORE writing a single byte
    if validate_ast:
        for target, new_content in staged.items():
            if new_content is not None:
                validate_syntax(target, new_content, display_path=display_names[target])

    # Snapshot originals in memory for atomic rollback on unexpected OS write error
    backups: dict[Path, bytes | None] = {}
    for target in staged:
        backups[target] = target.read_bytes() if target.is_file() else None

    written: list[Path] = []
    try:
        for target, new_content in staged.items():
            if new_content is None:
                target.unlink(missing_ok=True)
            else:
                _atomic_write_text(target, new_content)
            written.append(target)
    except OSError as exc:
        # Roll back all files written so far
        for rolled in reversed(written):
            orig = backups.get(rolled)
            if orig is None:
                rolled.unlink(missing_ok=True)
            else:
                rolled.parent.mkdir(parents=True, exist_ok=True)
                rolled.write_bytes(orig)
        raise PatchApplyError(f"Atomic patch commit failed and was rolled back: {exc}") from exc

    applied_files = sorted(display_names[p] for p, c in staged.items() if c is not None)
    deleted_files = sorted(display_names[p] for p, c in staged.items() if c is None)
    return PatchBatchResult(
        applied_files=applied_files,
        deleted_files=deleted_files,
        hunks_applied=hunks_applied,
        strategy_used=strategy_used,
    )


def apply_patch_text(
    repo_root: Path,
    patch_text: str,
    *,
    validate_ast: bool = True,
) -> PatchBatchResult:
    """Parse structured patch text and commit atomically into repo_root."""
    patches = parse_patch_blocks(patch_text)
    return apply_patches(repo_root, patches, validate_ast=validate_ast)
