"""Model-routed multi-strategy code edit engine with Hashline, AST, str_replace & syntax guard (V8-P5)."""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.errors import PathEscapeError
from app.core.paths import resolve_within
from app.core.types import FrozenModel

__all__ = [
    "EditMode",
    "EditResult",
    "apply_edit",
    "line_tag",
    "render_hashlines",
    "select_edit_strategy",
]

EditMode = Literal["hashline", "symbol_replace", "str_replace", "whole_file"]

_BASE32_ALPHABET: Final[str] = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_WHOLE_FILE_MAX_LINES: Final[int] = 80
_MAX_DIFF_LINES: Final[int] = 40


class EditResult(FrozenModel):
    """Structured result of a model-routed `gladron_edit` operation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    path: str
    strategy_used: EditMode
    unified_diff: str = ""
    updated_anchors: list[str] = Field(default_factory=list)
    error: str | None = None
    syntax_reverted: bool = False


def select_edit_strategy(model_id: str, file_lines: int) -> EditMode:
    """Select optimal edit strategy by model family and file size."""
    if file_lines <= _WHOLE_FILE_MAX_LINES:
        return "whole_file"
    low = (model_id or "").strip().lower()
    if "claude" in low:
        return "str_replace"
    return "hashline"


def line_tag(line_text: str) -> str:
    """Compute deterministic 2-char base32 content tag for Hashline anchoring (`5#ZY:`)."""
    digest = hashlib.sha256(line_text.rstrip("\r\n").encode("utf-8")).digest()
    c1 = _BASE32_ALPHABET[digest[0] % len(_BASE32_ALPHABET)]
    c2 = _BASE32_ALPHABET[digest[1] % len(_BASE32_ALPHABET)]
    return f"{c1}{c2}"


def render_hashlines(text: str, *, start_line: int = 1) -> str:
    """Render lines prefixed with `<line_no>#<2char_tag>:` anchors."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    return "\n".join(f"{idx}#{line_tag(ln)}: {ln}" for idx, ln in enumerate(lines, start=start_line))


def _check_syntax(path: Path, text: str) -> str | None:
    """Validate Python/JSON syntax in memory; returns error message or None if valid."""
    suffix = path.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(text)
        except SyntaxError as exc:
            return f"Python SyntaxError at line {exc.lineno}, col {exc.offset}: {exc.msg}"
    elif suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return f"JSON SyntaxError at line {exc.lineno}, col {exc.colno}: {exc.msg}"
    return None


def _apply_hashline(
    orig_lines: list[str],
    payload: Mapping[str, object],
) -> tuple[list[str] | None, str | None]:
    raw_edits = payload.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        return None, "hashline mode requires non-empty `edits` list"

    new_lines = list(orig_lines)
    # Sort descending by start line so multi-hunk replacements preserve earlier line numbers
    parsed: list[tuple[int, int, str, str, list[str]]] = []
    for item in raw_edits:
        if not isinstance(item, Mapping):
            return None, "Each hashline edit must be an object"
        anchor = str(item.get("anchor") or item.get("start_anchor") or "").strip()
        if "#" not in anchor:
            return None, f"Invalid hashline anchor {anchor!r}; expected '<line>#<tag>'"
        ln_str, tag = anchor.split("#", 1)
        tag = tag.rstrip(":").strip().upper()
        if not ln_str.isdigit():
            return None, f"Invalid line number in anchor {anchor!r}"
        start_ln = int(ln_str)
        end_anchor = str(item.get("end_anchor") or anchor).strip()
        if "#" not in end_anchor:
            return None, f"Invalid end_anchor {end_anchor!r}"
        end_ln_str, end_tag = end_anchor.split("#", 1)
        end_tag = end_tag.rstrip(":").strip().upper()
        if not end_ln_str.isdigit():
            return None, f"Invalid end line number in anchor {end_anchor!r}"
        end_ln = int(end_ln_str)
        repl_text = str(item.get("replacement", ""))
        repl_lines = repl_text.replace("\r\n", "\n").splitlines() if repl_text else []
        parsed.append((start_ln, end_ln, tag, end_tag, repl_lines))

    for start_ln, end_ln, tag, end_tag, _ in parsed:
        if start_ln < 1 or end_ln < start_ln or end_ln > len(orig_lines):
            return None, f"Line range {start_ln}..{end_ln} out of bounds (file has {len(orig_lines)} lines)"
        actual_start = line_tag(orig_lines[start_ln - 1])
        if actual_start != tag:
            fresh = f"{start_ln}#{actual_start}: {orig_lines[start_ln - 1]}"
            return (
                None,
                f"Hashline mismatch at line {start_ln}: expected {tag}, got {actual_start}. Fresh: {fresh}",
            )
        actual_end = line_tag(orig_lines[end_ln - 1])
        if actual_end != end_tag:
            fresh = f"{end_ln}#{actual_end}: {orig_lines[end_ln - 1]}"
            return (
                None,
                f"Hashline mismatch at line {end_ln}: expected {end_tag}, got {actual_end}. Fresh: {fresh}",
            )

    for start_ln, end_ln, _t1, _t2, repl_lines in sorted(parsed, key=lambda x: x[0], reverse=True):
        new_lines[start_ln - 1 : end_ln] = repl_lines

    return new_lines, None


def _apply_symbol_replace(
    orig_text: str,
    payload: Mapping[str, object],
) -> tuple[str | None, str | None]:
    symbol = str(payload.get("symbol") or "").strip()
    replacement = str(payload.get("replacement") or "")
    if not symbol:
        return None, "symbol_replace requires non-empty `symbol`"
    try:
        tree = ast.parse(orig_text)
    except SyntaxError as exc:
        return None, f"Cannot AST-parse source for symbol_replace: {exc}"

    parts = symbol.split(".")
    target_node: ast.AST | None = None
    if len(parts) == 1:
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == parts[0]
            ):
                target_node = node
                break
    elif len(parts) == 2:
        cls_name, meth_name = parts
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == cls_name:
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == meth_name:
                        target_node = child
                        break

    if target_node is None:
        return None, f"Symbol {symbol!r} not found in AST"
    start_ln = getattr(target_node, "lineno", None)
    end_ln = getattr(target_node, "end_lineno", None)
    if not isinstance(start_ln, int) or not isinstance(end_ln, int):
        return None, f"AST span unavailable for symbol {symbol!r}"

    lines = orig_text.splitlines()
    repl_lines = replacement.replace("\r\n", "\n").splitlines()
    lines[start_ln - 1 : end_ln] = repl_lines
    return "\n".join(lines) + "\n", None


def _apply_str_replace(
    orig_text: str,
    payload: Mapping[str, object],
) -> tuple[str | None, str | None]:
    target = str(payload.get("target") or "").replace("\r\n", "\n")
    replacement = str(payload.get("replacement") or "").replace("\r\n", "\n")
    if not target:
        return None, "str_replace requires non-empty `target`"

    count = orig_text.count(target)
    if count == 0:
        return None, "str_replace target substring not found"
    if count > 1:
        match_lines: list[int] = []
        idx = 0
        while True:
            pos = orig_text.find(target, idx)
            if pos == -1:
                break
            match_lines.append(orig_text.count("\n", 0, pos) + 1)
            idx = pos + max(1, len(target))
        return None, f"Ambiguous str_replace target matched {count} times at lines {match_lines}"
    return orig_text.replace(target, replacement, 1), None


def apply_edit(
    repo_root: Path,
    rel_path: str,
    mode: EditMode,
    payload: Mapping[str, object],
    *,
    expected_model: str = "",
) -> EditResult:
    """Apply a safe, syntax-guarded, CRLF/BOM-preserving atomic edit inside `repo_root`."""
    _ = expected_model
    clean_rel = rel_path.strip().replace("\\", "/").lstrip("/")
    try:
        target_path = resolve_within(repo_root / clean_rel, [repo_root], must_exist=False)
    except PathEscapeError as exc:
        return EditResult(ok=False, path=clean_rel, strategy_used=mode, error=str(exc))

    existed = target_path.is_file()
    raw_bytes = target_path.read_bytes() if existed else b""
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    body_bytes = raw_bytes[3:] if has_bom else raw_bytes
    has_crlf = b"\r\n" in body_bytes
    orig_text = body_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    orig_had_syntax_err = _check_syntax(target_path, orig_text) is not None if existed else False

    new_text: str | None = None
    err: str | None = None

    if mode == "whole_file":
        if existed and len(orig_text.splitlines()) > _WHOLE_FILE_MAX_LINES:
            err = (
                f"whole_file mode restricted to files <= {_WHOLE_FILE_MAX_LINES} lines "
                f"(got {len(orig_text.splitlines())}); use hashline or str_replace."
            )
        else:
            new_text = str(payload.get("content", "")).replace("\r\n", "\n")
    elif not existed:
        err = f"File does not exist for {mode} edit: {clean_rel}"
    elif mode == "hashline":
        orig_lines = orig_text.splitlines()
        new_lines, err = _apply_hashline(orig_lines, payload)
        if new_lines is not None:
            trailing = "\n" if orig_text.endswith("\n") or not orig_text else ""
            new_text = "\n".join(new_lines) + trailing
    elif mode == "symbol_replace":
        new_text, err = _apply_symbol_replace(orig_text, payload)
    elif mode == "str_replace":
        new_text, err = _apply_str_replace(orig_text, payload)

    if err is not None or new_text is None:
        return EditResult(ok=False, path=clean_rel, strategy_used=mode, error=err or "Edit failed")

    # Inline AST / JSON syntax guard + automatic atomic revert (never write broken syntax!)
    if not orig_had_syntax_err:
        syntax_err = _check_syntax(target_path, new_text)
        if syntax_err is not None:
            return EditResult(
                ok=False,
                path=clean_rel,
                strategy_used=mode,
                error=f"Syntax guard reverted edit: {syntax_err}",
                syntax_reverted=True,
            )

    # Atomic write preserving CRLF vs LF and UTF-8 BOM
    encoded_str = new_text.replace("\n", "\r\n") if has_crlf else new_text
    out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + encoded_str.encode("utf-8")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_path.parent / f".{target_path.name}.tmp.{uuid.uuid4().hex}"
    tmp.write_bytes(out_bytes)
    tmp.replace(target_path)

    diff_lines = list(
        difflib.unified_diff(
            orig_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{clean_rel}",
            tofile=f"b/{clean_rel}",
            lineterm="",
        )
    )
    compact_diff = "\n".join(diff_lines[:_MAX_DIFF_LINES])
    if len(diff_lines) > _MAX_DIFF_LINES:
        compact_diff += f"\n... [{len(diff_lines) - _MAX_DIFF_LINES} diff lines omitted]"

    new_lines_list = new_text.splitlines()
    anchors = [f"{idx}#{line_tag(ln)}" for idx, ln in enumerate(new_lines_list[:20], start=1)]
    return EditResult(
        ok=True,
        path=clean_rel,
        strategy_used=mode,
        unified_diff=compact_diff,
        updated_anchors=anchors,
    )
