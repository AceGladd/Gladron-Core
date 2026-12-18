"""Tests for built-in Python AST code graph indexer and fallback provider."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.codemap.builtin_python import (
    BUILTIN_LIMITS_NOTE,
    BUILTIN_SCHEMA_VERSION,
    BuiltinAstProvider,
    index_python_repo,
    module_name_for,
)
from app.codemap.provider import (
    CodeGraph,
    Confidence,
    Edge,
    EdgeKind,
    ProbeResultTuple,
    Symbol,
    SymbolKind,
)
from app.core.errors import ExecError


def _populate_sample_repo(repo_dir: Path) -> None:
    pkg = repo_dir / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)

    (pkg / "__init__.py").write_text('"""Package root."""\n', encoding="utf-8")

    (pkg / "a.py").write_text(
        '"""Module A."""\n\n'
        "class Base:\n"
        "    def run(self) -> None:\n"
        '        print("Base running")\n\n'
        "class SubBase(Base):\n"
        "    def run(self) -> None:\n"
        '        print("SubBase running")\n',
        encoding="utf-8",
    )

    (pkg / "b.py").write_text(
        '"""Module B."""\n\n'
        "from pkg.a import Base\n\n"
        "class Child(Base):\n"
        "    def run(self) -> None:\n"
        '        print("Child running")\n\n'
        "def helper() -> None:\n"
        "    Base().run()\n",
        encoding="utf-8",
    )

    (pkg / "c.py").write_text(
        '"""Module C."""\n\n'
        "from pkg.b import helper\n\n"
        "def main() -> None:\n"
        "    helper()\n",
        encoding="utf-8",
    )

    (pkg / "rel.py").write_text(
        '"""Module Rel."""\n\n'
        "from .a import Base\n"
        "from .b import helper\n\n"
        "def rel_caller() -> None:\n"
        "    helper()\n",
        encoding="utf-8",
    )

    (pkg / "broken.py").write_text(
        "def broken_syntax(:\n",
        encoding="utf-8",
    )

    (pkg / "ambig1.py").write_text(
        '"""Module ambig1."""\n\n'
        "def ambig() -> None:\n"
        '    print("ambig1")\n',
        encoding="utf-8",
    )

    (pkg / "ambig2.py").write_text(
        '"""Module ambig2."""\n\n'
        "def ambig() -> None:\n"
        '    print("ambig2")\n',
        encoding="utf-8",
    )

    (pkg / "caller_ambig.py").write_text(
        '"""Module caller_ambig."""\n\n'
        "def call_ambig() -> None:\n"
        "    ambig()\n",
        encoding="utf-8",
    )

    # Big file exceeding MAX_FILE_BYTES (1,000,000 bytes)
    big_comment = "#" * 1_000_050 + "\n"
    (pkg / "big.py").write_text(big_comment, encoding="utf-8")

    # Skipped dirs
    venv_dir = repo_dir / ".venv" / "pkg"
    venv_dir.mkdir(parents=True, exist_ok=True)
    (venv_dir / "secret.py").write_text(
        '"""Secret module."""\n\ndef secret() -> None:\n    print("secret")\n',
        encoding="utf-8",
    )

    node_dir = repo_dir / "node_modules" / "pkg"
    node_dir.mkdir(parents=True, exist_ok=True)
    (node_dir / "npm.py").write_text(
        '"""Npm module."""\n\ndef npm_func() -> None:\n    print("npm")\n',
        encoding="utf-8",
    )


def test_module_name_for() -> None:
    """Verify conversion of repo-relative POSIX and Windows paths to dotted module names."""
    assert module_name_for("pkg/a.py") == "pkg.a"
    assert module_name_for("pkg/__init__.py") == "pkg"
    assert module_name_for("__init__.py") == ""
    assert module_name_for("a/b/c/d.py") == "a.b.c.d"
    assert module_name_for("pkg\\a.py") == "pkg.a"
    assert module_name_for("./pkg/a.py") == "pkg.a"
    assert module_name_for("mod.py") == "mod"


def test_symbols_and_kinds(tmp_path: Path) -> None:
    """Verify extraction of FILE, CLASS, FUNCTION, METHOD symbols and their metadata."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    # File symbols
    assert "pkg/a.py::pkg.a" in graph.symbols
    file_sym = graph.symbols["pkg/a.py::pkg.a"]
    assert file_sym.kind == SymbolKind.FILE
    assert file_sym.file == "pkg/a.py"
    assert file_sym.language == "python"

    # Class symbols
    assert "pkg/a.py::Base" in graph.symbols
    base_sym = graph.symbols["pkg/a.py::Base"]
    assert base_sym.kind == SymbolKind.CLASS
    assert base_sym.name == "Base"
    assert base_sym.qualified_name == "Base"
    assert base_sym.line_start == 3
    assert base_sym.line_end == 5

    # Method symbols
    assert "pkg/a.py::Base.run" in graph.symbols
    method_sym = graph.symbols["pkg/a.py::Base.run"]
    assert method_sym.kind == SymbolKind.METHOD
    assert method_sym.name == "run"
    assert method_sym.qualified_name == "Base.run"

    # Function symbols
    assert "pkg/b.py::helper" in graph.symbols
    fn_sym = graph.symbols["pkg/b.py::helper"]
    assert fn_sym.kind == SymbolKind.FUNCTION
    assert fn_sym.name == "helper"

    assert "pkg/c.py::main" in graph.symbols
    assert graph.symbols["pkg/c.py::main"].kind == SymbolKind.FUNCTION

    assert "pkg/rel.py::rel_caller" in graph.symbols
    assert graph.symbols["pkg/rel.py::rel_caller"].kind == SymbolKind.FUNCTION


def test_contains_edges(tmp_path: Path) -> None:
    """Verify structural CONTAINS edges linking files to classes/functions and classes to methods."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    # File -> Class & Subclass
    file_edges = graph.outgoing("pkg/a.py::pkg.a", (EdgeKind.CONTAINS,))
    targets = {e.target for e in file_edges}
    assert "pkg/a.py::Base" in targets
    assert "pkg/a.py::SubBase" in targets
    for e in file_edges:
        assert e.confidence == Confidence.EXTRACTED

    # Class -> Method
    cls_edges = graph.outgoing("pkg/a.py::Base", (EdgeKind.CONTAINS,))
    assert len(cls_edges) == 1
    assert cls_edges[0].target == "pkg/a.py::Base.run"
    assert cls_edges[0].confidence == Confidence.EXTRACTED


def test_imports_edges_absolute_and_relative(tmp_path: Path) -> None:
    """Verify extraction of module and symbol IMPORTS edges for absolute and relative imports."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    # Absolute import in pkg/b.py: from pkg.a import Base
    b_edges = graph.outgoing("pkg/b.py::pkg.b", (EdgeKind.IMPORTS,))
    b_targets = {e.target: e.confidence for e in b_edges}
    assert "pkg/a.py::pkg.a" in b_targets
    assert b_targets["pkg/a.py::pkg.a"] == Confidence.EXTRACTED
    assert "pkg/a.py::Base" in b_targets
    assert b_targets["pkg/a.py::Base"] == Confidence.EXTRACTED

    # Absolute import in pkg/c.py: from pkg.b import helper
    c_edges = graph.outgoing("pkg/c.py::pkg.c", (EdgeKind.IMPORTS,))
    c_targets = {e.target: e.confidence for e in c_edges}
    assert "pkg/b.py::pkg.b" in c_targets
    assert "pkg/b.py::helper" in c_targets

    # Relative imports in pkg/rel.py: from .a import Base; from .b import helper
    rel_edges = graph.outgoing("pkg/rel.py::pkg.rel", (EdgeKind.IMPORTS,))
    rel_targets = {e.target: e.confidence for e in rel_edges}
    assert "pkg/a.py::pkg.a" in rel_targets
    assert "pkg/a.py::Base" in rel_targets
    assert "pkg/b.py::pkg.b" in rel_targets
    assert "pkg/b.py::helper" in rel_targets


def test_inherits_edges_extracted(tmp_path: Path) -> None:
    """Verify INHERITS edges across files and within the same file with EXTRACTED confidence."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    # Cross-file inheritance: Child(Base)
    child_edges = graph.outgoing("pkg/b.py::Child", (EdgeKind.INHERITS,))
    assert len(child_edges) == 1
    assert child_edges[0].target == "pkg/a.py::Base"
    assert child_edges[0].confidence == Confidence.EXTRACTED

    # Same-file inheritance: SubBase(Base)
    sub_edges = graph.outgoing("pkg/a.py::SubBase", (EdgeKind.INHERITS,))
    assert len(sub_edges) == 1
    assert sub_edges[0].target == "pkg/a.py::Base"
    assert sub_edges[0].confidence == Confidence.EXTRACTED


def test_calls_edges_main_to_helper_extracted_and_helper_to_run_extracted(tmp_path: Path) -> None:
    """Verify CALLS edges with EXTRACTED confidence for both function and method calls."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    # main() calls helper()
    main_calls = graph.outgoing("pkg/c.py::main", (EdgeKind.CALLS,))
    assert len(main_calls) == 1
    assert main_calls[0].target == "pkg/b.py::helper"
    assert main_calls[0].confidence == Confidence.EXTRACTED

    # helper() calls Base().run(), which in AST is a constructor call Base() and method call Base().run()
    helper_calls = graph.outgoing("pkg/b.py::helper", (EdgeKind.CALLS,))
    assert len(helper_calls) == 2
    helper_targets = {e.target: e.confidence for e in helper_calls}
    assert "pkg/a.py::Base.run" in helper_targets
    assert helper_targets["pkg/a.py::Base.run"] == Confidence.EXTRACTED
    assert "pkg/a.py::Base" in helper_targets
    assert helper_targets["pkg/a.py::Base"] == Confidence.EXTRACTED

    # rel_caller() calls helper()
    rel_calls = graph.outgoing("pkg/rel.py::rel_caller", (EdgeKind.CALLS,))
    assert len(rel_calls) == 1
    assert rel_calls[0].target == "pkg/b.py::helper"
    assert rel_calls[0].confidence == Confidence.EXTRACTED


def test_ambiguous_calls_and_bases_produce_no_edge(tmp_path: Path) -> None:
    """Verify unimported ambiguous simple names across repository do not produce heuristic edges."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    # call_ambig calls ambig(), which exists in pkg/ambig1.py and pkg/ambig2.py without import
    ambig_calls = graph.outgoing("pkg/caller_ambig.py::call_ambig", (EdgeKind.CALLS,))
    assert len(ambig_calls) == 0


def test_syntax_error_file_noted_in_graph_notes(tmp_path: Path) -> None:
    """Verify syntax error in broken file is recorded in graph.notes and symbols skipped."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    assert "syntax error: pkg/broken.py" in graph.notes
    assert not any("broken.py" in s for s in graph.symbols)


def test_skipped_directories_and_large_files(tmp_path: Path) -> None:
    """Verify blacklisted directories (.venv, node_modules) and >1MB files are not indexed."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    assert not any(".venv" in s for s in graph.symbols)
    assert not any("node_modules" in s for s in graph.symbols)
    assert not any(s.startswith("pkg/big.py") for s in graph.symbols)


def test_deterministic_output(tmp_path: Path) -> None:
    """Verify identical repo generates byte-identical graph.json across repeated runs."""
    _populate_sample_repo(tmp_path)
    provider = BuiltinAstProvider()

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"

    provider.build(tmp_path, out1)
    provider.build(tmp_path, out2)

    bytes1 = (out1 / "graph.json").read_bytes()
    bytes2 = (out2 / "graph.json").read_bytes()
    assert bytes1 == bytes2


def test_provider_build_and_load_round_trip(tmp_path: Path) -> None:
    """Verify provider build and load roundtrip with extra indexers."""
    _populate_sample_repo(tmp_path)

    def extra_indexer(repo: Path) -> CodeGraph:
        extra_sym = Symbol(
            id="extra/mod.py::custom",
            name="custom",
            qualified_name="custom",
            kind=SymbolKind.FUNCTION,
            file="extra/mod.py",
            line_start=1,
            line_end=5,
            language="python",
        )
        extra_target = Symbol(
            id="extra/mod.py::callee",
            name="callee",
            qualified_name="callee",
            kind=SymbolKind.FUNCTION,
            file="extra/mod.py",
            line_start=6,
            line_end=10,
            language="python",
        )
        extra_edge = Edge(
            source="extra/mod.py::custom",
            target="extra/mod.py::callee",
            kind=EdgeKind.CALLS,
            confidence=Confidence.EXTRACTED,
            provenance="extra",
        )
        return CodeGraph(
            symbols=[extra_sym, extra_target],
            edges=[extra_edge],
            notes=["extra indexer note"],
        )

    provider = BuiltinAstProvider(extra_indexers=[extra_indexer])
    out_dir = tmp_path / "out"

    summary = provider.build(tmp_path, out_dir, commit="testcommit123")
    assert summary.provider == "builtin"
    assert summary.commit == "testcommit123"
    assert summary.schema_version == BUILTIN_SCHEMA_VERSION
    assert summary.degraded is False
    assert "python" in summary.languages
    assert BUILTIN_LIMITS_NOTE in summary.notes
    assert "syntax error: pkg/broken.py" in summary.notes
    assert "extra indexer note" in summary.notes

    loaded = provider.load(out_dir)
    assert "extra/mod.py::custom" in loaded.symbols
    assert "extra/mod.py::callee" in loaded.symbols
    extra_calls = loaded.outgoing("extra/mod.py::custom", (EdgeKind.CALLS,))
    assert len(extra_calls) == 1
    assert extra_calls[0].target == "extra/mod.py::callee"


def test_provider_query_path_explain(tmp_path: Path) -> None:
    """Verify query, path, and explain operations of BuiltinAstProvider."""
    _populate_sample_repo(tmp_path)
    provider = BuiltinAstProvider()
    out_dir = tmp_path / "out"
    provider.build(tmp_path, out_dir)

    # 1. Query
    q_hit = provider.query(out_dir, "helper")
    assert q_hit.ok is True
    assert q_hit.exit_code == 0
    assert "helper (FUNCTION) pkg/b.py" in q_hit.text

    q_miss = provider.query(out_dir, "nonexistent_symbol_search")
    assert q_miss.ok is False
    assert q_miss.exit_code == 4
    assert "no node matches query" in q_miss.text

    # 2. Path (BFS shortest path)
    # Direct path from main -> helper -> Base.run
    p_hit = provider.path(out_dir, "pkg/c.py::main", "pkg/a.py::Base.run")
    assert p_hit.ok is True
    assert p_hit.exit_code == 0
    assert "path: pkg/c.py::main -> pkg/b.py::helper -> pkg/a.py::Base.run" in p_hit.text

    # Path to self
    p_self = provider.path(out_dir, "pkg/c.py::main", "pkg/c.py::main")
    assert p_self.ok is True
    assert p_self.exit_code == 0
    assert p_self.text == "path: pkg/c.py::main"

    # No reverse path
    p_rev = provider.path(out_dir, "pkg/a.py::Base.run", "pkg/c.py::main")
    assert p_rev.ok is False
    assert p_rev.exit_code == 4
    assert "no path found" in p_rev.text

    # Nonexistent node
    p_miss = provider.path(out_dir, "pkg/c.py::main", "phantom_node")
    assert p_miss.ok is False
    assert p_miss.exit_code == 4
    assert "symbol not found" in p_miss.text

    # 3. Explain
    exp_hit = provider.explain(out_dir, "pkg/b.py::helper")
    assert exp_hit.ok is True
    assert exp_hit.exit_code == 0
    assert "incoming (" in exp_hit.text
    assert "outgoing (" in exp_hit.text
    assert "pkg/a.py::Base.run" in exp_hit.text

    exp_miss = provider.explain(out_dir, "unknown_symbol_xyz")
    assert exp_miss.ok is False
    assert exp_miss.exit_code == 4
    assert "symbol unknown_symbol_xyz not found" in exp_miss.text


def test_provider_update_reflects_changes(tmp_path: Path) -> None:
    """Verify provider.update rebuilds index and reflects added symbols."""
    _populate_sample_repo(tmp_path)
    provider = BuiltinAstProvider()
    out_dir = tmp_path / "out"

    initial_summary = provider.build(tmp_path, out_dir, commit="c1")
    initial_count = initial_summary.node_count

    # Add a new file
    new_file = tmp_path / "pkg" / "d.py"
    new_file.write_text(
        '"""Module D."""\n\ndef newly_added() -> None:\n    print("newly added")\n',
        encoding="utf-8",
    )

    updated_summary = provider.update(tmp_path, out_dir, commit="c2")
    assert updated_summary.commit == "c2"
    assert updated_summary.node_count > initial_count

    loaded = provider.load(out_dir)
    assert "pkg/d.py::newly_added" in loaded.symbols


def test_ground_truth_recall(tmp_path: Path) -> None:
    """Verify 100% recall against known ground-truth edges in the sample repository."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path)

    expected_edges = [
        # Imports
        ("pkg/b.py::pkg.b", "pkg/a.py::pkg.a", EdgeKind.IMPORTS),
        ("pkg/b.py::pkg.b", "pkg/a.py::Base", EdgeKind.IMPORTS),
        ("pkg/c.py::pkg.c", "pkg/b.py::pkg.b", EdgeKind.IMPORTS),
        ("pkg/c.py::pkg.c", "pkg/b.py::helper", EdgeKind.IMPORTS),
        # Inherits
        ("pkg/b.py::Child", "pkg/a.py::Base", EdgeKind.INHERITS),
        # Calls
        ("pkg/c.py::main", "pkg/b.py::helper", EdgeKind.CALLS),
        ("pkg/b.py::helper", "pkg/a.py::Base.run", EdgeKind.CALLS),
    ]

    edge_set = {(e.source, e.target, e.kind) for e in graph.edges}
    found_count = 0
    for expected in expected_edges:
        if expected in edge_set:
            found_count += 1

    recall = found_count / len(expected_edges)
    assert recall == 1.0


def test_provider_probe() -> None:
    """Verify probe returns a tuple/ProbeResult compatible structure with ok and detail."""
    provider = BuiltinAstProvider()
    probe_res = provider.probe()
    assert isinstance(probe_res, ProbeResultTuple)
    assert probe_res.ok is True
    assert probe_res.detail == BUILTIN_LIMITS_NOTE

    ok, detail = probe_res
    assert ok is True
    assert detail == BUILTIN_LIMITS_NOTE


def test_provider_load_errors(tmp_path: Path) -> None:
    """Verify load raises ExecError on missing, corrupted, or non-object graph.json."""
    provider = BuiltinAstProvider()

    # Missing graph.json
    with pytest.raises(ExecError, match=r"graph\.json not found"):
        provider.load(tmp_path / "nonexistent")

    # Corrupt JSON
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / "graph.json").write_text("{invalid json", encoding="utf-8")
    with pytest.raises(ExecError, match=r"corrupt graph\.json"):
        provider.load(corrupt_dir)

    # Non-dict JSON root
    arr_dir = tmp_path / "arr"
    arr_dir.mkdir(parents=True, exist_ok=True)
    (arr_dir / "graph.json").write_text("[]\n", encoding="utf-8")
    with pytest.raises(ExecError, match="root must be an object"):
        provider.load(arr_dir)


def test_index_explicit_files_list(tmp_path: Path) -> None:
    """Verify passing explicit files list to index_python_repo indexes only those files."""
    _populate_sample_repo(tmp_path)
    graph = index_python_repo(tmp_path, files=["pkg/a.py", "pkg/c.py"])

    assert "pkg/a.py::pkg.a" in graph.symbols
    assert "pkg/c.py::pkg.c" in graph.symbols
    assert "pkg/b.py::pkg.b" not in graph.symbols


def test_index_python_repo_skips_virtualenvs_and_tool_caches(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "real_mod.py").write_text(
        "def real_fn() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    for skip_dir in (
        ".venv-spikes",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".hypothesis",
        ".gladron_brain",
        "custom-venv",
    ):
        d = tmp_path / skip_dir / "nested"
        d.mkdir(parents=True)
        (d / "noise.py").write_text("def noise_fn() -> int:\n    return 0\n", encoding="utf-8")

    graph = index_python_repo(tmp_path)
    assert "src/real_mod.py::src.real_mod" in graph.symbols
    assert "src/real_mod.py::real_fn" in graph.symbols
    assert not any("noise" in key for key in graph.symbols)


def test_index_multilang_ts_js_rust_symbols_imports_and_status(tmp_path: Path) -> None:
    """Verify .ts/.tsx/.js/.rs indexing, IMPORTS edges, target skip, and non-degraded status."""
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "api.py").write_text("def handle() -> int:\n    return 1\n", encoding="utf-8")

    (tmp_path / "frontend" / "src" / "components").mkdir(parents=True)
    (tmp_path / "frontend" / "src" / "utils.js").write_text(
        "export function helperUtil(x) {\n  return x + 1;\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend" / "src" / "types.ts").write_text(
        "export interface UserConfig {\n  name: string;\n}\n"
        "export type Mode = 'agent' | 'ask';\n"
        "export class ClientService {\n  ping() { return true; }\n}\n"
        "function internalFn() { return 0; }\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend" / "src" / "components" / "Widget.tsx").write_text(
        "import { UserConfig } from '../types';\n"
        "import { helperUtil } from '../utils';\n"
        "export const Widget = () => {\n  return helperUtil(1);\n};\n",
        encoding="utf-8",
    )

    (tmp_path / "src-tauri" / "src").mkdir(parents=True)
    (tmp_path / "src-tauri" / "src" / "config.rs").write_text(
        "pub struct AppConfig {\n    pub port: u16,\n}\n"
        "struct InternalState {\n    ready: bool,\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "src-tauri" / "src" / "main.rs").write_text(
        "mod config;\n"
        "use crate::config::AppConfig;\n"
        "pub fn start_app() {}\n"
        "fn init_logger() {}\n",
        encoding="utf-8",
    )

    # Excluded build artifacts in target/ and .gladron_staging/
    (tmp_path / "target" / "debug").mkdir(parents=True)
    (tmp_path / "target" / "debug" / "gen.rs").write_text("pub fn noise_rs() {}\n", encoding="utf-8")
    (tmp_path / ".gladron_staging").mkdir()
    (tmp_path / ".gladron_staging" / "staged.ts").write_text(
        "export function noiseTs() {}\n", encoding="utf-8"
    )

    out_dir = tmp_path / "out_multi"
    provider = BuiltinAstProvider()
    summary = provider.build(tmp_path, out_dir, commit="abc1234")

    assert summary.degraded is False
    assert summary.node_count > 0
    assert summary.languages == ["javascript", "python", "rust", "typescript"]

    loaded = provider.load(out_dir)
    assert "frontend/src/types.ts::UserConfig" in loaded.symbols
    assert loaded.symbols["frontend/src/types.ts::UserConfig"].kind == SymbolKind.INTERFACE
    assert loaded.symbols["frontend/src/types.ts::Mode"].kind == SymbolKind.TYPE
    assert loaded.symbols["frontend/src/types.ts::ClientService"].kind == SymbolKind.CLASS
    assert loaded.symbols["frontend/src/types.ts::internalFn"].kind == SymbolKind.FUNCTION
    widget_sym = loaded.symbols["frontend/src/components/Widget.tsx::Widget"]
    assert widget_sym.line_start == 3
    assert widget_sym.line_end == 5
    assert loaded.symbols["frontend/src/utils.js::helperUtil"].language == "javascript"

    assert "src-tauri/src/config.rs::AppConfig" in loaded.symbols
    assert "src-tauri/src/config.rs::InternalState" in loaded.symbols
    assert "src-tauri/src/main.rs::start_app" in loaded.symbols
    assert "src-tauri/src/main.rs::init_logger" in loaded.symbols
    assert not any("noise_rs" in sid or "noiseTs" in sid for sid in loaded.symbols)

    ts_imports = loaded.outgoing("frontend/src/components/Widget.tsx::__file__", (EdgeKind.IMPORTS,))
    assert {edge.target for edge in ts_imports} == {
        "frontend/src/types.ts::__file__",
        "frontend/src/utils.js::__file__",
    }

    rs_imports = loaded.outgoing("src-tauri/src/main.rs::__file__", (EdgeKind.IMPORTS,))
    assert {edge.target for edge in rs_imports} == {"src-tauri/src/config.rs::__file__"}

    # Empty repository still reports degraded=True
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    empty_summary = provider.build(empty_repo, tmp_path / "out_empty")
    assert empty_summary.node_count == 0
    assert empty_summary.degraded is True
