"""Anti-over-pruning context packer: auto-expands local helpers, imported types, and 1-hop callers."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, Literal

import tree_sitter
from pydantic import Field

from app.codemap.builtin_ts import load_parsers
from app.codemap.provider import CodeGraph, EdgeKind
from app.codemap.skeleton import skeletonize_python
from app.codemap.skeleton_ts import skeletonize_ts
from app.codemap.symbol_tools import extract_symbol_slice
from app.core.errors import NotFoundError, PathEscapeError, ValidationFailure
from app.core.paths import resolve_within
from app.core.types import FrozenModel
from app.memory.context_builder import estimate_tokens

SliceKind = Literal[
    "target_symbol",
    "target_file_imports",
    "local_helper",
    "imported_type",
    "reverse_caller",
]

DEFAULT_CONTEXT_PACK_BUDGET: Final[int] = 6_000
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")


class ContextSlice(FrozenModel):
    """Single code slice included in the packed task context."""

    kind: SliceKind
    file: str
    symbol: str
    content: str
    tokens: int = Field(ge=0)


class ContextPackReport(FrozenModel):
    """Telemetry and rendered payload from anti-over-pruning context packing."""

    included_slices: list[ContextSlice] = Field(default_factory=list)
    auto_expanded_deps: list[str] = Field(default_factory=list)
    tokens_used: int = Field(default=0, ge=0)
    budget_tokens: int = Field(ge=1)
    truncated_count: int = Field(default=0, ge=0)
    rendered: str = ""


def _parse_python_module(source: str, rel_path: str) -> ast.Module | None:
    try:
        return ast.parse(source, filename=rel_path)
    except SyntaxError:
        return None


def _python_top_level_defs(tree: ast.Module) -> dict[str, ast.AST]:
    defs: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs[node.name] = node
    return defs


def _python_import_bindings(tree: ast.Module) -> dict[str, tuple[str, str]]:
    """Return mapping of local imported name -> (module_name, original_symbol_name)."""
    bindings: dict[str, tuple[str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                local = alias.asname or alias.name
                bindings[local] = (node.module, alias.name)
    return bindings


def _resolve_python_module_file(repo_root: Path, src_rel: str, module_name: str) -> str | None:
    rel_parts = module_name.split(".")
    candidates: list[Path] = [
        Path(*rel_parts).with_suffix(".py"),
        Path(*rel_parts) / "__init__.py",
    ]
    src_parent = Path(src_rel).parent
    if str(src_parent) != ".":
        candidates.append(src_parent / Path(*rel_parts).with_suffix(".py"))
    # Also check under backend/ when repository root is workspace root
    candidates.append(Path("backend") / Path(*rel_parts).with_suffix(".py"))
    candidates.append(Path("backend") / Path(*rel_parts) / "__init__.py")

    resolved_root = repo_root.resolve()
    for cand in candidates:
        try:
            full = resolve_within(cand, [resolved_root])
        except PathEscapeError:
            continue
        if full.is_file():
            return full.relative_to(resolved_root).as_posix()
    return None


def _extract_referenced_identifiers(body: str, *, is_python: bool) -> set[str]:
    if is_python:
        try:
            tree = ast.parse(body)
        except SyntaxError:
            return set(_IDENT_RE.findall(body))
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
        return names
    return set(_IDENT_RE.findall(body))


def _format_python_definition_or_signature(
    rel_path: str,
    source: str,
    symbol_name: str,
) -> str | None:
    """Return full class/model definition for types, or exact signature/body for functions."""
    lines = source.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    tree = _parse_python_module(source, rel_path)
    if tree is None:
        return None
    defs = _python_top_level_defs(tree)
    node = defs.get(symbol_name)
    if node is None:
        return None
    decorators = getattr(node, "decorator_list", ())
    start = min([getattr(node, "lineno", 1), *(d.lineno for d in decorators)])
    end = getattr(node, "end_lineno", start) or start
    if isinstance(node, ast.ClassDef):
        # Preserve full class fields/signatures for Pydantic/dataclass/Protocol/Enum definitions
        raw_cls = "\n".join(lines[start - 1 : end])
        if estimate_tokens(raw_cls) <= 450:
            return f"# Imported type {rel_path}:{start}-{end}\n{raw_cls}"
        skel = skeletonize_python(raw_cls)
        return f"# Imported type skeleton {rel_path}:{start}-{end}\n{skel.strip()}"

    raw_fn = "\n".join(lines[start - 1 : end])
    if estimate_tokens(raw_fn) <= 220:
        return f"# Helper/dependency {rel_path}:{start}-{end}\n{raw_fn}"
    skel = skeletonize_python(raw_fn)
    return f"# Dependency signature {rel_path}:{start}-{end}\n{skel.strip()}"


def _format_caller_signature(
    repo_root: Path,
    caller_file: str,
    caller_name: str,
    parsers: Mapping[str, tree_sitter.Parser],
) -> str | None:
    try:
        full = resolve_within(caller_file, [repo_root], must_exist=True)
    except (PathEscapeError, NotFoundError):
        return None
    if not full.is_file():
        return None
    src = full.read_text(encoding="utf-8", errors="replace")
    if caller_file.endswith(".py"):
        skel = skeletonize_python(src)
    elif caller_file.endswith((".ts", ".tsx", ".js", ".jsx")):
        lang = "tsx" if caller_file.endswith((".tsx", ".jsx")) else "typescript"
        skel = skeletonize_ts(src, parsers, language=lang)
    else:
        return None
    # Keep only matching lines around caller_name for ultra-compact caller signature
    skel_lines = skel.splitlines()
    for idx, line in enumerate(skel_lines):
        if caller_name in line:
            snippet = "\n".join(skel_lines[max(0, idx - 1) : min(len(skel_lines), idx + 3)])
            return f"# Caller {caller_file}::{caller_name}\n{snippet}"
    return None


def pack_task_context(
    repo_root: Path,
    *,
    targets: Sequence[tuple[str, str | None]],
    graph: CodeGraph | None = None,
    token_budget: int = DEFAULT_CONTEXT_PACK_BUDGET,
    parsers: Mapping[str, tree_sitter.Parser] | None = None,
) -> ContextPackReport:
    """Pack target slices + auto-expanded 1-hop local helpers, imported types, and reverse callers."""
    if token_budget < 100:
        raise ValidationFailure(f"token_budget must be >= 100, got {token_budget}")

    resolved_root = repo_root.resolve()
    parsers_map = parsers if parsers is not None else load_parsers()

    priority_slices: list[tuple[int, ContextSlice, str | None]] = []
    seen_keys: set[tuple[str, str]] = set()
    target_symbol_ids: set[str] = set()
    target_files: set[str] = set()

    # Stage 0: Target symbols / files (never drop target imports or class headers!)
    for raw_rel, symbol_name in targets:
        target_path = resolve_within(raw_rel, [resolved_root], must_exist=True)
        norm_rel = target_path.relative_to(resolved_root).as_posix()
        target_files.add(norm_rel)
        source = target_path.read_text(encoding="utf-8", errors="replace")
        is_py = norm_rel.endswith(".py")

        if symbol_name is not None:
            sym_slice = extract_symbol_slice(
                resolved_root,
                norm_rel,
                symbol_name,
                context_lines=0,
                parsers=parsers_map,
            )
            key = (norm_rel, symbol_name)
            if key not in seen_keys:
                seen_keys.add(key)
                priority_slices.append(
                    (
                        0,
                        ContextSlice(
                            kind="target_symbol",
                            file=norm_rel,
                            symbol=symbol_name,
                            content=sym_slice.rendered,
                            tokens=estimate_tokens(sym_slice.rendered),
                        ),
                        None,
                    )
                )
            referenced = _extract_referenced_identifiers(sym_slice.body, is_python=is_py)
            if graph is not None:
                for gsym in graph.find(symbol_name):
                    if gsym.file == norm_rel:
                        target_symbol_ids.add(gsym.id)
        else:
            key = (norm_rel, "<file>")
            if key not in seen_keys:
                seen_keys.add(key)
                per_file_cap = max(250, min(600, token_budget // max(1, len(targets))))
                raw_content = f"# Target file: {norm_rel}\n{source.strip()}"
                if estimate_tokens(raw_content) > per_file_cap:
                    if is_py:
                        skel = skeletonize_python(source).strip()
                    elif norm_rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
                        lang = "typescript" if norm_rel.endswith((".ts", ".tsx")) else "javascript"
                        skel = skeletonize_ts(source, parsers_map, language=lang).strip()
                    else:
                        skel = ""
                    if skel:
                        char_cap = per_file_cap * 4
                        trimmed_skel = skel[:char_cap].rstrip()
                        if len(skel) > char_cap:
                            trimmed_skel += "\n# ... (use read_file or gladron_slice for full body)"
                        content = f"# Target file skeleton: {norm_rel}\n{trimmed_skel}"
                    else:
                        char_cap = per_file_cap * 4
                        content = (
                            f"# Target file excerpt: {norm_rel}\n"
                            f"{source.strip()[:char_cap].rstrip()}\n"
                            "# ... (use read_file or gladron_slice for full body)"
                        )
                else:
                    content = raw_content
                priority_slices.append(
                    (
                        0,
                        ContextSlice(
                            kind="target_symbol",
                            file=norm_rel,
                            symbol="<file>",
                            content=content,
                            tokens=estimate_tokens(content),
                        ),
                        None,
                    )
                )
            referenced = _extract_referenced_identifiers(source, is_python=is_py)
            if graph is not None:
                for gsym in graph.symbols_in_file(norm_rel):
                    target_symbol_ids.add(gsym.id)

        # Stage 1 & 2 (Python AST): 1-hop local helpers + imported project types/functions
        if is_py:
            tree = _parse_python_module(source, norm_rel)
            if tree is not None:
                local_defs = _python_top_level_defs(tree)
                for ident in sorted(referenced):
                    if ident == symbol_name or (norm_rel, ident) in seen_keys:
                        continue
                    if ident in local_defs:
                        helper_text = _format_python_definition_or_signature(norm_rel, source, ident)
                        if helper_text:
                            seen_keys.add((norm_rel, ident))
                            priority_slices.append(
                                (
                                    1,
                                    ContextSlice(
                                        kind="local_helper",
                                        file=norm_rel,
                                        symbol=ident,
                                        content=helper_text,
                                        tokens=estimate_tokens(helper_text),
                                    ),
                                    f"{norm_rel}::{ident}",
                                )
                            )

                import_bindings = _python_import_bindings(tree)
                for ident in sorted(referenced):
                    if ident not in import_bindings:
                        continue
                    mod_name, orig_name = import_bindings[ident]
                    dep_file = _resolve_python_module_file(resolved_root, norm_rel, mod_name)
                    if dep_file is None or (dep_file, orig_name) in seen_keys:
                        continue
                    dep_source = (resolved_root / dep_file).read_text(encoding="utf-8", errors="replace")
                    dep_text = _format_python_definition_or_signature(dep_file, dep_source, orig_name)
                    if dep_text:
                        seen_keys.add((dep_file, orig_name))
                        priority_slices.append(
                            (
                                2,
                                ContextSlice(
                                    kind="imported_type",
                                    file=dep_file,
                                    symbol=orig_name,
                                    content=dep_text,
                                    tokens=estimate_tokens(dep_text),
                                ),
                                f"{dep_file}::{orig_name}",
                            )
                        )

        # Stage 2b (CodeGraph outgoing dependencies for any language)
        if graph is not None:
            for sid in sorted(target_symbol_ids):
                for edge in graph.outgoing(
                    sid,
                    kinds=(EdgeKind.CALLS, EdgeKind.REFERENCES, EdgeKind.INHERITS, EdgeKind.IMPORTS),
                ):
                    tgt_sym = graph.symbols.get(edge.target)
                    if tgt_sym is None or tgt_sym.file == norm_rel:
                        continue
                    dep_key = (tgt_sym.file, tgt_sym.name)
                    if dep_key in seen_keys:
                        continue
                    if tgt_sym.file.endswith(".py") and (resolved_root / tgt_sym.file).is_file():
                        dep_src = (resolved_root / tgt_sym.file).read_text(
                            encoding="utf-8", errors="replace"
                        )
                        dep_text = _format_python_definition_or_signature(
                            tgt_sym.file, dep_src, tgt_sym.name
                        )
                        if dep_text:
                            seen_keys.add(dep_key)
                            priority_slices.append(
                                (
                                    2,
                                    ContextSlice(
                                        kind="imported_type",
                                        file=tgt_sym.file,
                                        symbol=tgt_sym.name,
                                        content=dep_text,
                                        tokens=estimate_tokens(dep_text),
                                    ),
                                    f"{tgt_sym.file}::{tgt_sym.name}",
                                )
                            )

    # Stage 3: 1-hop reverse callers from CodeGraph (concise signatures)
    if graph is not None and target_symbol_ids:
        dep_ids = graph.dependents(target_symbol_ids, depth=1)
        for caller_id in sorted(dep_ids.keys()):
            caller_sym = graph.symbols.get(caller_id)
            if caller_sym is None or caller_sym.file in target_files:
                continue
            c_key = (caller_sym.file, caller_sym.name)
            if c_key in seen_keys:
                continue
            sig = _format_caller_signature(resolved_root, caller_sym.file, caller_sym.name, parsers_map)
            if sig:
                seen_keys.add(c_key)
                priority_slices.append(
                    (
                        3,
                        ContextSlice(
                            kind="reverse_caller",
                            file=caller_sym.file,
                            symbol=caller_sym.name,
                            content=sig,
                            tokens=estimate_tokens(sig),
                        ),
                        f"{caller_sym.file}::{caller_sym.name}",
                    )
                )

    # Pack slices by priority within token_budget
    priority_slices.sort(key=lambda item: (item[0], item[1].file, item[1].symbol))
    included: list[ContextSlice] = []
    auto_deps: list[str] = []
    used = 0
    truncated = 0

    for prio, slc, dep_label in priority_slices:
        # Enforce token_budget strictly (always allow first priority-0 slice even if tiny budget)
        if used + slc.tokens > token_budget and (prio > 0 or len(included) > 0):
            truncated += 1
            continue
        included.append(slc)
        used += slc.tokens
        if dep_label is not None:
            auto_deps.append(dep_label)

    rendered = "\n\n".join(slc.content for slc in included).strip()
    return ContextPackReport(
        included_slices=included,
        auto_expanded_deps=auto_deps,
        tokens_used=estimate_tokens(rendered),
        budget_tokens=token_budget,
        truncated_count=truncated,
        rendered=rendered,
    )
