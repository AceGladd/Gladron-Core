"""Tests for interface skeleton selection, TS skeletonizer, and section provider."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.codemap.builtin_ts import load_parsers
from app.codemap.provider import CodeGraph, Confidence, Edge, EdgeKind, Symbol, SymbolKind
from app.codemap.selection import (
    InterfaceSkeletonProvider,
    SkeletonSelection,
    render_skeleton,
    select_relevant,
)
from app.codemap.skeleton_ts import skeletonize_ts
from app.core.enums import ModuleKind, ModuleStatus
from app.core.types import Section
from app.db.base import Base
from app.db.models_core import Module, ModuleDependency, ModuleFile
from app.memory.context_builder import (
    PRIORITY,
    ContextBuilder,
    ContextRequest,
    estimate_tokens,
)

TS_15_LINE_SOURCE = """\
import { Config } from "./config";
export interface User {
    id: number;
}
export class UserService {
    private token: string;
    public role: string;
    constructor(role: string) {
        this.role = role;
    }
    getDetails(id: number): string {
        // SECRET_BODY_MARKER
        return "details";
    }
}
"""

EXPECTED_TS_GOLDEN = """\
export interface User {
    id: number;
}

export class UserService {
    public role: string;
    constructor(role: string) { /* \u2026 */ }
    getDetails(id: number): string { /* \u2026 */ }
}
"""


@dataclass
class FakeMapState:
    commit_sha: str
    status: str = "OK"


class FakeMapManager:
    def __init__(self, state: FakeMapState | None, graph: CodeGraph | None) -> None:
        self._state = state
        self._graph = graph

    def latest_ok(self, project_id: str) -> FakeMapState | None:
        _ = project_id
        return self._state

    def load_graph(self, project_id: str, commit: str) -> CodeGraph | None:
        _ = (project_id, commit)
        return self._graph


def test_skeletonize_ts_golden_15_lines() -> None:
    """Verify golden 15-line TS skeleton, marker exclusion, and parse failure."""
    parsers = load_parsers()
    if "typescript" not in parsers:
        pytest.skip("TypeScript parser not available in environment")

    raw_lines = TS_15_LINE_SOURCE.strip().splitlines()
    assert len(raw_lines) == 15

    skeleton = skeletonize_ts(TS_15_LINE_SOURCE, parsers, language="typescript")
    assert "SECRET_BODY_MARKER" not in skeleton
    assert "import" not in skeleton
    assert "private token" not in skeleton
    assert skeleton.strip() == EXPECTED_TS_GOLDEN.strip()

    # Parse failure on invalid syntax
    assert skeletonize_ts("export class (", parsers) == "// <unparsable source>"


def test_skeletonize_ts_features_and_coverage() -> None:
    """Exercise arrow functions, enums, types, private omission, and empty classes in TS."""
    parsers = load_parsers()
    if "typescript" not in parsers:
        pytest.skip("TypeScript parser not available in environment")

    src = '''\
export type Status = "active" | "inactive";
export enum Direction { UP = 1, DOWN = 2 }

export const compute = (val: number): number => {
    // SECRET_BODY_MARKER
    return val * 10;
};

function _internalHelper(): void {
    // SECRET_BODY_MARKER
    return;
}

function topLevelFunc(msg: string): string {
    return msg;
}

export class EmptyClass {}

export class FieldClass {
    untypedField = 42;
}
'''
    skel = skeletonize_ts(src, parsers, language="typescript")
    assert "SECRET_BODY_MARKER" not in skel
    assert "export type Status =" in skel
    assert "export enum Direction {" in skel
    assert "export const compute = (val: number): number => { /* \u2026 */ };" in skel
    assert "_internalHelper" not in skel
    assert "function topLevelFunc(msg: string): string { /* \u2026 */ }" in skel
    assert "EmptyClass" in skel
    assert "untypedField;" in skel


def test_select_relevant_ranking_cap_reasons_eligibility() -> None:
    """Verify candidate selection ranking, cap, reasons, and eligibility filtering."""
    symbols = [
        Symbol(id="app/models.py::User", name="User", kind=SymbolKind.CLASS, file="app/models.py"),
        Symbol(id="app/db.py::get_db", name="get_db", kind=SymbolKind.FUNCTION, file="app/db.py"),
        Symbol(id="app/api.py::router", name="router", kind=SymbolKind.VARIABLE, file="app/api.py"),
        Symbol(id="app/other.py::helper", name="helper", kind=SymbolKind.FUNCTION, file="app/other.py"),
    ]
    edges = [
        Edge(
            source="app/api.py::router",
            target="app/models.py::User",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="test",
        ),
        Edge(
            source="app/models.py::User",
            target="app/db.py::get_db",
            kind=EdgeKind.IMPORTS,
            confidence=Confidence.EXTRACTED,
            provenance="test",
        ),
    ]
    graph = CodeGraph(symbols=symbols, edges=edges)

    # Completed files: models.py, db.py, api.py. (other.py is eligible via graph.files())
    # Ineligible file: unknown.py
    completed_files = ["app/models.py", "app/db.py", "app/api.py"]
    depends_on_files = ["app/dep.py", "unknown.py"]
    # Add dep.py to completed_files so it is eligible
    completed_files.append("app/dep.py")

    target_names = ["User"]

    selection = select_relevant(
        graph=graph,
        completed_files=completed_files,
        target_names=target_names,
        depends_on_files=depends_on_files,
        max_files=3,
    )

    # 1. unknown.py is excluded (ineligible)
    assert "unknown.py" not in selection.files

    # 2. app/dep.py has rank 1 ("dependency module")
    assert selection.files[0] == "app/dep.py"
    assert selection.reasons["app/dep.py"] == "dependency module"

    # 3. app/models.py has rank 2 ("defines User")
    assert selection.files[1] == "app/models.py"
    assert selection.reasons["app/models.py"] == "defines User"

    # 4. Neighbors: app/api.py imports models (rank 3), app/db.py is imported by models (rank 3)
    # Capped at max_files=3
    assert len(selection.files) == 3
    third_file = selection.files[2]
    assert third_file in ("app/api.py", "app/db.py")
    assert selection.reasons[third_file] in ("imports target", "imported by target")


def test_render_skeleton_budget_and_token_stats(tmp_path: Path) -> None:
    """Verify render_skeleton respects token budget, reports dropped files, and measured counts."""
    f1 = tmp_path / "mod1.py"
    f1.write_text(
        '"""Mod 1."""\n\ndef func_one(x: int) -> int:\n    # SECRET_BODY_MARKER\n    return x + 1\n',
        encoding="utf-8",
    )

    f2 = tmp_path / "mod2.py"
    f2.write_text(
        '"""Mod 2."""\n\ndef func_two(y: str) -> str:\n    # SECRET_BODY_MARKER\n    return y.upper()\n',
        encoding="utf-8",
    )

    f3 = tmp_path / "mod3.py"
    f3.write_text(
        '"""Mod 3."""\n\ndef func_three(z: float) -> float:\n    return z * 2.0\n',
        encoding="utf-8",
    )

    selection = SkeletonSelection(
        files=("mod1.py", "mod2.py", "mod3.py"),
        reasons={"mod1.py": "dep", "mod2.py": "target", "mod3.py": "neighbor"},
    )

    # Generous budget: all 3 rendered
    render_all = render_skeleton(repo=tmp_path, selection=selection, budget_tokens=500)
    assert len(render_all.files) == 3
    assert len(render_all.dropped) == 0
    assert "SECRET_BODY_MARKER" not in render_all.text
    assert render_all.tokens == estimate_tokens(render_all.text)
    assert render_all.source_tokens > render_all.tokens

    # Tiny budget: accepts mod1.py, drops mod2.py and mod3.py
    mod1_skel = '### mod1.py\n"""Mod 1."""\n\ndef func_one(x: int) -> int:\n    ...'
    tiny_budget = estimate_tokens(mod1_skel) + 5
    render_tight = render_skeleton(repo=tmp_path, selection=selection, budget_tokens=tiny_budget)
    assert render_tight.files == ("mod1.py",)
    assert render_tight.dropped == ("mod2.py", "mod3.py")


def test_interface_skeleton_provider_integration(tmp_path: Path) -> None:
    """Verify InterfaceSkeletonProvider with database, fake map, and worker map isolation."""
    # Setup in-memory sqlite database
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    with session_factory() as session:
        m_dep = Module(
            id="m_dep",
            project_id="proj_1",
            kind=ModuleKind.FEATURE,
            order_index=1,
            title="Dependency Module",
            description="Defines BaseService and core logic",
            status=ModuleStatus.PASSED,
        )
        session.add(m_dep)
        session.add(ModuleFile(module_id="m_dep", path="core.py"))

        m_curr = Module(
            id="m_curr",
            project_id="proj_1",
            kind=ModuleKind.FEATURE,
            order_index=2,
            title="Feature Module",
            description="Uses BaseService to compute metrics",
            acceptance_criteria=["Must call BaseService correctly"],
            status=ModuleStatus.IN_PROGRESS,
        )
        session.add(m_curr)
        session.add(ModuleDependency(module_id="m_curr", depends_on_module_id="m_dep"))
        session.commit()

    # Create files in tmp_path
    core_src = (
        '"""Core module."""\n\n'
        "class BaseService:\n"
        "    def execute(self) -> None:\n"
        "        # SECRET_BODY_MARKER\n"
        "        pass\n"
    )
    (tmp_path / "core.py").write_text(core_src, encoding="utf-8")

    # Poisoned worker map in repo: must be completely ignored
    poisoned_dir = tmp_path / "graphify-out"
    poisoned_dir.mkdir(parents=True, exist_ok=True)
    (poisoned_dir / "graph.json").write_text(json.dumps({"poisoned": True}), encoding="utf-8")

    # Trusted graph
    symbols = [
        Symbol(id="core.py::BaseService", name="BaseService", kind=SymbolKind.CLASS, file="core.py"),
    ]
    trusted_graph = CodeGraph(symbols=symbols, edges=())
    fake_mgr = FakeMapManager(state=FakeMapState(commit_sha="c1234567"), graph=trusted_graph)

    provider = InterfaceSkeletonProvider(
        session_factory=session_factory,
        map_manager=fake_mgr,  # type: ignore[arg-type]
        repo_resolver=lambda pid: tmp_path,
    )

    assert provider.name == "INTERFACE_SKELETON"
    assert provider.priority == 80

    req = ContextRequest(
        project_id="proj_1",
        module_id="m_curr",
        purpose="testing",
        budget_tokens=4000,
    )
    sec = provider.render(req)
    assert sec is not None
    assert sec.name == "INTERFACE_SKELETON"
    assert sec.priority == 80
    assert sec.truncatable is True
    assert "### core.py" in sec.text
    assert "class BaseService:" in sec.text
    assert "SECRET_BODY_MARKER" not in sec.text
    assert "poisoned" not in sec.text
    assert "(skeleton: 1 files," in sec.text


def test_provider_missing_map_and_explanation(tmp_path: Path) -> None:
    """Verify provider returns None when map is absent, or explanation when requested."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    fake_mgr = FakeMapManager(state=None, graph=None)
    provider = InterfaceSkeletonProvider(
        session_factory=session_factory,
        map_manager=fake_mgr,  # type: ignore[arg-type]
        repo_resolver=lambda pid: tmp_path,
    )

    req_silent = ContextRequest(project_id="proj_1", module_id="m1", purpose="test")
    assert provider.render(req_silent) is None

    req_explain = ContextRequest(
        project_id="proj_1",
        module_id="m1",
        purpose="test",
        extras={"explain_missing": True},
    )
    sec = provider.render(req_explain)
    assert sec is not None
    assert "skeleton unavailable: no map" in sec.text


class StaticProvider:
    def __init__(self, name: str, priority: int, text: str) -> None:
        self.name = name
        self.priority = priority
        self.text = text

    def render(self, request: ContextRequest) -> Section | None:
        _ = request
        return Section(name=self.name, priority=self.priority, text=self.text, truncatable=True)


def test_context_builder_truncates_interface_skeleton_first() -> None:
    """Verify ContextBuilder truncates INTERFACE_SKELETON (priority 80) first under tight budget."""
    inv = StaticProvider("INVARIANTS", PRIORITY["INVARIANTS"], "Invariants text.")
    adr = StaticProvider("ADR_CONSTRAINTS", PRIORITY["ADR_CONSTRAINTS"], "ADR binding rules.")
    skel = StaticProvider(
        "INTERFACE_SKELETON",
        PRIORITY["INTERFACE_SKELETON"],
        "Very long skeleton text " * 30,
    )

    builder = ContextBuilder(providers=(inv, adr, skel))
    req = ContextRequest(project_id="proj_1", module_id=None, purpose="test", budget_tokens=150)
    built = builder.build(req)

    # INTERFACE_SKELETON (priority 80) is truncated first before ADR (priority 20)
    reports = {r.name: r for r in built.sections}
    assert reports["INTERFACE_SKELETON"].truncated is True or reports["INTERFACE_SKELETON"].dropped is True
    assert reports["INVARIANTS"].dropped is False
