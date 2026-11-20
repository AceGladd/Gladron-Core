"""0-token deterministic forensic log slicer for pytest, mypy, ruff, tsc, vitest, eslint, and cargo."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

from pydantic import Field

from app.core.errors import PathEscapeError
from app.core.ids import sha256_hex
from app.core.paths import resolve_within
from app.core.redactor import get_redactor
from app.core.types import FrozenModel
from app.memory.context_builder import estimate_tokens

ToolHint = Literal["auto", "pytest", "mypy", "ruff", "tsc", "vitest", "eslint", "cargo"]

DEFAULT_MAX_SLICED_TOKENS: Final[int] = 900
DEFAULT_EXCERPT_RADIUS: Final[int] = 8
DEFAULT_MAX_FILE_BYTES: Final[int] = 500_000

# Deterministic tool regexes
_MYPY_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<file>[^\s:][^:\n]*\.pyi?):(?P<line>\d+)(?::\d+)?:\s*error:\s*(?P<msg>.+?)(?:\s+\[(?P<code>[^\]]+)\])?\s*$"
)
_RUFF_CONCISE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<file>[^\s:][^:\n]*\.pyi?):(?P<line>\d+):\d+:\s*(?P<code>[A-Z]{1,4}\d{3,4})\s+(?P<msg>.+)$"
)
_RUFF_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<code>[A-Z]{1,4}\d{3,4})\s+(?P<msg>.+)$"
)
_ARROW_LOC_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*-->\s*(?P<file>[^:\n]+):(?P<line>\d+)(?::\d+)?\s*$"
)
_TSC_PAREN_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<file>[^\s(][^(\n]*)\((?P<line>\d+),\d+\):\s*error\s+(?P<code>TS\d+):\s*(?P<msg>.+)$"
)
_TSC_COLON_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<file>[^\s:][^:\n]*):(?P<line>\d+):\d+\s*-\s*error\s+(?P<code>TS\d+):\s*(?P<msg>.+)$"
)
_CARGO_ERR_RE: Final[re.Pattern[str]] = re.compile(
    r"^error(?:\[(?P<code>E\d+)\])?:\s*(?P<msg>.+)$"
)
_ESLINT_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s+(?P<line>\d+):\d+\s+error\s+(?P<msg>.+?)\s{2,}(?P<code>[@a-zA-Z0-9_/-]+)\s*$"
)
_PYTEST_FAILED_SUMMARY_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:FAILED|ERROR)\s+(?P<file>[^\s:]+\.py)(?:::(?P<node>[^\s]+))?(?:\s+-\s+(?P<msg>.+))?$"
)
_PYTEST_TRACE_LOC_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<file>[^\s:][^:\n]*\.py):(?P<line>\d+):\s*(?:in\s+\S+|(?P<err>[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception).*))$"
)
_PY_FILE_TRACE_RE: Final[re.Pattern[str]] = re.compile(
    r'^\s*File\s+"(?P<file>[^"]+\.py)",\s+line\s+(?P<line>\d+)'
)
_VITEST_FAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:FAIL|\u00d7)\s+(?P<file>[^\s>]+\.[jt]sx?)\s*(?:>\s*(?P<msg>.+))?$"
)
_VITEST_LOC_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:\u276f|at\s+\S+\s+\()(?P<file>[^\s:()]+\.[jt]sx?):(?P<line>\d+):\d+\)?"
)

_HEX_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]+")
_MULTI_SPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_SYNTAX_IMPORT_KW: Final[tuple[str, ...]] = (
    "syntaxerror",
    "indentationerror",
    "importerror",
    "modulenotfounderror",
    "cannot find module",
    "unexpected token",
)


class SlicedDiagnostic(FrozenModel):
    """Single deduplicated, fingerprinted diagnostic extracted from raw verifier output."""

    tool: str = Field(min_length=1)
    file: str | None = None
    line: int | None = Field(default=None, ge=1)
    code: str | None = None
    message: str = Field(min_length=1)
    fingerprint: str = Field(min_length=8, max_length=64)
    severity_rank: int = Field(default=3, ge=0, le=3)
    excerpt: str | None = None


class SlicedLog(FrozenModel):
    """Compressed, token-bounded forensic failure slice."""

    diagnostics: list[SlicedDiagnostic] = Field(default_factory=list)
    fingerprints: list[str] = Field(default_factory=list)
    rendered: str = ""
    raw_tokens: int = Field(default=0, ge=0)
    sliced_tokens: int = Field(default=0, ge=0)
    reduction_pct: float = Field(default=0.0)
    truncated_count: int = Field(default=0, ge=0)


def _normalize_path_str(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip().strip('"').strip("'").replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


def _normalize_message(msg: str) -> str:
    redacted = get_redactor().redact(msg.strip())
    collapsed = _HEX_ADDR_RE.sub("0xHEX", redacted)
    return _MULTI_SPACE_RE.sub(" ", collapsed).strip()


def make_diagnostic_fingerprint(
    *,
    tool: str,
    file: str | None,
    line: int | None,
    code: str | None,
    message: str,
) -> str:
    """Return stable SHA-256 prefix uniquely identifying a normalized diagnostic."""
    norm_file = (_normalize_path_str(file) or "").lower()
    norm_msg = _normalize_message(message).lower()
    norm_code = (code or "").strip().lower()
    key = f"{tool.strip().lower()}|{norm_file}|{line or 0}|{norm_code}|{norm_msg}"
    return sha256_hex(key)[:16]


def _severity_rank(tool: str, code: str | None, message: str) -> int:
    """Rank diagnostics: 0=syntax/type/import, 1=test/assertion, 2=lint, 3=other."""
    lower_msg = message.lower()
    lower_tool = tool.lower()
    if any(kw in lower_msg for kw in _SYNTAX_IMPORT_KW):
        return 0
    if lower_tool in ("mypy", "tsc", "cargo"):
        return 0
    if lower_tool in ("pytest", "vitest"):
        return 1
    if lower_tool in ("ruff", "eslint"):
        if code and code.upper() in ("F821", "E999", "F401"):
            return 0 if code.upper() == "E999" else 2
        return 2
    return 3


def _read_source_excerpt(
    repo_root: Path | None,
    file_path: str | None,
    line: int | None,
    *,
    radius: int = DEFAULT_EXCERPT_RADIUS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> str | None:
    if repo_root is None or not file_path or line is None or line < 1:
        return None

    resolved_root = repo_root.resolve()
    candidates = [file_path]
    if not file_path.startswith(("backend/", "frontend/")):
        candidates.extend([f"backend/{file_path}", f"frontend/{file_path}"])

    target: Path | None = None
    for cand in candidates:
        try:
            resolved = resolve_within(cand, [resolved_root])
        except PathEscapeError:
            continue
        if resolved.is_file():
            target = resolved
            break

    if target is None:
        return None

    try:
        if target.stat().st_size > max_file_bytes:
            return None
        raw = target.read_bytes()
        if b"\x00" in raw:
            return None
        lines = raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None

    if not lines:
        return None
    clamped = min(len(lines), max(1, line))
    start = max(1, clamped - radius)
    end = min(len(lines), clamped + radius)
    rendered = [
        f"{'>' if ln == clamped else ' '} {ln:4d} | {lines[ln - 1]}"
        for ln in range(start, end + 1)
    ]
    return "\n".join(rendered)


def _extract_raw_diagnostics(
    raw_output: str,
    tool: ToolHint,
) -> list[tuple[str, str | None, int | None, str | None, str]]:
    """Parse raw tool output into (tool, file, line, code, message) tuples."""
    lines = raw_output.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    found: list[tuple[str, str | None, int | None, str | None, str]] = []
    want = tool.lower()

    active_eslint_file: str | None = None
    pending_ruff: tuple[str, str] | None = None
    pending_cargo: tuple[str | None, str] | None = None
    last_py_loc: tuple[str, int] | None = None
    last_vitest_file: str | None = None

    for idx, raw_line in enumerate(lines):
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            pending_ruff = None
            continue

        # 1. mypy
        if want in ("auto", "mypy"):
            m = _MYPY_RE.match(stripped)
            if m is not None:
                found.append(
                    ("mypy", m.group("file"), int(m.group("line")), m.group("code"), m.group("msg"))
                )
                continue

        # 2. ruff (concise and annotated)
        if want in ("auto", "ruff"):
            m = _RUFF_CONCISE_RE.match(stripped)
            if m is not None:
                found.append(
                    ("ruff", m.group("file"), int(m.group("line")), m.group("code"), m.group("msg"))
                )
                continue
            m_hdr = _RUFF_HEADER_RE.match(stripped)
            if m_hdr is not None:
                pending_ruff = (m_hdr.group("code"), m_hdr.group("msg"))
                continue
            if pending_ruff is not None:
                m_arr = _ARROW_LOC_RE.match(line)
                if m_arr is not None:
                    found.append(
                        (
                            "ruff",
                            m_arr.group("file"),
                            int(m_arr.group("line")),
                            pending_ruff[0],
                            pending_ruff[1],
                        )
                    )
                    pending_ruff = None
                    continue

        # 3. tsc
        if want in ("auto", "tsc"):
            m = _TSC_PAREN_RE.match(stripped) or _TSC_COLON_RE.match(stripped)
            if m is not None:
                found.append(
                    ("tsc", m.group("file"), int(m.group("line")), m.group("code"), m.group("msg"))
                )
                continue

        # 4. cargo / rustc
        if want in ("auto", "cargo"):
            m_ce = _CARGO_ERR_RE.match(stripped)
            if m_ce is not None:
                pending_cargo = (m_ce.group("code"), m_ce.group("msg"))
                continue
            if pending_cargo is not None:
                m_arr = _ARROW_LOC_RE.match(line)
                if m_arr is not None:
                    found.append(
                        (
                            "cargo",
                            m_arr.group("file"),
                            int(m_arr.group("line")),
                            pending_cargo[0],
                            pending_cargo[1],
                        )
                    )
                    pending_cargo = None
                    continue

        # 5. eslint
        if want in ("auto", "eslint"):
            if not line.startswith(" ") and stripped.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
                active_eslint_file = stripped
            else:
                m_es = _ESLINT_LINE_RE.match(line)
                if m_es is not None:
                    found.append(
                        (
                            "eslint",
                            active_eslint_file,
                            int(m_es.group("line")),
                            m_es.group("code"),
                            m_es.group("msg"),
                        )
                    )
                    continue

        # 6. pytest / Python tracebacks
        if want in ("auto", "pytest"):
            m_pyf = _PY_FILE_TRACE_RE.match(line)
            if m_pyf is not None:
                last_py_loc = (m_pyf.group("file"), int(m_pyf.group("line")))
                continue

            m_pt = _PYTEST_TRACE_LOC_RE.match(stripped)
            if m_pt is not None:
                last_py_loc = (m_pt.group("file"), int(m_pt.group("line")))
                if m_pt.group("err"):
                    found.append(
                        ("pytest", m_pt.group("file"), int(m_pt.group("line")), None, m_pt.group("err"))
                    )
                continue

            if stripped.startswith("E   "):
                err_text = stripped[4:].strip()
                if err_text:
                    loc_file, loc_line = last_py_loc if last_py_loc is not None else (None, None)
                    found.append(("pytest", loc_file, loc_line, None, err_text))
                continue

            m_pf = _PYTEST_FAILED_SUMMARY_RE.match(stripped)
            if m_pf is not None:
                node = m_pf.group("node")
                msg = m_pf.group("msg") or (f"Failed {node}" if node else "Test failed")
                loc_line = (
                    last_py_loc[1]
                    if (last_py_loc and last_py_loc[0].endswith(m_pf.group("file")))
                    else None
                )
                found.append(("pytest", m_pf.group("file"), loc_line, node, msg))
                continue

        # 7. vitest
        if want in ("auto", "vitest"):
            m_vf = _VITEST_FAIL_RE.match(line)
            if m_vf is not None:
                last_vitest_file = m_vf.group("file")
                if m_vf.group("msg"):
                    found.append(("vitest", last_vitest_file, None, None, m_vf.group("msg")))
                continue
            m_vl = _VITEST_LOC_RE.search(line)
            if m_vl is not None:
                prev_msg = lines[idx - 1].strip() if idx > 0 else "Vitest assertion failure"
                found.append(
                    (
                        "vitest",
                        m_vl.group("file"),
                        int(m_vl.group("line")),
                        None,
                        prev_msg or "Vitest failure",
                    )
                )
                continue

    if not found and raw_output.strip():
        # Deterministic fallback: keep up to 5 non-blank error-looking tail lines
        non_empty = [ln.strip() for ln in lines if ln.strip()]
        error_lines = [
            ln
            for ln in non_empty
            if any(tok in ln.lower() for tok in ("error", "fail", "exception", "traceback"))
        ]
        chosen = (error_lines or non_empty)[-5:]
        tool_name = tool if tool != "auto" else "generic"
        found.extend((tool_name, None, None, None, msg_line) for msg_line in chosen)

    return found


def _format_diagnostic_block(diag: SlicedDiagnostic, *, include_excerpt: bool = True) -> str:
    loc = diag.file or "<unknown>"
    if diag.line is not None:
        loc = f"{loc}:{diag.line}"
    code_part = f" [{diag.code}]" if diag.code else ""
    header = f"[{diag.tool}] {loc}{code_part}: {diag.message} (fp={diag.fingerprint})"
    if include_excerpt and diag.excerpt:
        return f"{header}\n```text\n{diag.excerpt}\n```"
    return header


def slice_verification_log(
    raw_output: str,
    *,
    tool: ToolHint = "auto",
    repo_root: Path | None = None,
    max_tokens: int = DEFAULT_MAX_SLICED_TOKENS,
    excerpt_radius: int = DEFAULT_EXCERPT_RADIUS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> SlicedLog:
    """Deterministically parse, deduplicate, enrich with ±8 lines, and cap raw logs to max_tokens."""
    raw_tokens = estimate_tokens(raw_output)
    if not raw_output.strip():
        return SlicedLog(raw_tokens=raw_tokens, sliced_tokens=0, reduction_pct=0.0)

    raw_items = _extract_raw_diagnostics(raw_output, tool)
    by_fp: dict[str, SlicedDiagnostic] = {}

    for item_tool, raw_file, line, code, raw_msg in raw_items:
        norm_file = _normalize_path_str(raw_file)
        norm_msg = _normalize_message(raw_msg)
        if not norm_msg:
            continue
        fp = make_diagnostic_fingerprint(
            tool=item_tool,
            file=norm_file,
            line=line,
            code=code,
            message=norm_msg,
        )
        rank = _severity_rank(item_tool, code, norm_msg)
        existing = by_fp.get(fp)
        if existing is not None and existing.severity_rank <= rank:
            continue

        excerpt = _read_source_excerpt(
            repo_root,
            norm_file,
            line,
            radius=excerpt_radius,
            max_file_bytes=max_file_bytes,
        )
        by_fp[fp] = SlicedDiagnostic(
            tool=item_tool,
            file=norm_file,
            line=line,
            code=code,
            message=norm_msg,
            fingerprint=fp,
            severity_rank=rank,
            excerpt=excerpt,
        )

    ordered = sorted(
        by_fp.values(),
        key=lambda d: (d.severity_rank, d.file or "~", d.line or 0, d.fingerprint),
    )

    kept: list[SlicedDiagnostic] = []
    rendered_blocks: list[str] = []
    used_tokens = 0
    truncated_count = 0

    for diag in ordered:
        block = _format_diagnostic_block(diag, include_excerpt=True)
        cost = estimate_tokens(block)
        if used_tokens + cost <= max_tokens:
            kept.append(diag)
            rendered_blocks.append(block)
            used_tokens += cost
            continue

        # Retry without excerpt if compact header still fits
        compact_block = _format_diagnostic_block(diag, include_excerpt=False)
        compact_cost = estimate_tokens(compact_block)
        if used_tokens + compact_cost <= max_tokens:
            kept.append(diag.model_copy(update={"excerpt": None}))
            rendered_blocks.append(compact_block)
            used_tokens += compact_cost
            continue

        # Always guarantee at least 1 diagnostic fits cleanly within max_tokens
        if not kept:
            max_chars = max(64, max_tokens * 4)
            trimmed = compact_block[:max_chars]
            kept.append(diag.model_copy(update={"excerpt": None}))
            rendered_blocks.append(trimmed)
            used_tokens = estimate_tokens(trimmed)
        else:
            truncated_count += 1

    if truncated_count > 0:
        footer = f"... ({truncated_count} additional lower-priority diagnostic(s) omitted)"
        if used_tokens + estimate_tokens(footer) <= max_tokens:
            rendered_blocks.append(footer)

    rendered = "\n\n".join(rendered_blocks).strip()
    sliced_tokens = estimate_tokens(rendered)
    reduction_pct = (
        round((1.0 - (sliced_tokens / raw_tokens)) * 100.0, 2) if raw_tokens > 0 else 0.0
    )

    return SlicedLog(
        diagnostics=kept,
        fingerprints=sorted({d.fingerprint for d in ordered}),
        rendered=rendered,
        raw_tokens=raw_tokens,
        sliced_tokens=sliced_tokens,
        reduction_pct=reduction_pct,
        truncated_count=truncated_count,
    )


def slice_multiple_logs(
    logs: Sequence[tuple[ToolHint, str]],
    *,
    repo_root: Path | None = None,
    max_tokens: int = DEFAULT_MAX_SLICED_TOKENS,
) -> SlicedLog:
    """Combine outputs from multiple tools into a single deduplicated, token-capped SlicedLog."""
    combined_raw = "\n".join(text for _, text in logs if text)
    if not combined_raw.strip():
        return SlicedLog()
    raw_tokens = estimate_tokens(combined_raw)
    all_diags: dict[str, SlicedDiagnostic] = {}
    for tool_hint, text in logs:
        if not text.strip():
            continue
        sub = slice_verification_log(
            text,
            tool=tool_hint,
            repo_root=repo_root,
            max_tokens=max_tokens * 2,
        )
        for diag in sub.diagnostics:
            prev = all_diags.get(diag.fingerprint)
            if prev is None or diag.severity_rank < prev.severity_rank:
                all_diags[diag.fingerprint] = diag

    ordered = sorted(
        all_diags.values(),
        key=lambda d: (d.severity_rank, d.file or "~", d.line or 0, d.fingerprint),
    )

    kept: list[SlicedDiagnostic] = []
    blocks: list[str] = []
    used = 0
    truncated = 0
    for diag in ordered:
        blk = _format_diagnostic_block(diag, include_excerpt=True)
        cost = estimate_tokens(blk)
        if used + cost <= max_tokens:
            kept.append(diag)
            blocks.append(blk)
            used += cost
            continue
        compact = _format_diagnostic_block(diag, include_excerpt=False)
        compact_cost = estimate_tokens(compact)
        if used + compact_cost <= max_tokens:
            kept.append(diag.model_copy(update={"excerpt": None}))
            blocks.append(compact)
            used += compact_cost
            continue
        truncated += 1

    if truncated > 0:
        footer = f"... ({truncated} additional lower-priority diagnostic(s) omitted)"
        if used + estimate_tokens(footer) <= max_tokens:
            blocks.append(footer)

    rendered = "\n\n".join(blocks).strip()
    sliced_tokens = estimate_tokens(rendered)
    reduction_pct = (
        round((1.0 - (sliced_tokens / raw_tokens)) * 100.0, 2) if raw_tokens > 0 else 0.0
    )
    return SlicedLog(
        diagnostics=kept,
        fingerprints=sorted(all_diags.keys()),
        rendered=rendered,
        raw_tokens=raw_tokens,
        sliced_tokens=sliced_tokens,
        reduction_pct=reduction_pct,
        truncated_count=truncated,
    )
