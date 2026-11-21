"""Tests for V7 Prompt 03B: <10s Zero-LLM Fast-Start Deep Analysis."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB
from app.core.deep_analyzer import (
    REPO_MAP_FILE,
    VERIFY_SUITES_FILE,
    DeepAnalyzer,
)
from app.memory.brain_store import BrainStore


@pytest.mark.asyncio
async def test_fast_start_analyze_builds_index_and_slim_repomap_without_llm(tmp_path: Path) -> None:
    repo = tmp_path / "fast_repo"
    repo.mkdir()
    (repo / "app.py").write_text(
        "class FastService:\n    def ping(self) -> str:\n        return 'ok'\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text("[tool.ruff]\n[tool.pytest.ini_options]\n", encoding="utf-8")

    brain = BrainStore(tmp_path / "brain")
    analyzer = DeepAnalyzer(
        map_manager=MagicMock(),
        brain_for=lambda _pid: brain,
        llm_router=None,
    )
    rep = await analyzer.fast_start_analyze(
        project_id="a" * 32,
        repo=repo,
        commit_sha="0" * 40,
        entry_points=["app.py"],
        frameworks=["pytest"],
    )

    assert rep.ready_for_coding is True
    assert rep.retrieval_indexed_files >= 1
    assert rep.repomap_tokens <= 620
    assert brain.exists(REPO_MAP_FILE)
    assert brain.exists(VERIFY_SUITES_FILE)
    assert brain.exists("Core.md")
    assert brain.exists("Rules.md")
    assert (brain.root / RETRIEVAL_INDEX_DB).is_file()
