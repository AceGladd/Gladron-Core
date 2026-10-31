"""Tests for built-in TypeScript/JavaScript tree-sitter indexer and provider integration."""

from __future__ import annotations

import json
from pathlib import Path

import tree_sitter

from app.codemap.builtin_python import BuiltinAstProvider
from app.codemap.builtin_ts import (
    default_indexers,
    index_ts_repo,
    load_parsers,
    module_name_for_ts,
    resolve_relative_specifier,
)
from app.codemap.provider import (
    Confidence,
    EdgeKind,
    SymbolKind,
)


def _populate_ts_sample_repo(repo_dir: Path) -> None:
    web = repo_dir / "web"
    web.mkdir(parents=True, exist_ok=True)

    # web/api.ts
    (web / "api.ts").write_text(
        "export function fetchUser(id: string): void {\n"
        '    console.log("fetching: " + id);\n'
        "}\n",
        encoding="utf-8",
    )

    # web/types.ts
    (web / "types.ts").write_text(
        "export interface User {\n"
        "    id: string;\n"
        "    name: string;\n"
        "}\n\n"
        "export type UserId = string;\n",
        encoding="utf-8",
    )

    # web/models.ts
    (web / "models.ts").write_text(
        'import { User } from "./types";\n\n'
        "export class BaseEntity {\n"
        "    run(): void {\n"
        '        console.log("running");\n'
        "    }\n"
        "}\n\n"
        "export class Member extends BaseEntity implements User {\n"
        '    id: string = "1";\n'
        '    name: string = "Alice";\n\n'
        "    work(): void {\n"
        "        this.run();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    # web/ui.ts
    (web / "ui.ts").write_text(
        'import { fetchUser } from "./api";\n\n'
        "export function renderUser(id: string): void {\n"
        "    fetchUser(id);\n"
        "}\n\n"
        "export const arrowHandler = (msg: string) => {\n"
        "    console.log(msg);\n"
        "};\n",
        encoding="utf-8",
    )

    # web/App.tsx
    (web / "App.tsx").write_text(
        'import React from "react";\n'
        'import { fetchUser } from "./api";\n\n'
        "export function App(): any {\n"
        '    fetchUser("app");\n'
        "    return <div>Hello Gladron</div>;\n"
        "}\n",
        encoding="utf-8",
    )

    # web/index.ts (re-export folder)
    (web / "index.ts").write_text(
        'export { fetchUser } from "./api";\n'
        'export { renderUser } from "./ui";\n',
        encoding="utf-8",
    )

    # web/broken.ts (syntax error)
    (web / "broken.ts").write_text(
        "export function broken( {\n",
        encoding="utf-8",
    )

    # Skipped files / directories:
    nm = repo_dir / "node_modules" / "pkg"
    nm.mkdir(parents=True, exist_ok=True)
    (nm / "index.ts").write_text("export const secret = 123;\n", encoding="utf-8")

    (web / "types.d.ts").write_text("declare const Global: string;\n", encoding="utf-8")

    (web / "big.ts").write_text("//" + "x" * 1_000_050 + "\n", encoding="utf-8")


def test_load_parsers_returns_three_parsers() -> None:
    """Verify load_parsers returns tree-sitter parsers for typescript, tsx, and javascript."""
    parsers = load_parsers()
    assert "typescript" in parsers
    assert "tsx" in parsers
    assert "javascript" in parsers
    for name, parser in parsers.items():
        assert isinstance(parser, tree_sitter.Parser), f"parser for {name} is not a tree_sitter.Parser"


def test_module_name_for_ts() -> None:
    """Verify standard module name computation for various TypeScript and JavaScript path patterns."""
    assert module_name_for_ts("web/api.ts") == "web/api"
    assert module_name_for_ts("web/App.tsx") == "web/App"
    assert module_name_for_ts("web/index.ts") == "web"
    assert module_name_for_ts("index.ts") == ""
    assert module_name_for_ts("src/utils/index.js") == "src/utils"
    assert module_name_for_ts("web\\api.ts") == "web/api"
    assert module_name_for_ts("./web/api.ts") == "web/api"


def test_resolve_relative_specifier() -> None:
    """Verify resolution of relative specifiers to available repository files."""
    available = {
        "web/api.ts",
        "web/ui.ts",
        "web/components/index.tsx",
    }
    assert resolve_relative_specifier("web/ui.ts", "./api", available) == "web/api.ts"
    assert resolve_relative_specifier("web/ui.ts", "./components", available) == "web/components/index.tsx"
    assert resolve_relative_specifier("web/ui.ts", "react", available) is None
    assert resolve_relative_specifier("web/ui.ts", "./missing", available) is None


def test_symbols_extraction(tmp_path: Path) -> None:
    """Verify extraction of FILE, FUNCTION, INTERFACE, TYPE, CLASS, and METHOD symbols."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    # FILE symbols
    assert "web/api.ts::web/api" in graph.symbols
    assert graph.symbols["web/api.ts::web/api"].kind == SymbolKind.FILE
    assert graph.symbols["web/api.ts::web/api"].language == "typescript"

    # FUNCTION symbols
    assert "web/api.ts::fetchUser" in graph.symbols
    fn_sym = graph.symbols["web/api.ts::fetchUser"]
    assert fn_sym.kind == SymbolKind.FUNCTION
    assert fn_sym.name == "fetchUser"
    assert fn_sym.line_start is not None and fn_sym.line_start >= 1

    # Arrow function
    assert "web/ui.ts::arrowHandler" in graph.symbols
    arrow_sym = graph.symbols["web/ui.ts::arrowHandler"]
    assert arrow_sym.kind == SymbolKind.FUNCTION
    assert arrow_sym.name == "arrowHandler"

    # INTERFACE and TYPE
    assert "web/types.ts::User" in graph.symbols
    assert graph.symbols["web/types.ts::User"].kind == SymbolKind.INTERFACE

    assert "web/types.ts::UserId" in graph.symbols
    assert graph.symbols["web/types.ts::UserId"].kind == SymbolKind.TYPE

    # CLASS and METHOD
    assert "web/models.ts::BaseEntity" in graph.symbols
    assert graph.symbols["web/models.ts::BaseEntity"].kind == SymbolKind.CLASS

    assert "web/models.ts::Member" in graph.symbols
    assert graph.symbols["web/models.ts::Member"].kind == SymbolKind.CLASS

    assert "web/models.ts::BaseEntity.run" in graph.symbols
    assert graph.symbols["web/models.ts::BaseEntity.run"].kind == SymbolKind.METHOD

    assert "web/models.ts::Member.work" in graph.symbols
    assert graph.symbols["web/models.ts::Member.work"].kind == SymbolKind.METHOD


def test_contains_edges(tmp_path: Path) -> None:
    """Verify structural CONTAINS edges linking files to top-level declarations and classes to methods."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    # File -> Class
    file_edges = graph.outgoing("web/models.ts::web/models", (EdgeKind.CONTAINS,))
    targets = {e.target for e in file_edges}
    assert "web/models.ts::BaseEntity" in targets
    assert "web/models.ts::Member" in targets
    for e in file_edges:
        assert e.confidence == Confidence.EXTRACTED

    # Class -> Method
    cls_edges = graph.outgoing("web/models.ts::Member", (EdgeKind.CONTAINS,))
    assert len(cls_edges) == 1
    assert cls_edges[0].target == "web/models.ts::Member.work"
    assert cls_edges[0].confidence == Confidence.EXTRACTED


def test_imports_edges(tmp_path: Path) -> None:
    """Verify IMPORTS edges for relative imports and re-export barrel files."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    # web/ui.ts imports from ./api
    ui_imports = graph.outgoing("web/ui.ts::web/ui", (EdgeKind.IMPORTS,))
    ui_targets = {e.target: e.confidence for e in ui_imports}
    assert "web/api.ts::web/api" in ui_targets
    assert ui_targets["web/api.ts::web/api"] == Confidence.EXTRACTED
    assert "web/api.ts::fetchUser" in ui_targets
    assert ui_targets["web/api.ts::fetchUser"] == Confidence.EXTRACTED

    # web/index.ts re-exports from ./api and ./ui
    index_imports = graph.outgoing("web/index.ts::web", (EdgeKind.IMPORTS,))
    index_targets = {e.target: e.confidence for e in index_imports}
    assert "web/api.ts::web/api" in index_targets
    assert "web/api.ts::fetchUser" in index_targets
    assert "web/ui.ts::web/ui" in index_targets
    assert "web/ui.ts::renderUser" in index_targets


def test_inherits_and_implements_edges(tmp_path: Path) -> None:
    """Verify INHERITS and IMPLEMENTS edges resolved across files and within the same file."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    # Member extends BaseEntity (same file)
    inherits_edges = graph.outgoing("web/models.ts::Member", (EdgeKind.INHERITS,))
    assert len(inherits_edges) == 1
    assert inherits_edges[0].target == "web/models.ts::BaseEntity"
    assert inherits_edges[0].confidence == Confidence.EXTRACTED

    # Member implements User (imported from ./types)
    implements_edges = graph.outgoing("web/models.ts::Member", (EdgeKind.IMPLEMENTS,))
    assert len(implements_edges) == 1
    assert implements_edges[0].target == "web/types.ts::User"
    assert implements_edges[0].confidence == Confidence.EXTRACTED


def test_calls_edges(tmp_path: Path) -> None:
    """Verify CALLS edges between caller and callee functions across modules."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    # renderUser calls fetchUser
    render_calls = graph.outgoing("web/ui.ts::renderUser", (EdgeKind.CALLS,))
    assert len(render_calls) == 1
    assert render_calls[0].target == "web/api.ts::fetchUser"
    assert render_calls[0].confidence == Confidence.EXTRACTED

    # App in App.tsx calls fetchUser
    app_calls = graph.outgoing("web/App.tsx::App", (EdgeKind.CALLS,))
    assert len(app_calls) == 1
    assert app_calls[0].target == "web/api.ts::fetchUser"
    assert app_calls[0].confidence == Confidence.EXTRACTED


def test_external_imports_noted_in_graph_notes(tmp_path: Path) -> None:
    """Verify non-relative imports are recorded in graph.notes and produce no edge."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    assert "external: react" in graph.notes
    assert not any("react" in e.target for e in graph.edges)


def test_syntax_errors_noted_but_indexing_continues(tmp_path: Path) -> None:
    """Verify syntax errors in broken files are recorded in notes without crashing indexer."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    assert "parse errors: web/broken.ts" in graph.notes
    # Ensure other valid files were indexed cleanly
    assert "web/api.ts::fetchUser" in graph.symbols
    assert "web/ui.ts::renderUser" in graph.symbols


def test_skipped_directories_and_files(tmp_path: Path) -> None:
    """Verify node_modules, *.d.ts files, and >1MB files are skipped."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path)

    assert not any("node_modules" in sid for sid in graph.symbols)
    assert not any("types.d.ts" in sid for sid in graph.symbols)
    assert not any("big.ts" in sid for sid in graph.symbols)


def test_determinism(tmp_path: Path) -> None:
    """Verify index_ts_repo produces byte-identical serialization across runs."""
    _populate_ts_sample_repo(tmp_path)
    g1 = index_ts_repo(tmp_path)
    g2 = index_ts_repo(tmp_path)

    doc1 = {
        "nodes": sorted([s.id for s in g1.symbols.values()]),
        "edges": sorted([(e.source, e.target, e.kind.value) for e in g1.edges]),
        "notes": sorted(g1.notes),
    }
    doc2 = {
        "nodes": sorted([s.id for s in g2.symbols.values()]),
        "edges": sorted([(e.source, e.target, e.kind.value) for e in g2.edges]),
        "notes": sorted(g2.notes),
    }
    bytes1 = json.dumps(doc1, sort_keys=True, indent=2).encode("utf-8")
    bytes2 = json.dumps(doc2, sort_keys=True, indent=2).encode("utf-8")
    assert bytes1 == bytes2


def test_provider_integration_with_default_indexers(tmp_path: Path) -> None:
    """Verify BuiltinAstProvider with default_indexers seamlessly merges Python and TypeScript."""
    _populate_ts_sample_repo(tmp_path)

    # Add a Python package alongside the TypeScript web code
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('"""Core package."""\n', encoding="utf-8")
    (pkg / "core.py").write_text(
        "class Engine:\n"
        "    def start(self) -> None:\n"
        '        print("starting")\n',
        encoding="utf-8",
    )

    out_dir = tmp_path / "out"
    provider = BuiltinAstProvider(extra_indexers=default_indexers())
    summary = provider.build(tmp_path, out_dir, commit="polyglot123")

    assert summary.provider == "builtin"
    assert summary.commit == "polyglot123"
    assert "python" in summary.languages
    assert "typescript" in summary.languages

    loaded = provider.load(out_dir)
    # Python symbols
    assert "pkg/core.py::Engine" in loaded.symbols
    assert "pkg/core.py::Engine.start" in loaded.symbols
    # TypeScript symbols
    assert "web/api.ts::fetchUser" in loaded.symbols
    assert "web/ui.ts::renderUser" in loaded.symbols

    # Query operates over both languages
    py_q = provider.query(out_dir, "Engine")
    assert py_q.ok is True
    assert "Engine (CLASS) pkg/core.py" in py_q.text

    ts_q = provider.query(out_dir, "fetchUser")
    assert ts_q.ok is True
    assert "fetchUser (FUNCTION) web/api.ts" in ts_q.text


def test_heuristic_fallback_for_unique_unimported_names(tmp_path: Path) -> None:
    """Verify unique simple names across repo resolve with HEURISTIC confidence; ambiguous are skipped."""
    web = tmp_path / "web"
    web.mkdir(parents=True, exist_ok=True)

    # Unique callee in mod1
    (web / "mod1.ts").write_text(
        "export function uniqueFunc(): void {\n"
        '    console.log("unique");\n'
        "}\n",
        encoding="utf-8",
    )

    # Caller in mod2 calling uniqueFunc without import
    (web / "mod2.ts").write_text(
        "export function caller(): void {\n"
        "    uniqueFunc();\n"
        "}\n",
        encoding="utf-8",
    )

    # Ambiguous callee in ambig1 and ambig2
    (web / "ambig1.ts").write_text(
        "export function duplicateName(): void {\n"
        '    console.log("1");\n'
        "}\n",
        encoding="utf-8",
    )
    (web / "ambig2.ts").write_text(
        "export function duplicateName(): void {\n"
        '    console.log("2");\n'
        "}\n",
        encoding="utf-8",
    )

    # Caller of ambiguous function
    (web / "ambig_caller.ts").write_text(
        "export function callDuplicate(): void {\n"
        "    duplicateName();\n"
        "}\n",
        encoding="utf-8",
    )

    graph = index_ts_repo(tmp_path)

    # Unique call resolves with HEURISTIC
    caller_calls = graph.outgoing("web/mod2.ts::caller", (EdgeKind.CALLS,))
    assert len(caller_calls) == 1
    assert caller_calls[0].target == "web/mod1.ts::uniqueFunc"
    assert caller_calls[0].confidence == Confidence.HEURISTIC

    # Ambiguous call produces no edge
    dup_calls = graph.outgoing("web/ambig_caller.ts::callDuplicate", (EdgeKind.CALLS,))
    assert len(dup_calls) == 0


def test_index_explicit_files_list(tmp_path: Path) -> None:
    """Verify passing explicit files list indexes only specified files."""
    _populate_ts_sample_repo(tmp_path)
    graph = index_ts_repo(tmp_path, files=["web/api.ts", "web/types.ts"])

    assert "web/api.ts::web/api" in graph.symbols
    assert "web/types.ts::web/types" in graph.symbols
    assert "web/ui.ts::web/ui" not in graph.symbols
