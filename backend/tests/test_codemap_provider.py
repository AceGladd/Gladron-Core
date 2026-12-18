"""Tests for code graph domain model, in-memory graph, and provider registry."""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest

from app.codemap.provider import (
    CodeGraph,
    Confidence,
    Edge,
    EdgeKind,
    GraphSummary,
    QueryResult,
    Symbol,
    SymbolKind,
)
from app.codemap.registry import ProviderRegistry
from app.core.errors import ConfigError, ExecError, ValidationFailure
from app.core.types import ProbeResult


class FakeProvider:
    """Minimal test fake satisfying CodeGraphProvider protocol."""

    def __init__(self, name: str, *, ok: bool = True, detail: str = "ok") -> None:
        self.name = name
        self.ok = ok
        self.detail = detail

    def probe(self) -> ProbeResult:
        return ProbeResult(name=self.name, ok=self.ok, detail=self.detail)

    def build(self, repo: Path, out_dir: Path, *, commit: str | None) -> GraphSummary:
        return GraphSummary(provider=self.name, node_count=0, edge_count=0, degraded=not self.ok)

    def update(self, repo: Path, out_dir: Path, *, commit: str | None) -> GraphSummary:
        return GraphSummary(provider=self.name, node_count=0, edge_count=0, degraded=not self.ok)

    def load(self, out_dir: Path) -> CodeGraph:
        return CodeGraph(symbols=(), edges=())

    def query(self, out_dir: Path, question: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="query result", exit_code=0, truncated=False)

    def path(self, out_dir: Path, source: str, target: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="path result", exit_code=0, truncated=False)

    def explain(self, out_dir: Path, symbol: str, *, timeout_s: float = 30.0) -> QueryResult:
        return QueryResult(ok=True, text="explain result", exit_code=0, truncated=False)


FILE1: Final[str] = "app/core.py"
FILE2: Final[str] = "app/service.py"
FILE3: Final[str] = "app/client.py"


def _sample_symbols() -> list[Symbol]:
    return [
        Symbol(
            id="s1",
            name="app.core",
            qualified_name="app.core",
            kind=SymbolKind.MODULE,
            file=FILE1,
            line_start=1,
            line_end=50,
        ),
        Symbol(
            id="s2",
            name="BaseService",
            qualified_name="app.core.BaseService",
            kind=SymbolKind.CLASS,
            file=FILE1,
            line_start=10,
            line_end=30,
        ),
        Symbol(
            id="s3",
            name="helper_func",
            qualified_name="app.core.helper_func",
            kind=SymbolKind.FUNCTION,
            file=FILE1,
            line_start=35,
            line_end=45,
        ),
        Symbol(
            id="s4",
            name="AppService",
            qualified_name="app.service.AppService",
            kind=SymbolKind.CLASS,
            file=FILE2,
            line_start=5,
            line_end=40,
        ),
        Symbol(
            id="s5",
            name="run_service",
            qualified_name="app.service.run_service",
            kind=SymbolKind.FUNCTION,
            file=FILE2,
            line_start=45,
            line_end=60,
        ),
        Symbol(
            id="s6",
            name="client_entry",
            qualified_name="app.client.client_entry",
            kind=SymbolKind.FUNCTION,
            file=FILE3,
            line_start=1,
            line_end=20,
        ),
    ]


def _sample_edges() -> list[Edge]:
    return [
        Edge(
            source="s4",
            target="s2",
            kind=EdgeKind.INHERITS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
        Edge(
            source="s5",
            target="s3",
            kind=EdgeKind.CALLS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
        Edge(
            source="s6",
            target="s5",
            kind=EdgeKind.CALLS,
            confidence=Confidence.INFERRED,
            provenance="heuristics",
        ),
        Edge(
            source="s5",
            target="s3",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
        Edge(
            source="s6",
            target="s5",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
    ]


def test_symbol_file_validation() -> None:
    """Symbol validates file path: rejects parent traversal, drive letters, and invalid forms."""
    # Rejects parent traversal ..
    with pytest.raises(ValidationFailure, match=r"relative traversal '\.\.' forbidden"):
        Symbol(
            id="x1",
            name="X",
            kind=SymbolKind.CLASS,
            file="../x",
        )

    with pytest.raises(ValidationFailure, match=r"relative traversal '\.\.' forbidden"):
        Symbol(
            id="x2",
            name="X",
            kind=SymbolKind.CLASS,
            file="sub/../file.py",
        )

    # Rejects drive letters
    with pytest.raises(ValidationFailure, match=r"drive letter or colon is forbidden"):
        Symbol(
            id="x3",
            name="X",
            kind=SymbolKind.CLASS,
            file="C:/x",
        )

    # Rejects absolute path
    with pytest.raises(ValidationFailure, match=r"file path must be repo-relative"):
        Symbol(
            id="x4",
            name="X",
            kind=SymbolKind.CLASS,
            file="/etc/passwd",
        )

    # Rejects backslash
    with pytest.raises(ValidationFailure, match=r"file path must be POSIX"):
        Symbol(
            id="x5",
            name="X",
            kind=SymbolKind.CLASS,
            file="app\\core.py",
        )

    # Valid relative path succeeds
    s = Symbol(id="x6", name="X", kind=SymbolKind.CLASS, file="app/core.py")
    assert s.file == "app/core.py"


def test_code_graph_symbols_and_files() -> None:
    """CodeGraph returns files set and orders symbols_in_file by line numbers."""
    graph = CodeGraph(_sample_symbols(), _sample_edges())

    assert graph.files() == frozenset({FILE1, FILE2, FILE3})

    syms_file1 = graph.symbols_in_file(FILE1)
    assert [s.id for s in syms_file1] == ["s1", "s2", "s3"]

    syms_file2 = graph.symbols_in_file(FILE2)
    assert [s.id for s in syms_file2] == ["s4", "s5"]


def test_code_graph_outgoing_and_incoming_with_kind_filters() -> None:
    """CodeGraph filters outgoing and incoming edges by EdgeKind."""
    graph = CodeGraph(_sample_symbols(), _sample_edges())

    # Outgoing from s5: CALLS s3 and IMPORTS s3
    out_all = graph.outgoing("s5")
    assert len(out_all) == 2

    out_calls = graph.outgoing("s5", kinds=[EdgeKind.CALLS])
    assert len(out_calls) == 1
    assert out_calls[0].target == "s3"

    out_inherits = graph.outgoing("s5", kinds=[EdgeKind.INHERITS])
    assert out_inherits == []

    # Incoming to s3: CALLS from s5 and IMPORTS from s5
    in_all = graph.incoming("s3")
    assert len(in_all) == 2

    in_calls = graph.incoming("s3", kinds=[EdgeKind.CALLS])
    assert len(in_calls) == 1
    assert in_calls[0].source == "s5"


def test_code_graph_dependents_bfs_and_depth_limits() -> None:
    """CodeGraph computes reverse closure over incoming edges and enforces depth range."""
    graph = CodeGraph(_sample_symbols(), _sample_edges())

    # Dependents of s3:
    # distance 1: s5 (calls & imports s3)
    # distance 2: s6 (calls & imports s5)
    dep_depth1 = graph.dependents(["s3"], depth=1)
    assert dep_depth1 == {"s5": 1}
    assert "s3" not in dep_depth1

    dep_depth2 = graph.dependents(["s3"], depth=2)
    assert dep_depth2 == {"s5": 1, "s6": 2}
    assert "s3" not in dep_depth2

    dep_depth3 = graph.dependents(["s3"], depth=3)
    assert dep_depth3 == {"s5": 1, "s6": 2}

    # Filtered by edge kind
    dep_inferred_only = graph.dependents(["s3"], depth=2, kinds=[EdgeKind.CALLS])
    assert dep_inferred_only == {"s5": 1, "s6": 2}

    # Depth 0 returns empty dict
    assert graph.dependents(["s3"], depth=0) == {}

    # Depth validation (< 0 or > 10)
    with pytest.raises(ValidationFailure, match=r"depth must be between 0 and 10"):
        graph.dependents(["s3"], depth=-1)

    with pytest.raises(ValidationFailure, match=r"depth must be between 0 and 10"):
        graph.dependents(["s3"], depth=11)


def test_code_graph_cycles_do_not_loop_forever() -> None:
    """BFS traversal over cyclic dependencies terminates cleanly."""
    c1 = Symbol(id="c1", name="C1", kind=SymbolKind.CLASS, file="cycle.py")
    c2 = Symbol(id="c2", name="C2", kind=SymbolKind.CLASS, file="cycle.py")
    edge_1_2 = Edge(
        source="c1", target="c2", kind=EdgeKind.CALLS, confidence=Confidence.EXTRACTED, provenance="ast"
    )
    edge_2_1 = Edge(
        source="c2", target="c1", kind=EdgeKind.CALLS, confidence=Confidence.EXTRACTED, provenance="ast"
    )

    cycle_graph = CodeGraph([c1, c2], [edge_1_2, edge_2_1])
    deps = cycle_graph.dependents(["c1"], depth=5)
    assert deps == {"c2": 1}


def test_code_graph_find_exact_and_qualified_suffix() -> None:
    """CodeGraph.find matches exact name and qualified-name suffix, sorted by file/line."""
    graph = CodeGraph(_sample_symbols(), _sample_edges())

    # Exact name match
    res_exact = graph.find("BaseService")
    assert len(res_exact) == 1
    assert res_exact[0].id == "s2"

    # Qualified suffix match
    res_suffix = graph.find("core.BaseService")
    assert len(res_suffix) == 1
    assert res_suffix[0].id == "s2"

    res_full_qualified = graph.find("app.core.BaseService")
    assert len(res_full_qualified) == 1
    assert res_full_qualified[0].id == "s2"

    # Non-existent
    assert graph.find("NonExistent") == []


def test_code_graph_file_import_graph() -> None:
    """CodeGraph computes file-level import graph across distinct files."""
    graph = CodeGraph(_sample_symbols(), _sample_edges())
    imports = graph.file_import_graph()

    assert imports[FILE1] == frozenset()
    assert imports[FILE2] == frozenset({FILE1})
    assert imports[FILE3] == frozenset({FILE2})


def test_code_graph_dedup_and_dropped_unknown_endpoints() -> None:
    """Duplicate edges are merged, and edges with unknown endpoints are dropped and counted."""
    sym = Symbol(id="k1", name="K1", kind=SymbolKind.CLASS, file="k.py")
    edge_valid = Edge(
        source="k1",
        target="k1",
        kind=EdgeKind.CALLS,
        confidence=Confidence.EXTRACTED,
        provenance="ast",
    )
    edge_unknown_target = Edge(
        source="k1",
        target="unknown_id",
        kind=EdgeKind.CALLS,
        confidence=Confidence.EXTRACTED,
        provenance="ast",
    )
    edge_unknown_source = Edge(
        source="unknown_id",
        target="k1",
        kind=EdgeKind.CALLS,
        confidence=Confidence.EXTRACTED,
        provenance="ast",
    )

    # Supply duplicate valid edges and unknown endpoints
    graph = CodeGraph(
        [sym],
        [edge_valid, edge_valid, edge_unknown_target, edge_unknown_source],
    )

    assert len(graph.edges) == 1
    assert graph.edges[0] == edge_valid
    assert graph.dropped_edges == 2


def test_code_graph_low_confidence_share() -> None:
    """CodeGraph calculates low_confidence_share accurately."""
    # 4 EXTRACTED, 1 INFERRED -> 1/5 = 0.2
    graph = CodeGraph(_sample_symbols(), _sample_edges())
    assert graph.low_confidence_share() == pytest.approx(0.2)

    # Empty edges -> 0.0
    empty_graph = CodeGraph(_sample_symbols(), [])
    assert empty_graph.low_confidence_share() == 0.0


def test_provider_registry_resolution_and_fallback() -> None:
    """ProviderRegistry handles healthy preferred, fallback with degraded flag, and both failing."""
    prov_fast = FakeProvider("fast", ok=True, detail="fast provider healthy")
    prov_builtin = FakeProvider("builtin", ok=True, detail="builtin provider healthy")

    registry = ProviderRegistry(
        {"fast": prov_fast, "builtin": prov_builtin},
        preferred="fast",
        fallback="builtin",
    )

    assert registry.get("fast") is prov_fast
    assert "fast" in registry.providers()

    # Case 1: Preferred is healthy -> not degraded
    selected, degraded = registry.resolve()
    assert selected.name == "fast"
    assert degraded is False
    assert len(registry.events) == 0

    # Case 2: Preferred fails -> fallback with degraded=True and event recorded
    prov_fast.ok = False
    prov_fast.detail = "binary not installed"
    selected2, degraded2 = registry.resolve()
    assert selected2.name == "builtin"
    assert degraded2 is True
    assert len(registry.events) == 1
    assert "binary not installed" in registry.events[0]
    assert "falling back to 'builtin'" in registry.events[0]

    # Case 3: Both fail -> ExecError
    prov_builtin.ok = False
    prov_builtin.detail = "parse failure"
    with pytest.raises(ExecError, match="no code graph provider available"):
        registry.resolve()


def test_provider_registry_unknown_names() -> None:
    """ProviderRegistry raises ConfigError on missing preferred, fallback, or get names."""
    prov = FakeProvider("builtin")

    with pytest.raises(ConfigError, match=r"preferred provider 'unknown' is not registered"):
        ProviderRegistry({"builtin": prov}, preferred="unknown", fallback="builtin")

    with pytest.raises(ConfigError, match=r"fallback provider 'unknown' is not registered"):
        ProviderRegistry({"builtin": prov}, preferred="builtin", fallback="unknown")

    reg = ProviderRegistry({"builtin": prov}, preferred="builtin", fallback="builtin")
    with pytest.raises(ConfigError, match=r"provider 'nonexistent' is not registered"):
        reg.get("nonexistent")


def test_builtin_provider_indexes_jsx_mjs_and_rust_symbols(tmp_path: Path) -> None:
    """BuiltinAstProvider indexes JS/JSX/MJS, TS/TSX, and Rust symbols without git."""
    from app.codemap.builtin_python import BuiltinAstProvider

    repo = tmp_path / "polyglot_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "helper.mjs").write_text(
        "export function formatTitle(name) { return name.trim(); }\n",
        encoding="utf-8",
    )
    (repo / "src" / "Card.jsx").write_text(
        "import { formatTitle } from './helper.mjs';\n"
        "export class CardWidget {}\n"
        "export function renderCard() { return formatTitle('ok'); }\n",
        encoding="utf-8",
    )
    (repo / "src" / "lib.rs").write_text(
        "pub enum StatusKind { Ready, Busy }\n"
        "pub trait Runner { fn step(&self); }\n"
        "pub struct Engine;\n"
        "impl Engine { pub fn start(&self) {} }\n"
        "pub fn boot_engine() {}\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "codemap_out"
    provider = BuiltinAstProvider()
    summary = provider.build(repo, out_dir, commit=None)
    assert summary.node_count > 0

    graph = provider.load(out_dir)
    names = {sym.name for sym in graph.symbols.values()}
    assert "formatTitle" in names
    assert "CardWidget" in names
    assert "renderCard" in names
    assert "StatusKind" in names
    assert "Runner" in names
    assert "Engine" in names
    assert "boot_engine" in names
    assert any(edge.kind == EdgeKind.IMPORTS for edge in graph.edges)
