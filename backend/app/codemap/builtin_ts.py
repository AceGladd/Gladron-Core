"""Built-in TypeScript and JavaScript code graph indexer based on tree-sitter."""

from __future__ import annotations

import importlib
import os
import posixpath
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

import tree_sitter

from app.codemap.provider import (
    CodeGraph,
    Confidence,
    Edge,
    EdgeKind,
    Symbol,
    SymbolKind,
)

SKIPPED_DIRS: Final[frozenset[str]] = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        ".git",
        "graphify-out",
        ".gladron",
    }
)

VALID_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
    }
)

MAX_FILE_BYTES: Final[int] = 1_000_000


def _node_text(node: tree_sitter.Node | None) -> str:
    """Safely extract UTF-8 string from a tree-sitter node."""
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


def module_name_for_ts(path: str) -> str:
    """Compute standard module name for TypeScript/JavaScript file."""
    posix = path.replace("\\", "/").strip().lstrip("./")
    while posix.startswith("./"):
        posix = posix[2:]

    for ext in (".d.ts", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        if posix.endswith(ext):
            posix = posix[: -len(ext)]
            break

    if posix.endswith("/index"):
        posix = posix[:-6]
    elif posix == "index":
        posix = ""
    return posix


def load_parsers() -> Mapping[str, tree_sitter.Parser]:
    """Build parsers for typescript, tsx, javascript using tree-sitter grammars."""
    parsers: dict[str, tree_sitter.Parser] = {}
    try:
        import tree_sitter_typescript

        ts_lang = tree_sitter.Language(tree_sitter_typescript.language_typescript())
        parsers["typescript"] = tree_sitter.Parser(ts_lang)

        tsx_lang = tree_sitter.Language(tree_sitter_typescript.language_tsx())
        parsers["tsx"] = tree_sitter.Parser(tsx_lang)
    except Exception as exc:
        _ = exc

    try:
        ts_js = importlib.import_module("tree_sitter_javascript")
        js_func = getattr(ts_js, "language_javascript", None)
        if callable(js_func):
            js_lang = tree_sitter.Language(js_func())
            parsers["javascript"] = tree_sitter.Parser(js_lang)
    except Exception as exc:
        _ = exc
        # TSX grammar is a strict superset that parses JavaScript and JSX
        if "tsx" in parsers:
            try:
                import tree_sitter_typescript

                parsers["javascript"] = tree_sitter.Parser(
                    tree_sitter.Language(tree_sitter_typescript.language_tsx())
                )
            except Exception as inner_exc:
                _ = inner_exc
        elif "typescript" in parsers:
            try:
                import tree_sitter_typescript

                parsers["javascript"] = tree_sitter.Parser(
                    tree_sitter.Language(tree_sitter_typescript.language_typescript())
                )
            except Exception as inner_exc:
                _ = inner_exc

    return parsers


def resolve_relative_specifier(
    src_file: str,
    specifier: str,
    available_files: set[str],
) -> str | None:
    """Resolve relative import specifier (./x, ../x) to a repository-relative POSIX file path."""
    if not (specifier.startswith("./") or specifier.startswith("../")):
        return None

    src_dir = posixpath.dirname(src_file)
    base_path = posixpath.normpath(posixpath.join(src_dir, specifier))

    if base_path in available_files:
        return base_path

    for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        cand = f"{base_path}{ext}"
        if cand in available_files:
            return cand

    for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        cand = f"{base_path}/index{ext}"
        if cand in available_files:
            return cand

    return None


def _collect_calls_in_body(node: tree_sitter.Node, out_calls: list[tuple[str, str | None]]) -> None:
    """Collect function/method/constructor calls without recursing into nested functions or classes."""
    if node.type in ("function_declaration", "class_declaration", "arrow_function"):
        return

    if node.type == "call_expression":
        fn_node = node.child_by_field_name("function")
        if fn_node is not None:
            if fn_node.type == "identifier":
                callee_name = _node_text(fn_node)
                out_calls.append((callee_name, None))
            elif fn_node.type == "member_expression":
                prop_node = fn_node.child_by_field_name("property")
                obj_node = fn_node.child_by_field_name("object")
                prop_name = _node_text(prop_node) if prop_node is not None else None
                recv_name: str | None = None
                if obj_node is not None:
                    if obj_node.type == "identifier":
                        recv_name = _node_text(obj_node)
                    elif obj_node.type == "new_expression":
                        ctor = obj_node.child_by_field_name("constructor")
                        if ctor is not None and ctor.type == "identifier":
                            recv_name = _node_text(ctor)
                if prop_name:
                    out_calls.append((prop_name, recv_name))
    elif node.type == "new_expression":
        ctor = node.child_by_field_name("constructor")
        if ctor is not None and ctor.type == "identifier":
            ctor_name = _node_text(ctor)
            out_calls.append((ctor_name, None))

    for child in node.children:
        _collect_calls_in_body(child, out_calls)


def index_ts_repo(repo: Path, files: Sequence[str] | None = None) -> CodeGraph:
    """Index TypeScript and JavaScript source files in repository using tree-sitter AST parsing."""
    parsers = load_parsers()
    notes: list[str] = []
    if not parsers:
        notes.append("tree-sitter grammars not available")
        return CodeGraph(symbols=(), edges=(), notes=notes)

    candidate_files: list[tuple[Path, str]] = []
    if files is None:
        for root, dirs, filenames in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in SKIPPED_DIRS]
            for f in filenames:
                ext = Path(f).suffix.lower()
                if ext in VALID_EXTENSIONS and not f.endswith(".d.ts"):
                    full_p = Path(root) / f
                    try:
                        if full_p.stat().st_size <= MAX_FILE_BYTES:
                            rel_posix = full_p.relative_to(repo).as_posix()
                            candidate_files.append((full_p, rel_posix))
                    except OSError:
                        notes.append(f"stat error: {full_p}")
    else:
        for rel in files:
            full_p = repo / rel
            ext = full_p.suffix.lower()
            if ext in VALID_EXTENSIONS and not full_p.name.endswith(".d.ts") and full_p.is_file():
                try:
                    if full_p.stat().st_size <= MAX_FILE_BYTES:
                        rel_posix = full_p.relative_to(repo).as_posix()
                        candidate_files.append((full_p, rel_posix))
                except OSError:
                    notes.append(f"stat error: {rel}")

    candidate_files.sort(key=lambda t: t[1])
    available_files = {rel for _, rel in candidate_files}

    symbols: list[Symbol] = []
    parsed_trees: dict[str, tree_sitter.Tree] = {}
    file_languages: dict[str, str] = {}

    # Phase 1: Parse AST and extract FILE, CLASS, INTERFACE, TYPE, FUNCTION, METHOD symbols
    for full_path, rel_path in candidate_files:
        ext = full_path.suffix.lower()
        if ext in (".tsx", ".jsx"):
            parser = parsers.get("tsx") or parsers.get("typescript") or parsers.get("javascript")
        elif ext == ".ts":
            parser = parsers.get("typescript") or parsers.get("tsx")
        else:
            parser = parsers.get("javascript") or parsers.get("tsx") or parsers.get("typescript")

        if parser is None:
            notes.append(f"no parser available: {rel_path}")
            continue

        try:
            source_bytes = full_path.read_bytes()
        except OSError:
            notes.append(f"read error: {rel_path}")
            continue

        tree = parser.parse(source_bytes)
        parsed_trees[rel_path] = tree
        if tree.root_node.has_error:
            notes.append(f"parse errors: {rel_path}")

        lang = "typescript" if ext in (".ts", ".tsx") else "javascript"
        file_languages[rel_path] = lang

        mod_name = module_name_for_ts(rel_path)
        file_id = f"{rel_path}::{mod_name}"
        total_lines = max(1, len(source_bytes.decode("utf-8", errors="replace").splitlines()))

        file_sym = Symbol(
            id=file_id,
            name=mod_name,
            qualified_name=mod_name,
            kind=SymbolKind.FILE,
            file=rel_path,
            line_start=1,
            line_end=total_lines,
            language=lang,
        )
        symbols.append(file_sym)

        # Inspect top-level statements
        for child in tree.root_node.children:
            decl_node = child
            if decl_node.type == "export_statement":
                # Find the declaration inside export statement
                for sub in decl_node.children:
                    if sub.type in (
                        "function_declaration",
                        "class_declaration",
                        "interface_declaration",
                        "type_alias_declaration",
                        "lexical_declaration",
                    ):
                        decl_node = sub
                        break

            if decl_node.type == "function_declaration":
                name_child = decl_node.child_by_field_name("name")
                if name_child is not None:
                    fn_name = _node_text(name_child)
                    symbols.append(
                        Symbol(
                            id=f"{rel_path}::{fn_name}",
                            name=fn_name,
                            qualified_name=fn_name,
                            kind=SymbolKind.FUNCTION,
                            file=rel_path,
                            line_start=decl_node.start_point.row + 1,
                            line_end=decl_node.end_point.row + 1,
                            language=lang,
                        )
                    )

            elif decl_node.type == "class_declaration":
                name_child = decl_node.child_by_field_name("name")
                if name_child is not None:
                    cls_name = _node_text(name_child)
                    symbols.append(
                        Symbol(
                            id=f"{rel_path}::{cls_name}",
                            name=cls_name,
                            qualified_name=cls_name,
                            kind=SymbolKind.CLASS,
                            file=rel_path,
                            line_start=decl_node.start_point.row + 1,
                            line_end=decl_node.end_point.row + 1,
                            language=lang,
                        )
                    )
                    body_node = decl_node.child_by_field_name("body")
                    if body_node is not None:
                        for item in body_node.children:
                            if item.type == "method_definition":
                                m_name_node = item.child_by_field_name("name")
                                if m_name_node is not None:
                                    m_name = _node_text(m_name_node)
                                    m_qual = f"{cls_name}.{m_name}"
                                    symbols.append(
                                        Symbol(
                                            id=f"{rel_path}::{m_qual}",
                                            name=m_name,
                                            qualified_name=m_qual,
                                            kind=SymbolKind.METHOD,
                                            file=rel_path,
                                            line_start=item.start_point.row + 1,
                                            line_end=item.end_point.row + 1,
                                            language=lang,
                                        )
                                    )

            elif decl_node.type == "interface_declaration":
                name_child = decl_node.child_by_field_name("name")
                if name_child is not None:
                    iface_name = _node_text(name_child)
                    symbols.append(
                        Symbol(
                            id=f"{rel_path}::{iface_name}",
                            name=iface_name,
                            qualified_name=iface_name,
                            kind=SymbolKind.INTERFACE,
                            file=rel_path,
                            line_start=decl_node.start_point.row + 1,
                            line_end=decl_node.end_point.row + 1,
                            language=lang,
                        )
                    )

            elif decl_node.type == "type_alias_declaration":
                name_child = decl_node.child_by_field_name("name")
                if name_child is not None:
                    t_name = _node_text(name_child)
                    symbols.append(
                        Symbol(
                            id=f"{rel_path}::{t_name}",
                            name=t_name,
                            qualified_name=t_name,
                            kind=SymbolKind.TYPE,
                            file=rel_path,
                            line_start=decl_node.start_point.row + 1,
                            line_end=decl_node.end_point.row + 1,
                            language=lang,
                        )
                    )

            elif decl_node.type == "lexical_declaration":
                for decl in decl_node.children:
                    if decl.type == "variable_declarator":
                        val_node = decl.child_by_field_name("value")
                        if val_node is not None and val_node.type in (
                            "arrow_function",
                            "function_expression",
                        ):
                            name_child = decl.child_by_field_name("name")
                            if name_child is not None:
                                fn_name = _node_text(name_child)
                                symbols.append(
                                    Symbol(
                                        id=f"{rel_path}::{fn_name}",
                                        name=fn_name,
                                        qualified_name=fn_name,
                                        kind=SymbolKind.FUNCTION,
                                        file=rel_path,
                                        line_start=decl.start_point.row + 1,
                                        line_end=decl.end_point.row + 1,
                                        language=lang,
                                    )
                                )

    symbols_by_id: dict[str, Symbol] = {s.id: s for s in symbols}
    edges: list[Edge] = []

    # Phase 2: Structural CONTAINS edges
    for s in symbols:
        if s.kind in (SymbolKind.CLASS, SymbolKind.INTERFACE, SymbolKind.TYPE, SymbolKind.FUNCTION):
            mod_name = module_name_for_ts(s.file)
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

    # Lookup tables for repo-wide heuristic fallback
    types_by_name: dict[str, list[Symbol]] = {}
    functions_by_name: dict[str, list[Symbol]] = {}
    methods_by_name: dict[str, list[Symbol]] = {}
    for s in symbols:
        if s.kind in (SymbolKind.CLASS, SymbolKind.INTERFACE, SymbolKind.TYPE):
            types_by_name.setdefault(s.name, []).append(s)
        elif s.kind == SymbolKind.FUNCTION:
            functions_by_name.setdefault(s.name, []).append(s)
        elif s.kind == SymbolKind.METHOD:
            methods_by_name.setdefault(s.name, []).append(s)

    # Phase 3: IMPORTS, INHERITS, IMPLEMENTS, and CALLS
    for rel_path, tree in parsed_trees.items():
        file_mod = module_name_for_ts(rel_path)
        file_id = f"{rel_path}::{file_mod}"

        # Mapping: local_name -> (target_file, original_symbol_name)
        file_imports: dict[str, tuple[str, str]] = {}

        for stmt in tree.root_node.children:
            if stmt.type == "import_statement":
                specifier: str | None = None
                for child in stmt.children:
                    if child.type == "string":
                        specifier = _node_text(child).strip("\"'")
                        break

                if not specifier:
                    continue

                target_file = resolve_relative_specifier(rel_path, specifier, available_files)
                if target_file is not None:
                    target_file_id = f"{target_file}::{module_name_for_ts(target_file)}"
                    if target_file_id in symbols_by_id:
                        edges.append(
                            Edge(
                                source=file_id,
                                target=target_file_id,
                                kind=EdgeKind.IMPORTS,
                                confidence=Confidence.EXTRACTED,
                                provenance="builtin",
                            )
                        )

                    # Extract imported clauses
                    for child in stmt.children:
                        if child.type == "import_clause":
                            for clause_child in child.children:
                                if clause_child.type == "identifier":
                                    d_name = _node_text(clause_child)
                                    file_imports[d_name] = (target_file, d_name)
                                    target_sym_id = f"{target_file}::{d_name}"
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
                                elif clause_child.type == "namespace_import":
                                    ns_name_node = clause_child.child_by_field_name("name")
                                    if ns_name_node is not None:
                                        ns_name = _node_text(ns_name_node)
                                        file_imports[ns_name] = (target_file, "")
                                elif clause_child.type == "named_imports":
                                    for spec in clause_child.children:
                                        if spec.type == "import_specifier":
                                            name_node = spec.child_by_field_name("name")
                                            alias_node = spec.child_by_field_name("alias")
                                            if name_node is not None:
                                                orig_name = _node_text(name_node)
                                                local_alias = (
                                                    _node_text(alias_node)
                                                    if alias_node is not None
                                                    else orig_name
                                                )
                                                file_imports[local_alias] = (target_file, orig_name)
                                                target_sym_id = f"{target_file}::{orig_name}"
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
                    notes.append(f"external: {specifier}")

            elif stmt.type == "export_statement":
                # Re-export e.g. export * from "./api"; or export { foo } from "./bar";
                specifier = None
                for child in stmt.children:
                    if child.type == "string":
                        specifier = _node_text(child).strip("\"'")
                        break

                if specifier:
                    target_file = resolve_relative_specifier(rel_path, specifier, available_files)
                    if target_file is not None:
                        target_file_id = f"{target_file}::{module_name_for_ts(target_file)}"
                        if target_file_id in symbols_by_id:
                            edges.append(
                                Edge(
                                    source=file_id,
                                    target=target_file_id,
                                    kind=EdgeKind.IMPORTS,
                                    confidence=Confidence.EXTRACTED,
                                    provenance="builtin",
                                )
                            )
                        # Check named exports clause
                        for child in stmt.children:
                            if child.type == "export_clause":
                                for spec in child.children:
                                    if spec.type == "export_specifier":
                                        name_node = spec.child_by_field_name("name")
                                        if name_node is not None:
                                            orig_name = _node_text(name_node)
                                            target_sym_id = f"{target_file}::{orig_name}"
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
                        notes.append(f"external: {specifier}")

        # Extract INHERITS and IMPLEMENTS edges
        for stmt in tree.root_node.children:
            decl_node = stmt
            if decl_node.type == "export_statement":
                for sub in decl_node.children:
                    if sub.type in ("class_declaration", "interface_declaration"):
                        decl_node = sub
                        break

            if decl_node.type == "class_declaration":
                name_child = decl_node.child_by_field_name("name")
                if name_child is None:
                    continue
                cls_name = _node_text(name_child)
                cls_id = f"{rel_path}::{cls_name}"

                for child in decl_node.children:
                    if child.type == "class_heritage":
                        for clause in child.children:
                            if clause.type == "extends_clause":
                                for sub in clause.children:
                                    if sub.type in ("identifier", "type_identifier"):
                                        base_name = _node_text(sub)
                                        _resolve_and_add_heritage_edge(
                                            edges,
                                            cls_id,
                                            base_name,
                                            rel_path,
                                            file_imports,
                                            symbols_by_id,
                                            types_by_name,
                                            EdgeKind.INHERITS,
                                        )
                            elif clause.type == "implements_clause":
                                for sub in clause.children:
                                    if sub.type in ("identifier", "type_identifier"):
                                        iface_name = _node_text(sub)
                                        _resolve_and_add_heritage_edge(
                                            edges,
                                            cls_id,
                                            iface_name,
                                            rel_path,
                                            file_imports,
                                            symbols_by_id,
                                            types_by_name,
                                            EdgeKind.IMPLEMENTS,
                                        )

            elif decl_node.type == "interface_declaration":
                name_child = decl_node.child_by_field_name("name")
                if name_child is None:
                    continue
                iface_name = _node_text(name_child)
                iface_id = f"{rel_path}::{iface_name}"

                for child in decl_node.children:
                    if child.type == "extends_type_clause":
                        for sub in child.children:
                            if sub.type in ("identifier", "type_identifier"):
                                base_name = _node_text(sub)
                                _resolve_and_add_heritage_edge(
                                    edges,
                                    iface_id,
                                    base_name,
                                    rel_path,
                                    file_imports,
                                    symbols_by_id,
                                    types_by_name,
                                    EdgeKind.INHERITS,
                                )

        # Extract CALLS edges
        for stmt in tree.root_node.children:
            decl_node = stmt
            if decl_node.type == "export_statement":
                for sub in decl_node.children:
                    if sub.type in (
                        "function_declaration",
                        "class_declaration",
                        "lexical_declaration",
                    ):
                        decl_node = sub
                        break

            callers: list[tuple[str, list[tuple[str, str | None]]]] = []
            if decl_node.type == "function_declaration":
                name_child = decl_node.child_by_field_name("name")
                body_child = decl_node.child_by_field_name("body")
                if name_child is not None and body_child is not None:
                    fn_name = _node_text(name_child)
                    fn_id = f"{rel_path}::{fn_name}"
                    calls: list[tuple[str, str | None]] = []
                    for c in body_child.children:
                        _collect_calls_in_body(c, calls)
                    callers.append((fn_id, calls))

            elif decl_node.type == "lexical_declaration":
                for decl in decl_node.children:
                    if decl.type == "variable_declarator":
                        val_node = decl.child_by_field_name("value")
                        name_child = decl.child_by_field_name("name")
                        if (
                            val_node is not None
                            and val_node.type in ("arrow_function", "function_expression")
                            and name_child is not None
                        ):
                            fn_name = _node_text(name_child)
                            fn_id = f"{rel_path}::{fn_name}"
                            body_node = val_node.child_by_field_name("body")
                            calls = []
                            if body_node is not None:
                                if body_node.type == "statement_block":
                                    for c in body_node.children:
                                        _collect_calls_in_body(c, calls)
                                else:
                                    _collect_calls_in_body(body_node, calls)
                            callers.append((fn_id, calls))

            elif decl_node.type == "class_declaration":
                cls_name_node = decl_node.child_by_field_name("name")
                body_node = decl_node.child_by_field_name("body")
                if cls_name_node is not None and body_node is not None:
                    cls_name = _node_text(cls_name_node)
                    for item in body_node.children:
                        if item.type == "method_definition":
                            m_name_node = item.child_by_field_name("name")
                            m_body = item.child_by_field_name("body")
                            if m_name_node is not None and m_body is not None:
                                m_name = _node_text(m_name_node)
                                m_id = f"{rel_path}::{cls_name}.{m_name}"
                                calls = []
                                for c in m_body.children:
                                    _collect_calls_in_body(c, calls)
                                callers.append((m_id, calls))

            for caller_id, calls in callers:
                for callee_name, recv_name in calls:
                    target_id: str | None = None
                    conf: Confidence | None = None

                    if recv_name is None:
                        # Simple call: callee()
                        same_file_id = f"{rel_path}::{callee_name}"
                        if (
                            same_file_id in symbols_by_id
                            and symbols_by_id[same_file_id].kind
                            in (SymbolKind.FUNCTION, SymbolKind.METHOD)
                        ):
                            target_id = same_file_id
                            conf = Confidence.EXTRACTED
                        elif callee_name in file_imports:
                            t_file, t_sym = file_imports[callee_name]
                            sym_target = t_sym or callee_name
                            cand_id = f"{t_file}::{sym_target}"
                            if cand_id in symbols_by_id:
                                target_id = cand_id
                                conf = Confidence.EXTRACTED
                        else:
                            cands = functions_by_name.get(callee_name, [])
                            if len(cands) == 1:
                                target_id = cands[0].id
                                conf = Confidence.HEURISTIC
                    else:
                        # Receiver.callee(): Base.run() or Base().run()
                        same_file_m_id = f"{rel_path}::{recv_name}.{callee_name}"
                        if same_file_m_id in symbols_by_id:
                            target_id = same_file_m_id
                            conf = Confidence.EXTRACTED
                        elif recv_name in file_imports:
                            t_file, t_sym = file_imports[recv_name]
                            cls_target = t_sym or recv_name
                            cand_m_id = f"{t_file}::{cls_target}.{callee_name}"
                            if cand_m_id in symbols_by_id:
                                target_id = cand_m_id
                                conf = Confidence.EXTRACTED
                        if target_id is None:
                            cands = methods_by_name.get(callee_name, [])
                            if len(cands) == 1:
                                target_id = cands[0].id
                                conf = Confidence.HEURISTIC

                    if target_id is not None and conf is not None:
                        edges.append(
                            Edge(
                                source=caller_id,
                                target=target_id,
                                kind=EdgeKind.CALLS,
                                confidence=conf,
                                provenance="builtin",
                            )
                        )

    return CodeGraph(symbols=symbols, edges=edges, notes=sorted(set(notes)))


def _resolve_and_add_heritage_edge(
    edges: list[Edge],
    source_id: str,
    target_name: str,
    rel_path: str,
    file_imports: Mapping[str, tuple[str, str]],
    symbols_by_id: Mapping[str, Symbol],
    types_by_name: Mapping[str, list[Symbol]],
    edge_kind: EdgeKind,
) -> None:
    # 1. Same file
    same_file_id = f"{rel_path}::{target_name}"
    if same_file_id in symbols_by_id:
        edges.append(
            Edge(
                source=source_id,
                target=same_file_id,
                kind=edge_kind,
                confidence=Confidence.EXTRACTED,
                provenance="builtin",
            )
        )
        return

    # 2. Imports
    if target_name in file_imports:
        t_file, t_sym = file_imports[target_name]
        orig_name = t_sym or target_name
        cand_id = f"{t_file}::{orig_name}"
        if cand_id in symbols_by_id:
            edges.append(
                Edge(
                    source=source_id,
                    target=cand_id,
                    kind=edge_kind,
                    confidence=Confidence.EXTRACTED,
                    provenance="builtin",
                )
            )
            return

    # 3. Unique name fallback across repo
    cands = types_by_name.get(target_name, [])
    if len(cands) == 1:
        edges.append(
            Edge(
                source=source_id,
                target=cands[0].id,
                kind=edge_kind,
                confidence=Confidence.HEURISTIC,
                provenance="builtin",
            )
        )


def default_indexers() -> tuple[Callable[[Path], CodeGraph], ...]:
    """Default extra indexers for multi-language AST code graph construction."""
    return (index_ts_repo,)
