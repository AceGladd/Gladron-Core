"""Tests for V6 Prompt 02 — Self-Verifying Deep Analysis Engine & Brain Synthesis."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from app.codemap.freshness import MapResult
from app.codemap.provider import CodeGraph, Confidence, Edge, EdgeKind, Symbol, SymbolKind
from app.core.deep_analyzer import (
    ANALYSIS_REPORT_FILE,
    REPO_MAP_FILE,
    STACK_INVENTORY_FILE,
    TOOL_AUDIT_FILE,
    VERIFY_SUITES_FILE,
    BrainSynthesisPayload,
    DeepAnalyzer,
    discover_project_suites,
    top_modules_from_graph,
)
from app.core.errors import ExecError
from app.llm.types import LLMMessage, Purpose
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore


class _FailingMapBuilder:
    async def build_trusted(
        self,
        project_id: str,
        checkout: Path,
        commit: str,
        *,
        incremental: bool = True,
    ) -> MapResult:
        raise ExecError("simulated graphify crash")


class _StubSynthesisRouter:
    async def complete_structured(
        self,
        project_id: str,
        purpose: Purpose,
        messages: Sequence[LLMMessage],
        schema_model: type[BrainSynthesisPayload],
        **kwargs: object,
    ) -> BrainSynthesisPayload:
        return BrainSynthesisPayload(
            core_invariants_md="# Core Invariants\n\n- Strict API typing and deterministic storage.",
            architecture_concept_md="# Architecture\n\n- Single service layer in app/core.py.",
            conventions_md="# Conventions\n\n- Keep functions small and tested.",
            extracted_rules=["Always run pytest before committing."],
        )


def test_top_modules_from_graph_works_with_normalized_graphify_schema() -> None:
    syms = [
        Symbol(id="s1", name="main", kind=SymbolKind.FUNCTION, file="src/app.py"),
        Symbol(id="s2", name="helper", kind=SymbolKind.FUNCTION, file="src/core.py"),
        Symbol(id="s3", name="core_fn", kind=SymbolKind.FUNCTION, file="src/core.py"),
        Symbol(id="s4", name="test_fn", kind=SymbolKind.FUNCTION, file="tests/test_core.py"),
    ]
    graph = CodeGraph(
        symbols=syms,
        edges=[
            Edge(
                source="s1",
                target="s2",
                kind=EdgeKind.CALLS,
                confidence=Confidence.EXTRACTED,
                provenance="graphify",
            ),
            Edge(
                source="s1",
                target="s3",
                kind=EdgeKind.CALLS,
                confidence=Confidence.EXTRACTED,
                provenance="graphify",
            ),
        ],
    )
    top = top_modules_from_graph(graph, ["src/app.py"])
    assert any("src/app.py" in item for item in top)
    assert any("src/core.py" in item for item in top)
    assert not any("tests/test_core.py" in item for item in top)


def test_discover_project_suites_handles_monorepo(tmp_path: Path) -> None:
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").write_text("[tool.ruff]\n[tool.mypy]\nstrict = true\n", encoding="utf-8")
    (backend / "tests").mkdir()

    frontend = tmp_path / "frontend"
    frontend.mkdir()
    pkg = {"name": "web", "scripts": {"lint": "eslint .", "test": "vitest run", "build": "vite build"}}
    (frontend / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    (frontend / "tsconfig.json").write_text("{}", encoding="utf-8")

    suites = discover_project_suites(tmp_path)
    roots = {s.subproject_root for s in suites}
    assert "frontend" in roots


@pytest.mark.asyncio
async def test_deep_analyzer_self_heals_codemap_publishes_worker_map_and_synthesizes_brain(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "sample_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.py").write_text(
        "def greet(name: str) -> str:\n    return f'hello {name}'\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nrequires-python = ">=3.11"\ndependencies = ["pydantic>=2"]\n',
        encoding="utf-8",
    )

    internal_brain_root = tmp_path / "internal_brain"
    internal_brain = BrainStore(internal_brain_root)
    internal_brain.scaffold()
    # Pre-seed a user-curated rule to verify it is preserved!
    internal_brain.write_protected(
        "Rules.md",
        "# Rules\n\n- USER_CUSTOM_RULE: Never disable TLS verification.\n",
        actor=UserActor(name="owner", channel="api"),
    )

    analyzer = DeepAnalyzer(
        map_manager=_FailingMapBuilder(),
        brain_for=lambda _pid: internal_brain,
        llm_router=_StubSynthesisRouter(),
    )
    stages: list[str] = []

    report, map_result, code_graph, top_modules = await analyzer.analyze(
        project_id="a" * 32,
        repo=repo,
        commit_sha=None,
        entry_points=["src/main.py"],
        frameworks=["pytest"],
        base_rules_bullets=["Follow strict types."],
        on_stage=lambda st, _detail: stages.append(st),
    )

    assert report.self_check_passed is True
    assert report.brain_llm_synthesized is True
    assert report.codemap_provider == "builtin"
    assert report.codemap_nodes >= 1
    assert report.repomap_tokens > 0
    assert map_result is not None and map_result.ok
    assert code_graph is not None and len(code_graph.symbols) >= 1
    assert any("src/main.py" in m for m in top_modules)
    assert "stack_discovery" in stages
    assert "indexing_codemap" in stages
    assert "synthesizing_brain" in stages
    assert "self_verifying" in stages

    # Self-healed CodeMap tool check must be recorded as "repaired"
    codemap_checks = [c for c in report.tool_checks if c.category == "codemap" and c.tool_id == "builtin"]
    assert codemap_checks and codemap_checks[0].status == "repaired"
    assert codemap_checks[0].repair_attempted is True

    # Worker map published locally into repo/graphify-out/
    assert (repo / "graphify-out" / "graph.json").is_file()

    # All required Brain artifacts verified & user-curated rule preserved
    for rel in (
        "Core.md",
        "Rules.md",
        "CONVENTIONS.md",
        REPO_MAP_FILE,
        STACK_INVENTORY_FILE,
        VERIFY_SUITES_FILE,
        TOOL_AUDIT_FILE,
        ANALYSIS_REPORT_FILE,
        "knowledge/concepts/architecture.md",
    ):
        assert internal_brain.exists(rel)
        assert (repo / ".gladron_brain" / rel).is_file()

    final_rules = internal_brain.read_text("Rules.md")
    assert "USER_CUSTOM_RULE: Never disable TLS verification." in final_rules
    assert "Always run pytest before committing." in final_rules


@pytest.mark.asyncio
async def test_deep_analyzer_deterministic_fallback_without_llm(tmp_path: Path) -> None:
    repo = tmp_path / "offline_repo"
    repo.mkdir()
    (repo / "app.py").write_text(
        "class Engine:\n    def run(self) -> int:\n        return 1\n",
        encoding="utf-8",
    )

    brain = BrainStore(tmp_path / "brain_offline")
    analyzer = DeepAnalyzer(
        map_manager=_FailingMapBuilder(),
        brain_for=lambda _pid: brain,
        llm_router=None,
    )
    report, _mr, _cg, _top = await analyzer.analyze(
        project_id="b" * 32,
        repo=repo,
        commit_sha="1" * 40,
        entry_points=["app.py"],
        frameworks=[],
        base_rules_bullets=[],
    )
    assert report.self_check_passed is True
    assert report.brain_llm_synthesized is False
    assert "Engine" in brain.read_text(REPO_MAP_FILE)
    assert "app.py" in brain.read_text("Core.md")
