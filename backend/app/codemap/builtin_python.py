"""Built-in multi-language AST/structural code graph indexer and primary provider."""

from __future__ import annotations

import ast
import json
import os
import posixpath
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

from app.codemap.provider import (
    CodeGraph,
    Confidence,
    Edge,
    EdgeKind,
    GraphSummary,
    ProbeResultTuple,
    QueryResult,
    Symbol,
    SymbolKind,
)
from app.core.errors import ExecError

SKIPPED_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        ".venv-spikes",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".hypothesis",
        "build",
        "dist",
        "target",
        "bin",
        "obj",
        ".output",
        ".wxt",
        ".cargo",
        ".vs",
        "graphify-out",
        ".gladron",
        ".gladron_brain",
        ".devbrain",
        "archive_refs",
        "assets_zed",
        "spikes",
        "audit",
        "docs",
        "playwright-report",
        "test-results",
        "coverage",
        "logs",
    }
)


def _is_skipped_dir(name: str) -> bool:
    """Return True for virtualenv, cache, build, or internal directories."""
    lowered = name.lower()
    return (
        name in SKIPPED_DIRS
        or lowered.startswith(".venv")
        or lowered.endswith("-venv")
        or lowered.startswith(".gladron")
    )


MAX_FILE_BYTES: Final[int] = 1_000_000
BUILTIN_SCHEMA_VERSION: Final[str] = "builtin-1"
BUILTIN_LIMITS_NOTE: Final[str] = (
    "builtin multi-language indexer (Python AST, TypeScript/JavaScript, Rust)"
)

_TS_JS_EXTENSIONS: Final[dict[str, str]] = {
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}
_TS_DECL_PATTERNS: Final[tuple[tuple[re.Pattern[str], SymbolKind, bool], ...]] = (
    (
        re.compile(
            r"^[ \t]*export\s+(?:default\s+)?(?:async\s+)?function\*?\s+([A-Za-z_$][A-Za-z0-9_$]*)"
        ),
        SymbolKind.FUNCTION,
        True,
    ),
    (
        re.compile(r"^(?:async\s+)?function\*?\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        SymbolKind.FUNCTION,
        True,
    ),
    (
        re.compile(r"^[ \t]*export\s+const\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        SymbolKind.VARIABLE,
        False,
    ),
    (
        re.compile(
            r"^[ \t]*export\s+(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)"
        ),
        SymbolKind.CLASS,
        True,
    ),
    (
        re.compile(r"^(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        SymbolKind.CLASS,
        True,
    ),
    (
        re.compile(r"^[ \t]*(?:export\s+)?interface\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        SymbolKind.INTERFACE,
        True,
    ),
    (
        re.compile(r"^[ \t]*(?:export\s+)?(?:const\s+)?enum\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        SymbolKind.TYPE,
        True,
    ),
    (
        re.compile(r"^[ \t]*(?:export\s+)?type\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:=|<)"),
        SymbolKind.TYPE,
        True,
    ),
)
_TS_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?m)^[ \t]*(?:import|export)\b[^;]*?\bfrom\s+["']([^"']+)["']|^[ \t]*import\s+["']([^"']+)["']"""
)
_RUST_FN_RE: Final[re.Pattern[str]] = re.compile(
    r'^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?'
    r'(?:(?:async|unsafe|const)\s+|extern\s+(?:"[^"]*"\s+)?)*'
    r"fn\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_RUST_STRUCT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_RUST_ENUM_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?enum\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_RUST_TRAIT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?trait\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_RUST_MOD_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;"
)
_RUST_USE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?use\s+([^;]+);"
)


def module_name_for(path: str) -> str:
    """Compute standard Python module dot-name from repo-relative POSIX path."""
    posix = path.replace("\\", "/").strip().lstrip("./")
    while posix.startswith("./"):
        posix = posix[2:]

    if posix.endswith("/__init__.py"):
        base = posix[:-12]
        return base.replace("/", ".")
    if posix == "__init__.py":
        return ""
    if posix.endswith(".py"):
        base = posix[:-3]
        return base.replace("/", ".")
    return posix.replace("/", ".")


def _collect_calls_in_body(node: ast.AST, out: list[ast.Call]) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        out.append(node)
    for child in ast.iter_child_nodes(node):
        _collect_calls_in_body(child, out)


def _find_calls(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for child in ast.iter_child_nodes(fn_node):
        _collect_calls_in_body(child, calls)
    return calls


def _find_brace_block_end(lines: Sequence[str], start_idx: int, *, brace_expected: bool) -> int:
    """Estimate 1-based inclusive end line for a JS/TS/Rust declaration."""
    depth = 0
    seen_open = False
    max_scan = min(len(lines), start_idx + 2_000)
    for idx in range(start_idx, max_scan):
        line = lines[idx]
        code = line.split("//", 1)[0]
        opens = code.count("{")
        closes = code.count("}")
        if opens > 0:
            seen_open = True
        depth += opens - closes
        if seen_open and depth <= 0:
            return idx + 1
        if not seen_open and (";" in code or (not brace_expected and idx > start_idx)):
            return idx + 1
        if not seen_open and not brace_expected and idx - start_idx >= 5:
            return start_idx + 1
    return max(start_idx + 1, min(len(lines), start_idx + 1))


def _unique_symbol_id(rel_path: str, name: str, lineno: int, used_ids: set[str]) -> str:
    base = f"{rel_path}::{name}"
    if base not in used_ids:
        used_ids.add(base)
        return base
    fallback = f"{base}@L{lineno}"
    used_ids.add(fallback)
    return fallback


def _is_ts_component_or_fn(name: str, line: str) -> bool:
    if name and name[0].isupper():
        return True
    markers = ("=>", "function(", "function (", "memo(", "forwardRef(")
    return any(marker in line for marker in markers)


def _parse_ts_js_file(
    rel_path: str,
    content: str,
    language: str,
) -> tuple[Symbol, list[Symbol], list[str]]:
    """Extract FILE, function, component, class, interface, and type symbols plus ES imports."""
    lines = content.splitlines()
    total_lines = len(lines) or 1
    file_id = f"{rel_path}::__file__"
    used_ids: set[str] = {file_id}
    file_sym = Symbol(
        id=file_id,
        name=Path(rel_path).name,
        qualified_name=rel_path,
        kind=SymbolKind.FILE,
        file=rel_path,
        line_start=1,
        line_end=total_lines,
        language=language,
    )
    decls: list[Symbol] = []
    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*"):
            continue
        matched_kind: SymbolKind | None = None
        matched_name: str | None = None
        brace_expected = True
        for pattern, kind, expects_brace in _TS_DECL_PATTERNS:
            match = pattern.match(line)
            if match:
                matched_name = match.group(1)
                if kind == SymbolKind.VARIABLE:
                    snippet = "\n".join(lines[idx : min(len(lines), idx + 4)])
                    matched_kind = (
                        SymbolKind.FUNCTION
                        if _is_ts_component_or_fn(matched_name, snippet)
                        else SymbolKind.VARIABLE
                    )
                    brace_expected = "{" in snippet
                else:
                    matched_kind = kind
                    brace_expected = expects_brace
                break
        if matched_kind is None or matched_name is None:
            continue
        lineno = idx + 1
        end_line = _find_brace_block_end(lines, idx, brace_expected=brace_expected)
        sym_id = _unique_symbol_id(rel_path, matched_name, lineno, used_ids)
        decls.append(
            Symbol(
                id=sym_id,
                name=matched_name,
                qualified_name=matched_name,
                kind=matched_kind,
                file=rel_path,
                line_start=lineno,
                line_end=end_line,
                language=language,
            )
        )

    imports: list[str] = []
    for m in _TS_IMPORT_RE.finditer(content):
        spec = m.group(1) or m.group(2)
        if spec:
            imports.append(spec)
    return file_sym, decls, imports


def _parse_rust_file(
    rel_path: str,
    content: str,
) -> tuple[Symbol, list[Symbol], list[tuple[str, str]]]:
    """Extract FILE, fn, and struct symbols plus mod/use imports from Rust source."""
    lines = content.splitlines()
    total_lines = len(lines) or 1
    file_id = f"{rel_path}::__file__"
    used_ids: set[str] = {file_id}
    file_sym = Symbol(
        id=file_id,
        name=Path(rel_path).name,
        qualified_name=rel_path,
        kind=SymbolKind.FILE,
        file=rel_path,
        line_start=1,
        line_end=total_lines,
        language="rust",
    )
    decls: list[Symbol] = []
    refs: list[tuple[str, str]] = []
    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*"):
            continue
        fn_match = _RUST_FN_RE.match(line)
        if fn_match:
            name = fn_match.group(1)
            lineno = idx + 1
            decls.append(
                Symbol(
                    id=_unique_symbol_id(rel_path, name, lineno, used_ids),
                    name=name,
                    qualified_name=name,
                    kind=SymbolKind.FUNCTION,
                    file=rel_path,
                    line_start=lineno,
                    line_end=_find_brace_block_end(lines, idx, brace_expected=True),
                    language="rust",
                )
            )
            continue
        struct_match = _RUST_STRUCT_RE.match(line)
        if struct_match:
            name = struct_match.group(1)
            lineno = idx + 1
            decls.append(
                Symbol(
                    id=_unique_symbol_id(rel_path, name, lineno, used_ids),
                    name=name,
                    qualified_name=name,
                    kind=SymbolKind.CLASS,
                    file=rel_path,
                    line_start=lineno,
                    line_end=_find_brace_block_end(lines, idx, brace_expected=True),
                    language="rust",
                )
            )
            continue
        enum_match = _RUST_ENUM_RE.match(line)
        if enum_match:
            name = enum_match.group(1)
            lineno = idx + 1
            decls.append(
                Symbol(
                    id=_unique_symbol_id(rel_path, name, lineno, used_ids),
                    name=name,
                    qualified_name=name,
                    kind=SymbolKind.TYPE,
                    file=rel_path,
                    line_start=lineno,
                    line_end=_find_brace_block_end(lines, idx, brace_expected=True),
                    language="rust",
                )
            )
            continue
        trait_match = _RUST_TRAIT_RE.match(line)
        if trait_match:
            name = trait_match.group(1)
            lineno = idx + 1
            decls.append(
                Symbol(
                    id=_unique_symbol_id(rel_path, name, lineno, used_ids),
                    name=name,
                    qualified_name=name,
                    kind=SymbolKind.INTERFACE,
                    file=rel_path,
                    line_start=lineno,
                    line_end=_find_brace_block_end(lines, idx, brace_expected=True),
                    language="rust",
                )
            )
            continue
        mod_match = _RUST_MOD_RE.match(line)
        if mod_match:
            refs.append(("mod", mod_match.group(1)))
            continue
        use_match = _RUST_USE_RE.match(line)
        if use_match:
            refs.append(("use", use_match.group(1).strip()))
    return file_sym, decls, refs


def _resolve_ts_import(
    source_rel: str,
    spec: str,
    file_ids_by_rel: Mapping[str, str],
) -> str | None:
    """Resolve relative or `@/` ES module specifier to an indexed file symbol ID."""
    base_dir = posixpath.dirname(source_rel)
    candidates_base: list[str] = []
    if spec.startswith("."):
        joined = posixpath.normpath(posixpath.join(base_dir, spec))
        candidates_base.append(joined)
    elif spec.startswith("@/"):
        sub = spec[2:].lstrip("/")
        if "/" in source_rel:
            src_root = source_rel.split("/src/", 1)[0]
            prefix = f"{src_root}/src" if "/src/" in source_rel else "src"
            candidates_base.append(posixpath.normpath(f"{prefix}/{sub}"))
        candidates_base.append(posixpath.normpath(f"src/{sub}"))
    else:
        return None

    exts = (
        "",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        "/index.ts",
        "/index.tsx",
        "/index.js",
        "/index.jsx",
        "/index.mjs",
    )
    for base in candidates_base:
        for ext in exts:
            cand = f"{base}{ext}"
            if cand in file_ids_by_rel:
                return file_ids_by_rel[cand]
    return None


def _rust_crate_src_root(rel_path: str) -> str:
    if "/src/" in rel_path:
        return rel_path.split("/src/", 1)[0] + "/src"
    if rel_path.startswith("src/"):
        return "src"
    return posixpath.dirname(rel_path)


def _resolve_rust_ref(
    source_rel: str,
    ref_kind: str,
    ref_val: str,
    file_ids_by_rel: Mapping[str, str],
) -> list[str]:
    """Resolve Rust `mod` or `use` reference to indexed Rust file symbol IDs."""
    cur_dir = posixpath.dirname(source_rel)
    stem = Path(source_rel).stem
    targets: list[str] = []

    def _lookup_mod(parent_dir: str, mod_name: str) -> str | None:
        prefix = f"{parent_dir}/" if parent_dir else ""
        for cand in (f"{prefix}{mod_name}.rs", f"{prefix}{mod_name}/mod.rs"):
            if cand in file_ids_by_rel:
                return file_ids_by_rel[cand]
        return None

    if ref_kind == "mod":
        mod_parent = cur_dir if stem in ("main", "lib", "mod") else (f"{cur_dir}/{stem}" if cur_dir else stem)
        hit = _lookup_mod(mod_parent, ref_val)
        if hit:
            targets.append(hit)
        return targets

    cleaned = ref_val.split("{", 1)[0].split(" as ", 1)[0].strip().rstrip(":*")
    parts = [p.strip() for p in cleaned.split("::") if p.strip()]
    if not parts:
        return targets
    head = parts[0]
    if head == "crate" and len(parts) >= 2:
        root_dir = _rust_crate_src_root(source_rel)
        hit = _lookup_mod(root_dir, parts[1])
        if hit:
            targets.append(hit)
    elif head == "self" and len(parts) >= 2:
        mod_parent = cur_dir if stem in ("main", "lib", "mod") else (f"{cur_dir}/{stem}" if cur_dir else stem)
        hit = _lookup_mod(mod_parent, parts[1])
        if hit:
            targets.append(hit)
    elif head == "super" and len(parts) >= 2:
        parent_dir = posixpath.dirname(cur_dir) if stem in ("main", "lib", "mod") else cur_dir
        hit = _lookup_mod(parent_dir, parts[1])
        if hit:
            targets.append(hit)
    else:
        for rel, fid in file_ids_by_rel.items():
            if rel.endswith(f"/{head}.rs") or rel == f"{head}.rs" or rel.endswith(f"/{head}/mod.rs"):
                targets.append(fid)
                break
    return targets


def index_python_repo(repo: Path, files: Sequence[str] | None = None) -> CodeGraph:
    """Index Python, TypeScript/JavaScript, and Rust source files in repository."""
    notes: list[str] = []
    py_files: list[tuple[Path, str]] = []
    ts_js_files: list[tuple[Path, str, str]] = []
    rust_files: list[tuple[Path, str]] = []

    def _classify_file(full_p: Path, rel_posix: str) -> None:
        ext = full_p.suffix.lower()
        if ext == ".py":
            py_files.append((full_p, rel_posix))
        elif ext in _TS_JS_EXTENSIONS:
            ts_js_files.append((full_p, rel_posix, _TS_JS_EXTENSIONS[ext]))
        elif ext == ".rs":
            rust_files.append((full_p, rel_posix))

    if files is None:
        for root, dirs, filenames in os.walk(repo):
            dirs[:] = [d for d in dirs if not _is_skipped_dir(d)]
            for f in filenames:
                full_p = Path(root) / f
                ext = full_p.suffix.lower()
                if ext == ".py" or ext in _TS_JS_EXTENSIONS or ext == ".rs":
                    try:
                        if full_p.stat().st_size <= MAX_FILE_BYTES:
                            rel_posix = full_p.relative_to(repo).as_posix()
                            _classify_file(full_p, rel_posix)
                    except OSError:
                        notes.append(f"stat error: {full_p}")
    else:
        for rel in files:
            full_p = repo / rel
            if full_p.is_file():
                ext = full_p.suffix.lower()
                if ext == ".py" or ext in _TS_JS_EXTENSIONS or ext == ".rs":
                    try:
                        if full_p.stat().st_size <= MAX_FILE_BYTES:
                            rel_posix = full_p.relative_to(repo).as_posix()
                            _classify_file(full_p, rel_posix)
                    except OSError:
                        notes.append(f"stat error: {rel}")

    py_files.sort(key=lambda t: t[1])
    ts_js_files.sort(key=lambda t: t[1])
    rust_files.sort(key=lambda t: t[1])

    symbols: list[Symbol] = []
    parsed_trees: dict[str, ast.Module] = {}
    module_map: dict[str, str] = {}  # module_name -> rel_path

    for full_path, rel_path in py_files:
        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        try:
            tree = ast.parse(content, filename=rel_path)
            parsed_trees[rel_path] = tree
        except SyntaxError:
            notes.append(f"syntax error: {rel_path}")
            continue

        mod_name = module_name_for(rel_path)
        if mod_name:
            module_map[mod_name] = rel_path
        else:
            module_map["__init__"] = rel_path

        file_id = f"{rel_path}::{mod_name}"
        total_lines = len(content.splitlines()) or 1
        file_sym = Symbol(
            id=file_id,
            name=mod_name,
            qualified_name=mod_name,
            kind=SymbolKind.FILE,
            file=rel_path,
            line_start=1,
            line_end=total_lines,
            language="python",
        )
        symbols.append(file_sym)

        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                cls_name = stmt.name
                cls_id = f"{rel_path}::{cls_name}"
                cls_sym = Symbol(
                    id=cls_id,
                    name=cls_name,
                    qualified_name=cls_name,
                    kind=SymbolKind.CLASS,
                    file=rel_path,
                    line_start=stmt.lineno,
                    line_end=stmt.end_lineno,
                    language="python",
                )
                symbols.append(cls_sym)

                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        m_name = item.name
                        m_qual = f"{cls_name}.{m_name}"
                        m_id = f"{rel_path}::{m_qual}"
                        m_sym = Symbol(
                            id=m_id,
                            name=m_name,
                            qualified_name=m_qual,
                            kind=SymbolKind.METHOD,
                            file=rel_path,
                            line_start=item.lineno,
                            line_end=item.end_lineno,
                            language="python",
                        )
                        symbols.append(m_sym)

            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_name = stmt.name
                fn_id = f"{rel_path}::{fn_name}"
                fn_sym = Symbol(
                    id=fn_id,
                    name=fn_name,
                    qualified_name=fn_name,
                    kind=SymbolKind.FUNCTION,
                    file=rel_path,
                    line_start=stmt.lineno,
                    line_end=stmt.end_lineno,
                    language="python",
                )
                symbols.append(fn_sym)

    symbols_by_id: dict[str, Symbol] = {s.id: s for s in symbols}
    edges: list[Edge] = []

    for s in symbols:
        if s.kind == SymbolKind.CLASS or s.kind == SymbolKind.FUNCTION:
            # File -> Class / Function
            mod_name = module_name_for(s.file)
            file_id = f"{s.file}::{mod_name}"
            if file_id in symbols_by_id:
                edges.append(
                    Edge(
                        source=file_id,
                        target=s.id,
                        kind=EdgeKind.CONTAINS,
                        confidence=Confidence.EXTRACTED,
                        provenance="builtin",
                    )
                )
        elif s.kind == SymbolKind.METHOD and s.qualified_name and "." in s.qualified_name:
            # Class -> Method
            cls_name, _, _ = s.qualified_name.partition(".")
            cls_id = f"{s.file}::{cls_name}"
            if cls_id in symbols_by_id:
                edges.append(
                    Edge(
                        source=cls_id,
                        target=s.id,
                        kind=EdgeKind.CONTAINS,
                        confidence=Confidence.EXTRACTED,
                        provenance="builtin",
                    )
                )

    # Global lookup tables for simple name fallback
    classes_by_name: dict[str, list[Symbol]] = {}
    functions_by_name: dict[str, list[Symbol]] = {}
    for s in symbols:
        if s.kind == SymbolKind.CLASS:
            classes_by_name.setdefault(s.name, []).append(s)
        elif s.kind in (SymbolKind.FUNCTION, SymbolKind.METHOD):
            functions_by_name.setdefault(s.name, []).append(s)

    for rel_path, tree in parsed_trees.items():
        mod_name = module_name_for(rel_path)
        file_id = f"{rel_path}::{mod_name}"

        # Per-file imported symbols mapping: alias/name -> (target_module, target_symbol_name)
        file_imports: dict[str, tuple[str, str]] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target_mod = alias.name
                    asname = alias.asname or target_mod
                    file_imports[asname] = (target_mod, "")
                    if target_mod in module_map:
                        target_file = module_map[target_mod]
                        target_file_id = f"{target_file}::{module_name_for(target_file)}"
                        edges.append(
                            Edge(
                                source=file_id,
                                target=target_file_id,
                                kind=EdgeKind.IMPORTS,
                                confidence=Confidence.EXTRACTED,
                                provenance="builtin",
                            )
                        )

            elif isinstance(node, ast.ImportFrom):
                level = node.level
                if level == 0:
                    base_mod = node.module or ""
                else:
                    pkg_parts = mod_name.split(".")[:-1] if "." in mod_name else []
                    if level - 1 <= len(pkg_parts):
                        prefix_len = len(pkg_parts) - (level - 1)
                        prefix_parts = pkg_parts[:prefix_len] if (level - 1) > 0 else pkg_parts
                        if node.module:
                            base_mod = (
                                ".".join([*prefix_parts, node.module])
                                if prefix_parts
                                else node.module
                            )
                        else:
                            base_mod = ".".join(prefix_parts)
                    else:
                        base_mod = node.module or ""

                if base_mod in module_map:
                    target_file = module_map[base_mod]
                    target_file_id = f"{target_file}::{module_name_for(target_file)}"
                    edges.append(
                        Edge(
                            source=file_id,
                            target=target_file_id,
                            kind=EdgeKind.IMPORTS,
                            confidence=Confidence.EXTRACTED,
                            provenance="builtin",
                        )
                    )
                    for alias in node.names:
                        sym_name = alias.name
                        asname = alias.asname or sym_name
                        file_imports[asname] = (base_mod, sym_name)
                        target_sym_id = f"{target_file}::{sym_name}"
                        if target_sym_id in symbols_by_id:
                            edges.append(
                                Edge(
                                    source=file_id,
                                    target=target_sym_id,
                                    kind=EdgeKind.IMPORTS,
                                    confidence=Confidence.EXTRACTED,
                                    provenance="builtin",
                                )
                            )
                else:
                    for alias in node.names:
                        sym_name = alias.name
                        asname = alias.asname or sym_name
                        sub_mod = f"{base_mod}.{sym_name}" if base_mod else sym_name
                        if sub_mod in module_map:
                            target_file = module_map[sub_mod]
                            target_file_id = f"{target_file}::{module_name_for(target_file)}"
                            edges.append(
                                Edge(
                                    source=file_id,
                                    target=target_file_id,
                                    kind=EdgeKind.IMPORTS,
                                    confidence=Confidence.EXTRACTED,
                                    provenance="builtin",
                                )
                            )
                            file_imports[asname] = (sub_mod, "")

        # Extract INHERITS edges
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                cls_id = f"{rel_path}::{stmt.name}"
                for base in stmt.bases:
                    base_name: str | None = None
                    if isinstance(base, ast.Name):
                        base_name = base.id
                    elif isinstance(base, ast.Attribute):
                        base_name = base.attr

                    if not base_name:
                        continue

                    # 1. Check same file
                    same_file_id = f"{rel_path}::{base_name}"
                    if same_file_id in symbols_by_id and symbols_by_id[same_file_id].kind == SymbolKind.CLASS:
                        edges.append(
                            Edge(
                                source=cls_id,
                                target=same_file_id,
                                kind=EdgeKind.INHERITS,
                                confidence=Confidence.EXTRACTED,
                                provenance="builtin",
                            )
                        )
                    # 2. Check imports
                    elif base_name in file_imports:
                        tmod, tsym = file_imports[base_name]
                        if tmod in module_map:
                            tfile = module_map[tmod]
                            sym_target = tsym or base_name
                            imported_cls_id = f"{tfile}::{sym_target}"
                            if imported_cls_id in symbols_by_id:
                                edges.append(
                                    Edge(
                                        source=cls_id,
                                        target=imported_cls_id,
                                        kind=EdgeKind.INHERITS,
                                        confidence=Confidence.EXTRACTED,
                                        provenance="builtin",
                                    )
                                )
                    # 3. Fallback: unique simple name across repo
                    else:
                        cands = classes_by_name.get(base_name, [])
                        if len(cands) == 1:
                            edges.append(
                                Edge(
                                    source=cls_id,
                                    target=cands[0].id,
                                    kind=EdgeKind.INHERITS,
                                    confidence=Confidence.HEURISTIC,
                                    provenance="builtin",
                                )
                            )

        # Extract CALLS edges
        for stmt in tree.body:
            callers: list[tuple[str, Sequence[ast.Call]]] = []
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_id = f"{rel_path}::{stmt.name}"
                callers.append((fn_id, _find_calls(stmt)))
            elif isinstance(stmt, ast.ClassDef):
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        m_id = f"{rel_path}::{stmt.name}.{item.name}"
                        callers.append((m_id, _find_calls(item)))

            for caller_id, call_nodes in callers:
                for call in call_nodes:
                    target_id: str | None = None
                    conf: Confidence | None = None

                    # Simple name call: helper()
                    if isinstance(call.func, ast.Name):
                        callee_name = call.func.id
                        same_file_id = f"{rel_path}::{callee_name}"
                        if same_file_id in symbols_by_id and symbols_by_id[same_file_id].kind in (
                            SymbolKind.FUNCTION,
                            SymbolKind.METHOD,
                        ):
                            target_id = same_file_id
                            conf = Confidence.EXTRACTED
                        elif callee_name in file_imports:
                            tmod, tsym = file_imports[callee_name]
                            if tmod in module_map:
                                tfile = module_map[tmod]
                                sym_target = tsym or callee_name
                                cand_id = f"{tfile}::{sym_target}"
                                if cand_id in symbols_by_id:
                                    target_id = cand_id
                                    conf = Confidence.EXTRACTED
                        else:
                            cands = functions_by_name.get(callee_name, [])
                            if len(cands) == 1:
                                target_id = cands[0].id
                                conf = Confidence.HEURISTIC

                    # Attribute call: Base().run(), Base.run()
                    elif isinstance(call.func, ast.Attribute):
                        attr_name = call.func.attr
                        recv_name: str | None = None
                        if (
                            isinstance(call.func.value, ast.Call)
                            and isinstance(call.func.value.func, ast.Name)
                        ):
                            recv_name = call.func.value.func.id
                        elif isinstance(call.func.value, ast.Name):
                            recv_name = call.func.value.id

                        if recv_name:
                            same_file_m_id = f"{rel_path}::{recv_name}.{attr_name}"
                            if same_file_m_id in symbols_by_id:
                                target_id = same_file_m_id
                                conf = Confidence.EXTRACTED
                            elif recv_name in file_imports:
                                tmod, tsym = file_imports[recv_name]
                                if tmod in module_map:
                                    tfile = module_map[tmod]
                                    cls_target = tsym or recv_name
                                    cand_m_id = f"{tfile}::{cls_target}.{attr_name}"
                                    if cand_m_id in symbols_by_id:
                                        target_id = cand_m_id
                                        conf = Confidence.EXTRACTED
                                    elif f"{tfile}::{attr_name}" in symbols_by_id:
                                        target_id = f"{tfile}::{attr_name}"
                                        conf = Confidence.EXTRACTED

                        if not target_id:
                            cands = functions_by_name.get(attr_name, [])
                            if len(cands) == 1:
                                target_id = cands[0].id
                                conf = Confidence.HEURISTIC

                    if target_id and conf:
                        edges.append(
                            Edge(
                                source=caller_id,
                                target=target_id,
                                kind=EdgeKind.CALLS,
                                confidence=conf,
                                provenance="builtin",
                            )
                        )

    ts_file_ids: dict[str, str] = {}
    ts_imports_by_file: dict[str, list[str]] = {}
    for full_path, rel_path, language in ts_js_files:
        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        file_sym, decls, imports = _parse_ts_js_file(rel_path, content, language)
        symbols.append(file_sym)
        ts_file_ids[rel_path] = file_sym.id
        ts_imports_by_file[rel_path] = imports
        for decl in decls:
            symbols.append(decl)
            edges.append(
                Edge(
                    source=file_sym.id,
                    target=decl.id,
                    kind=EdgeKind.CONTAINS,
                    confidence=Confidence.EXTRACTED,
                    provenance="builtin",
                )
            )

    seen_non_py_edges: set[tuple[str, str]] = set()
    for rel_path, specs in ts_imports_by_file.items():
        source_id = ts_file_ids[rel_path]
        for spec in specs:
            target_id = _resolve_ts_import(rel_path, spec, ts_file_ids)
            if target_id and target_id != source_id and (source_id, target_id) not in seen_non_py_edges:
                seen_non_py_edges.add((source_id, target_id))
                edges.append(
                    Edge(
                        source=source_id,
                        target=target_id,
                        kind=EdgeKind.IMPORTS,
                        confidence=Confidence.EXTRACTED,
                        provenance="builtin",
                    )
                )

    rust_file_ids: dict[str, str] = {}
    rust_refs_by_file: dict[str, list[tuple[str, str]]] = {}
    for full_path, rel_path in rust_files:
        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        file_sym, decls, refs = _parse_rust_file(rel_path, content)
        symbols.append(file_sym)
        rust_file_ids[rel_path] = file_sym.id
        rust_refs_by_file[rel_path] = refs
        for decl in decls:
            symbols.append(decl)
            edges.append(
                Edge(
                    source=file_sym.id,
                    target=decl.id,
                    kind=EdgeKind.CONTAINS,
                    confidence=Confidence.EXTRACTED,
                    provenance="builtin",
                )
            )

    for rel_path, refs in rust_refs_by_file.items():
        source_id = rust_file_ids[rel_path]
        for ref_kind, ref_val in refs:
            for target_id in _resolve_rust_ref(rel_path, ref_kind, ref_val, rust_file_ids):
                if target_id != source_id and (source_id, target_id) not in seen_non_py_edges:
                    seen_non_py_edges.add((source_id, target_id))
                    edges.append(
                        Edge(
                            source=source_id,
                            target=target_id,
                            kind=EdgeKind.IMPORTS,
                            confidence=Confidence.EXTRACTED,
                            provenance="builtin",
                        )
                    )

    return CodeGraph(symbols=symbols, edges=edges, notes=notes)


def _render_builtin_report(
    graph: CodeGraph,
    *,
    provider: str,
    commit: str | None,
    languages: Sequence[str],
) -> str:
    """Deterministically generate GRAPH_REPORT.md summarizing the indexed code graph."""
    symbols = list(graph.symbols.values())
    degree_by_id: dict[str, int] = {s.id: 0 for s in symbols}
    file_of_id: dict[str, str] = {s.id: s.file for s in symbols}
    file_sym_counts: dict[str, int] = {}
    for s in symbols:
        file_sym_counts[s.file] = file_sym_counts.get(s.file, 0) + 1

    file_degree: dict[str, int] = {}
    for edge in graph.edges:
        if edge.source in degree_by_id:
            degree_by_id[edge.source] += 1
        if edge.target in degree_by_id:
            degree_by_id[edge.target] += 1
        src_file = file_of_id.get(edge.source)
        tgt_file = file_of_id.get(edge.target)
        if src_file:
            file_degree[src_file] = file_degree.get(src_file, 0) + 1
        if tgt_file and tgt_file != src_file:
            file_degree[tgt_file] = file_degree.get(tgt_file, 0) + 1

    top_files = sorted(
        file_sym_counts.items(),
        key=lambda item: (-file_degree.get(item[0], 0), -item[1], item[0]),
    )[:15]
    top_symbols = sorted(
        symbols,
        key=lambda s: (-degree_by_id.get(s.id, 0), s.file, s.name, s.id),
    )[:20]

    lang_str = ", ".join(languages) if languages else "none"
    commit_line = f"- Commit: `{commit[:12]}`" if commit else "- Commit: `snapshot`"
    lines: list[str] = [
        "# Code Map Report",
        "",
        "## Summary",
        f"- Provider: `{provider}`",
        commit_line,
        f"- Symbols (nodes): {len(symbols)}",
        f"- Relationships (edges): {len(graph.edges)}",
        f"- Languages: {lang_str}",
        "",
        "## Top Connected Files",
    ]
    if top_files:
        for fpath, sym_cnt in top_files:
            deg = file_degree.get(fpath, 0)
            lines.append(f"- `{fpath}` ({sym_cnt} symbols, {deg} connections)")
    else:
        lines.append("- No source files indexed.")

    lines.extend(["", "## Top Connected Symbols"])
    if top_symbols:
        for sym in top_symbols:
            deg = degree_by_id.get(sym.id, 0)
            lines.append(
                f"- `{sym.name}` ({sym.kind.value}) in `{sym.file}` — {deg} connections"
            )
    else:
        lines.append("- No symbols indexed.")

    if graph.notes:
        lines.extend(["", "## Notes", *(f"- {note}" for note in sorted(set(graph.notes))[:20])])

    return "\n".join(lines) + "\n"


class BuiltinAstProvider:
    """Builtin fallback CodeGraphProvider based on standard library AST parsing."""

    name: str = "builtin"

    def __init__(
        self,
        *,
        extra_indexers: Sequence[Callable[[Path], CodeGraph]] = (),
    ) -> None:
        self._extra_indexers = tuple(extra_indexers)

    def probe(self) -> ProbeResultTuple:
        """Probe fallback indexer availability."""
        return ProbeResultTuple(True, BUILTIN_LIMITS_NOTE)

    def _index_and_write(
        self,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None = None,
    ) -> GraphSummary:
        out_dir.mkdir(parents=True, exist_ok=True)
        graph = index_python_repo(repo)

        all_symbols = dict(graph.symbols)
        all_edges = list(graph.edges)
        all_notes = list(graph.notes)

        for indexer in self._extra_indexers:
            sub_graph = indexer(repo)
            all_symbols.update(sub_graph.symbols)
            all_edges.extend(sub_graph.edges)
            all_notes.extend(sub_graph.notes)

        merged_graph = CodeGraph(symbols=all_symbols.values(), edges=all_edges, notes=all_notes)

        # Write graph.json with deterministic sorted output
        doc = {
            "schema_version": BUILTIN_SCHEMA_VERSION,
            "provider": self.name,
            "nodes": [
                {
                    "id": s.id,
                    "name": s.name,
                    "qualified_name": s.qualified_name,
                    "kind": s.kind.value,
                    "file": s.file,
                    "line_start": s.line_start,
                    "line_end": s.line_end,
                    "language": s.language,
                }
                for s in sorted(merged_graph.symbols.values(), key=lambda x: x.id)
            ],
            "edges": [
                {
                    "source": e.source,
                    "target": e.target,
                    "kind": e.kind.value,
                    "confidence": e.confidence.value,
                    "provenance": e.provenance,
                }
                for e in sorted(
                    merged_graph.edges,
                    key=lambda x: (x.source, x.target, x.kind.value, x.confidence.value),
                )
            ],
            "notes": sorted(merged_graph.notes),
        }

        raw_json = json.dumps(doc, separators=(",", ":")) + "\n"
        (out_dir / "graph.json").write_text(raw_json, encoding="utf-8", newline="\n")

        languages = sorted(
            {s.language for s in merged_graph.symbols.values() if s.language}
        )
        report_md = _render_builtin_report(
            merged_graph,
            provider=self.name,
            commit=commit,
            languages=languages,
        )
        (out_dir / "GRAPH_REPORT.md").write_text(report_md, encoding="utf-8", newline="\n")

        return GraphSummary(
            provider=self.name,
            provider_version=None,
            schema_version=BUILTIN_SCHEMA_VERSION,
            commit=commit,
            node_count=len(merged_graph.symbols),
            edge_count=len(merged_graph.edges),
            languages=languages,
            degraded=len(merged_graph.symbols) == 0,
            notes=[BUILTIN_LIMITS_NOTE, *all_notes],
        )

    def build(
        self,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None = None,
    ) -> GraphSummary:
        """Build fallback code graph."""
        return self._index_and_write(repo, out_dir, commit=commit)

    def update(
        self,
        repo: Path,
        out_dir: Path,
        *,
        commit: str | None = None,
    ) -> GraphSummary:
        """Update fallback code graph."""
        return self._index_and_write(repo, out_dir, commit=commit)

    def load(self, out_dir: Path) -> CodeGraph:
        """Load code graph from output directory."""
        graph_file = out_dir / "graph.json"
        if not graph_file.is_file():
            raise ExecError(f"graph.json not found in {out_dir}")

        try:
            raw_text = graph_file.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except Exception as exc:
            raise ExecError(f"corrupt graph.json: {exc}") from exc

        if not isinstance(data, Mapping):
            raise ExecError("graph.json root must be an object")

        raw_nodes = data.get("nodes", [])
        raw_edges = data.get("edges", [])
        notes = [str(n) for n in data.get("notes", [])]

        symbols: list[Symbol] = []
        for n in raw_nodes:
            if isinstance(n, Mapping) and "id" in n and "file" in n and "name" in n:
                try:
                    kind_enum = SymbolKind[str(n.get("kind", "OTHER")).upper()]
                except KeyError:
                    kind_enum = SymbolKind.OTHER
                symbols.append(
                    Symbol(
                        id=str(n["id"]),
                        name=str(n["name"]),
                        qualified_name=n.get("qualified_name"),
                        kind=kind_enum,
                        file=str(n["file"]),
                        line_start=n.get("line_start"),
                        line_end=n.get("line_end"),
                        language=n.get("language"),
                    )
                )

        edges: list[Edge] = []
        for e in raw_edges:
            if isinstance(e, Mapping) and "source" in e and "target" in e:
                try:
                    edge_kind = EdgeKind[str(e.get("kind", "OTHER")).upper()]
                except KeyError:
                    edge_kind = EdgeKind.OTHER
                try:
                    conf_enum = Confidence[str(e.get("confidence", "HEURISTIC")).upper()]
                except KeyError:
                    conf_enum = Confidence.HEURISTIC
                edges.append(
                    Edge(
                        source=str(e["source"]),
                        target=str(e["target"]),
                        kind=edge_kind,
                        confidence=conf_enum,
                        provenance=str(e.get("provenance", "builtin")),
                    )
                )

        return CodeGraph(symbols=symbols, edges=edges, notes=notes)

    def query(
        self,
        out_dir: Path,
        question: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult:
        """Case-insensitive substring match on symbol names (max 20)."""
        graph = self.load(out_dir)
        q = question.lower().strip()
        matches = [
            s
            for s in graph.symbols.values()
            if q in s.name.lower() or (s.qualified_name and q in s.qualified_name.lower())
        ]

        if not matches:
            return QueryResult(
                ok=False,
                text="no node matches query",
                exit_code=4,
                truncated=False,
            )

        matches.sort(key=lambda s: (s.file, s.line_start or 0, s.name))
        lines = [f"{s.name} ({s.kind.value}) {s.file}:{s.line_start or 1}" for s in matches[:20]]
        return QueryResult(
            ok=True,
            text="\n".join(lines),
            exit_code=0,
            truncated=False,
        )

    def _resolve_symbol(self, graph: CodeGraph, identifier: str) -> Symbol | None:
        if identifier in graph.symbols:
            return graph.symbols[identifier]
        candidates = [
            s
            for s in graph.symbols.values()
            if s.name == identifier or s.qualified_name == identifier
        ]
        if len(candidates) == 1:
            return candidates[0]
        return None

    def path(
        self,
        out_dir: Path,
        source: str,
        target: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult:
        """Find shortest connection path between two symbols via BFS."""
        graph = self.load(out_dir)
        src_sym = self._resolve_symbol(graph, source)
        tgt_sym = self._resolve_symbol(graph, target)

        if not src_sym or not tgt_sym:
            return QueryResult(
                ok=False,
                text="symbol not found",
                exit_code=4,
                truncated=False,
            )

        if src_sym.id == tgt_sym.id:
            return QueryResult(
                ok=True,
                text=f"path: {src_sym.id}",
                exit_code=0,
                truncated=False,
            )

        queue: deque[list[str]] = deque([[src_sym.id]])
        visited: set[str] = {src_sym.id}
        while queue:
            curr_path = queue.popleft()
            node = curr_path[-1]
            for edge in graph.outgoing(node):
                nxt = edge.target
                if nxt == tgt_sym.id:
                    full_p = [*curr_path, nxt]
                    return QueryResult(
                        ok=True,
                        text=f"path: {' -> '.join(full_p)}",
                        exit_code=0,
                        truncated=False,
                    )
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append([*curr_path, nxt])

        return QueryResult(
            ok=False,
            text="no path found",
            exit_code=4,
            truncated=False,
        )

    def explain(
        self,
        out_dir: Path,
        symbol: str,
        *,
        timeout_s: float = 30.0,
    ) -> QueryResult:
        """Explain a symbol with its immediate structural incoming and outgoing edges."""
        graph = self.load(out_dir)
        sym = self._resolve_symbol(graph, symbol)
        if not sym:
            return QueryResult(
                ok=False,
                text=f"symbol {symbol} not found",
                exit_code=4,
                truncated=False,
            )

        in_edges = graph.incoming(sym.id)
        out_edges = graph.outgoing(sym.id)

        lines = [
            f"symbol: {sym.id} ({sym.kind.value}) {sym.file}:{sym.line_start or 1}",
            f"incoming ({len(in_edges)}):",
            *(f"  {e.source} --[{e.kind.value}]--> {sym.id} ({e.confidence.value})" for e in in_edges),
            f"outgoing ({len(out_edges)}):",
            *(f"  {sym.id} --[{e.kind.value}]--> {e.target} ({e.confidence.value})" for e in out_edges),
        ]

        return QueryResult(
            ok=True,
            text="\n".join(lines),
            exit_code=0,
            truncated=False,
        )
