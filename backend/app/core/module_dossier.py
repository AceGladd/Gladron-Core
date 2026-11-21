"""Deterministic ~160-token AST Module Dossiers for zero-token downstream handoffs (V7-P5)."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from app.memory.context_builder import estimate_tokens

__all__ = [
    "DEFAULT_DOSSIER_MAX_TOKENS",
    "build_module_dossier",
]

DEFAULT_DOSSIER_MAX_TOKENS: Final[int] = 160

_TS_EXPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?"
    r"(?:function|class|interface|type|const)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)


def _extract_python_exports(source: str) -> list[str]:
    exports: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return exports
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            exports.append(f"class {node.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            args = [a.arg for a in node.args.args if a.arg != "self"][:4]
            exports.append(f"def {node.name}({', '.join(args)})")
    return exports


def build_module_dossier(
    repo_root: Path,
    module_title: str,
    module_order: int,
    changed_files: Sequence[str],
    *,
    brain_root: Path | None = None,
    max_tokens: int = DEFAULT_DOSSIER_MAX_TOKENS,
) -> str:
    """Deterministically extract public exports/routes from changed_files in <= max_tokens (0 LLM tokens)."""
    lines: list[str] = [f"# Module {module_order} Dossier: {module_title}"]
    for raw in changed_files:
        rel = raw.strip().replace("\\", "/")
        fpath = repo_root / rel
        if not fpath.is_file():
            continue
        text = fpath.read_text(encoding="utf-8", errors="replace")
        exports = (
            _extract_python_exports(text)
            if rel.endswith(".py")
            else _TS_EXPORT_RE.findall(text)[:8]
        )
        summary = ", ".join(exports[:6]) if exports else "(module updated)"
        candidate = f"- `{rel}`: {summary}"
        if estimate_tokens("\n".join([*lines, candidate])) > max_tokens:
            break
        lines.append(candidate)

    dossier = "\n".join(lines) + "\n"
    if brain_root is not None:
        out_dir = brain_root / "dossiers"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"mod-{module_order}.md").write_text(dossier, encoding="utf-8", newline="\n")
    return dossier
