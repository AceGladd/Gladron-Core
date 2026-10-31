"""Tests for blast radius calculation, diff parsing, and regression planning."""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.codemap.blast_radius import (
    BlastRadius,
    Hunk,
    changed_symbols,
    compute_blast_radius,
    parse_deleted_files,
    parse_diff_hunks,
    plan_regression,
    read_file_ownership,
)
from app.codemap.provider import CodeGraph, Confidence, Edge, EdgeKind, Symbol, SymbolKind
from app.core.enums import ModuleKind, ModuleStatus
from app.db.base import Base
from app.db.models_core import Module, ModuleFile

SAMPLE_DIFF = """\
diff --git a/app/mod1.py b/app/mod1.py
index abc..def 100644
--- a/app/mod1.py
+++ b/app/mod1.py
@@ -10,3 +15,4 @@
@@ -20,2 +25,0 @@
diff --git a/app/binary.png b/app/binary.png
index abc..def 100644
Binary files a/app/binary.png and b/app/binary.png differ
diff --git a/app/deleted.py b/app/deleted.py
deleted file mode 100644
index abc..0000000
--- a/app/deleted.py
+++ /dev/null
"""


def test_parse_diff_hunks_and_deleted_files() -> None:
    """Verify parsing multi-file diff with modifications, pure deletions, binary files, and deleted files."""
    hunks = parse_diff_hunks(SAMPLE_DIFF)
    assert len(hunks) == 2
    assert hunks[0] == Hunk(file="app/mod1.py", start=15, end=18)
    assert hunks[1] == Hunk(file="app/mod1.py", start=25, end=25)

    deleted = parse_deleted_files(SAMPLE_DIFF)
    assert deleted == ["app/deleted.py"]


def test_changed_symbols_overlap_edge_cases() -> None:
    """Verify symbol overlap logic on docstring line, line_end edge, and FILE symbol handling."""
    symbols = [
        Symbol(
            id="mod.py::func",
            name="func",
            kind=SymbolKind.FUNCTION,
            file="mod.py",
            line_start=10,
            line_end=20,
        ),
        Symbol(
            id="mod.py::mod",
            name="mod",
            kind=SymbolKind.FILE,
            file="mod.py",
            line_start=1,
            line_end=30,
        ),
        Symbol(
            id="empty.py::empty",
            name="empty",
            kind=SymbolKind.FILE,
            file="empty.py",
            line_start=1,
            line_end=5,
        ),
    ]
    graph = CodeGraph(symbols=symbols, edges=())

    # 1. Hunk on docstring line (line 11) inside func (10-20)
    hunk_doc = [Hunk(file="mod.py", start=11, end=11)]
    res_doc = changed_symbols(graph, hunk_doc)
    assert "mod.py::func" in res_doc
    # FILE symbol must not be selected since non-FILE symbols exist in mod.py
    assert "mod.py::mod" not in res_doc

    # 2. Hunk exactly on line_end (line 20)
    hunk_end = [Hunk(file="mod.py", start=20, end=20)]
    res_end = changed_symbols(graph, hunk_end)
    assert "mod.py::func" in res_end

    # 3. Hunk outside (line 22)
    hunk_outside = [Hunk(file="mod.py", start=22, end=25)]
    res_outside = changed_symbols(graph, hunk_outside)
    assert "mod.py::func" not in res_outside
    assert "mod.py::mod" not in res_outside

    # 4. File with only FILE symbol: selected by line overlap
    hunk_empty = [Hunk(file="empty.py", start=2, end=3)]
    res_empty = changed_symbols(graph, hunk_empty)
    assert "empty.py::empty" in res_empty


def test_three_module_fixture_graph_impact_and_depth() -> None:
    """Verify validate_token in M1 impacts M2 and M4, leaves M3 unaffected, and respects depth."""
    symbols = [
        Symbol(
            id="auth.py::validate_token",
            name="validate_token",
            kind=SymbolKind.FUNCTION,
            file="auth.py",
            line_start=10,
            line_end=20,
        ),
        Symbol(
            id="api.py::endpoint",
            name="endpoint",
            kind=SymbolKind.FUNCTION,
            file="api.py",
            line_start=5,
            line_end=15,
        ),
        Symbol(
            id="client.py::call_api",
            name="call_api",
            kind=SymbolKind.FUNCTION,
            file="client.py",
            line_start=1,
            line_end=10,
        ),
        Symbol(
            id="db.py::query",
            name="query",
            kind=SymbolKind.FUNCTION,
            file="db.py",
            line_start=1,
            line_end=10,
        ),
    ]
    edges = [
        # api.py calls validate_token (api depends on validate_token)
        Edge(
            source="api.py::endpoint",
            target="auth.py::validate_token",
            kind=EdgeKind.CALLS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
        # client.py calls endpoint (client depends on api)
        Edge(
            source="client.py::call_api",
            target="api.py::endpoint",
            kind=EdgeKind.CALLS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
    ]
    graph = CodeGraph(symbols=symbols, edges=edges)

    file_to_module = {
        "auth.py": "m1",
        "api.py": "m2",
        "client.py": "m4",
        "db.py": "m3",
    }
    hunks = [Hunk(file="auth.py", start=12, end=15)]

    # Depth 3: m2 (dist 1) and m4 (dist 2) impacted, m3 not impacted, m1 current module excluded
    rad_deep = compute_blast_radius(
        graph=graph,
        hunks=hunks,
        deleted_files=(),
        file_to_module=file_to_module,
        current_module_id="m1",
        depth=3,
    )
    assert "m2" in rad_deep.impacted_modules
    assert "m4" in rad_deep.impacted_modules
    assert "m3" not in rad_deep.impacted_modules
    assert "m1" not in rad_deep.impacted_modules

    # Depth 1: only m2 impacted, m4 excluded by depth limit
    rad_shallow = compute_blast_radius(
        graph=graph,
        hunks=hunks,
        deleted_files=(),
        file_to_module=file_to_module,
        current_module_id="m1",
        depth=1,
    )
    assert "m2" in rad_shallow.impacted_modules
    assert "m4" not in rad_shallow.impacted_modules


def test_deleted_file_marks_importers() -> None:
    """Verify deleting a file marks all files that imported it as impacted."""
    symbols = [
        Symbol(
            id="legacy.py::legacy",
            name="legacy",
            kind=SymbolKind.FILE,
            file="legacy.py",
        ),
        Symbol(
            id="service.py::service",
            name="service",
            kind=SymbolKind.FILE,
            file="service.py",
        ),
    ]
    edges = [
        Edge(
            source="service.py::service",
            target="legacy.py::legacy",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="ast",
        ),
    ]
    graph = CodeGraph(symbols=symbols, edges=edges)
    file_to_module = {"legacy.py": "m_leg", "service.py": "m_srv"}

    radius = compute_blast_radius(
        graph=graph,
        hunks=(),
        deleted_files=["legacy.py"],
        file_to_module=file_to_module,
        current_module_id="m_leg",
    )
    assert "m_srv" in radius.impacted_modules


def test_stale_and_missing_map_behavior() -> None:
    """Verify missing or stale graph triggers low_confidence run-all plan with reason."""
    file_to_module = {"a.py": "m1", "b.py": "m2", "c.py": "m3"}

    # 1. Missing graph
    rad_none = compute_blast_radius(
        graph=None,
        hunks=(),
        deleted_files=(),
        file_to_module=file_to_module,
        current_module_id="m1",
    )
    assert rad_none.low_confidence is True
    assert rad_none.impacted_modules == frozenset({"m2", "m3"})
    assert rad_none.reasons == ("no usable map: run all",)

    plan = plan_regression(rad_none, passed_module_ids=["m2", "m3"])
    assert plan.run_all_prior is True
    assert plan.modules_to_run == ("m2", "m3")

    # 2. Stale graph
    dummy_graph = CodeGraph(symbols=(), edges=())
    rad_stale = compute_blast_radius(
        graph=dummy_graph,
        hunks=(),
        deleted_files=(),
        file_to_module=file_to_module,
        current_module_id="m1",
        stale=True,
    )
    assert rad_stale.low_confidence is True
    assert rad_stale.impacted_modules == frozenset({"m2", "m3"})


def test_high_low_confidence_share_and_unowned_file() -> None:
    """Verify low-confidence edge share and unowned file touches flag low confidence and widen scope."""
    symbols = [
        Symbol(id="x.py::x", name="x", kind=SymbolKind.FILE, file="x.py"),
        Symbol(id="y.py::y", name="y", kind=SymbolKind.FILE, file="y.py"),
    ]
    edges = [
        Edge(
            source="y.py::y",
            target="x.py::x",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.HEURISTIC,
            provenance="guess",
        ),
    ]
    graph = CodeGraph(symbols=symbols, edges=edges)
    assert graph.low_confidence_share() == 1.0

    file_to_module = {"x.py": "m1", "y.py": "m2"}
    hunks = [Hunk(file="x.py", start=1, end=2)]

    radius = compute_blast_radius(
        graph=graph,
        hunks=hunks,
        deleted_files=(),
        file_to_module=file_to_module,
        current_module_id="m1",
        max_low_confidence_share=0.5,
    )
    assert radius.low_confidence is True
    assert any("high low-confidence edge share" in r for r in radius.reasons)
    assert "m2" in radius.impacted_modules

    # Unowned file touched
    hunk_unowned = [Hunk(file="config.yaml", start=1, end=5)]
    radius_unowned = compute_blast_radius(
        graph=graph,
        hunks=hunk_unowned,
        deleted_files=(),
        file_to_module=file_to_module,
        current_module_id="m1",
    )
    assert radius_unowned.low_confidence is True
    assert any("unowned file touched: config.yaml" in r for r in radius_unowned.reasons)


def test_plan_regression_milestone_and_passed_filtering() -> None:
    """Verify plan_regression filters to passed modules and handles milestone overrides."""
    radius = BlastRadius(
        changed_symbols=frozenset(),
        impacted_symbols={},
        impacted_files=frozenset(),
        impacted_modules=frozenset({"m2", "m3", "m4"}),
        low_confidence=False,
        reasons=(),
    )

    # Only m2 and m3 are passed (m4 is in progress)
    plan_normal = plan_regression(radius, passed_module_ids=["m2", "m3", "m5"])
    assert plan_normal.run_all_prior is False
    assert plan_normal.dirty_modules == ("m2", "m3")
    assert plan_normal.modules_to_run == ("m2", "m3")

    # Milestone run: forces run_all_prior with all passed modules
    plan_milestone = plan_regression(radius, passed_module_ids=["m2", "m3", "m5"], milestone=True)
    assert plan_milestone.run_all_prior is True
    assert plan_milestone.modules_to_run == ("m2", "m3", "m5")
    assert "milestone: run all prior" in plan_milestone.reasons


def test_read_file_ownership_lowest_order_wins() -> None:
    """Verify read_file_ownership resolves overlapping ownership in favor of lowest order_index."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    with session_factory() as session:
        m_early = Module(
            id="m_early",
            project_id="proj",
            kind=ModuleKind.FEATURE,
            order_index=10,
            title="Early Module",
            status=ModuleStatus.PASSED,
        )
        session.add(m_early)
        session.add(ModuleFile(module_id="m_early", path="shared.py"))
        session.add(ModuleFile(module_id="m_early", path="early.py"))

        m_late = Module(
            id="m_late",
            project_id="proj",
            kind=ModuleKind.FEATURE,
            order_index=20,
            title="Late Module",
            status=ModuleStatus.PASSED,
        )
        session.add(m_late)
        session.add(ModuleFile(module_id="m_late", path="shared.py"))
        session.add(ModuleFile(module_id="m_late", path="late.py"))

        m_pending = Module(
            id="m_pending",
            project_id="proj",
            kind=ModuleKind.FEATURE,
            order_index=5,
            title="Pending Module",
            status=ModuleStatus.PENDING,
        )
        session.add(m_pending)
        session.add(ModuleFile(module_id="m_pending", path="pending.py"))

        session.commit()

    ownership = read_file_ownership(session_factory, "proj")
    # Lowest order_index (10 < 20) wins for shared.py
    assert ownership["shared.py"] == "m_early"
    assert ownership["early.py"] == "m_early"
    assert ownership["late.py"] == "m_late"
    # PENDING module file is excluded
    assert "pending.py" not in ownership


def test_known_limit_dynamic_dispatch_requires_periodic_full_regression() -> None:
    """Document known static analysis limit: dynamic string dispatch is invisible to static graph."""
    symbols = [
        Symbol(
            id="plugins.py::handler_a",
            name="handler_a",
            kind=SymbolKind.FUNCTION,
            file="plugins.py",
            line_start=1,
            line_end=5,
        ),
        Symbol(
            id="dispatcher.py::dispatch",
            name="dispatch",
            kind=SymbolKind.FUNCTION,
            file="dispatcher.py",
            line_start=1,
            line_end=5,
        ),
    ]
    # No static AST edge exists because dispatch uses getattr(plugin, name)()
    graph = CodeGraph(symbols=symbols, edges=())
    file_to_module = {"plugins.py": "m_plugin", "dispatcher.py": "m_dispatcher"}

    hunks = [Hunk(file="plugins.py", start=2, end=3)]
    radius = compute_blast_radius(
        graph=graph,
        hunks=hunks,
        deleted_files=(),
        file_to_module=file_to_module,
        current_module_id="m_plugin",
    )

    # Because no static edge exists, m_dispatcher is not captured in blast radius
    assert "m_dispatcher" not in radius.impacted_modules
