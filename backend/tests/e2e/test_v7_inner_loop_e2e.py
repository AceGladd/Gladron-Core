"""End-to-End V7 Inner-Loop Mastery verification on a real create_production_app server."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import RuntimeOverrides, create_production_app
from app.codemap.hybrid_retriever import RETRIEVAL_INDEX_DB, HybridRetriever
from app.core.config import Settings, ensure_data_dirs
from app.core.deep_analyzer import DeepAnalyzer, DiscoveredVerifySuite
from app.core.task_economics import TaskEconomicsRecord, record_task_economics
from app.core.task_loop import parse_need_context_request
from app.core.tier0_autofix import run_tier0_autofix
from app.core.verify_hardening import detect_reward_hacking
from app.memory.brain_store import BrainStore

_RUFF_EXE = Path(__file__).resolve().parents[2] / ".venv" / "Scripts" / "ruff.exe"


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "e2e@t.local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "E2E"], cwd=repo, check=True, capture_output=True)
    (repo / "pyproject.toml").write_text("[project]\nname='v7e2e'\nversion='0.1.0'\n", encoding="utf-8")
    (repo / "pricing.py").write_text(
        "def compute_invoice(cents: int) -> int:\n    return cents + 50\n",
        encoding="utf-8",
    )
    (repo / "test_pricing.py").write_text(
        "from pricing import compute_invoice\n\n"
        "def test_invoice() -> None:\n    assert compute_invoice(100) == 150\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial pricing"], cwd=repo, check=True, capture_output=True)


@pytest.mark.asyncio
async def test_v7_inner_loop_e2e_full_stack(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    data_dir = tmp_path / "gladron_data"
    dirs = ensure_data_dirs(data_dir)
    token = "v7-e2e-deterministic-token-1234567890abcdef"
    settings = Settings(
        allowed_project_roots=[str(tmp_path)],
        execution_mode="cli",
    )
    _runtime, app = create_production_app(
        settings=settings,
        dirs=dirs,
        overrides=RuntimeOverrides(token=token),
    )

    # 1. Fast-Start Deep Analysis (<10s zero-LLM) + SQLite Hybrid RRF index
    pid = "a" * 32
    brain_root = dirs.projects / pid / "brain"
    analyzer = DeepAnalyzer(
        map_manager=MagicMock(),
        brain_for=lambda _pid: BrainStore(brain_root),
    )
    fast = await analyzer.fast_start_analyze(
        project_id=pid, repo=repo, commit_sha="head"
    )
    assert fast.ready_for_coding is True
    assert fast.retrieval_indexed_files >= 2
    assert (brain_root / RETRIEVAL_INDEX_DB).is_file()

    # 2. Hybrid RRF finds pricing.py at rank 1
    retriever = HybridRetriever(brain_root / RETRIEVAL_INDEX_DB, repo)
    hits = retriever.retrieve("compute_invoice", top_k=3)
    assert hits and hits[0].path == "pricing.py"

    # 3. NEED_CONTEXT parsing
    req = parse_need_context_request("NEED_CONTEXT: pricing.py:compute_invoice")
    assert req == "pricing.py:compute_invoice"

    # 4. Tier-0 zero-token auto-fix repairs unused import cleanly
    if _RUFF_EXE.is_file():
        (repo / "dirty.py").write_text(
            "import os\n\ndef ok() -> int:\n    return 1\n", encoding="utf-8"
        )
        suite = DiscoveredVerifySuite(
            subproject_root=".",
            language="python",
            lint_cmds=[[str(_RUFF_EXE), "check"]],
        )
        t0 = await run_tier0_autofix(repo, ["dirty.py"], suites=[suite])
        assert t0.applied is True
        assert "import os" not in (repo / "dirty.py").read_text(encoding="utf-8")

    # 5. Reward-hacking detector blocks added @pytest.mark.skip
    tamper = detect_reward_hacking(
        "--- a/test_pricing.py\n+++ b/test_pricing.py\n+@pytest.mark.skip()\n",
        ["test_pricing.py"],
    )
    assert any(f.code == "added_pytest_skip" for f in tamper)

    # 6. Record TaskEconomicsRecord and query real HTTP endpoint GET /api/projects/{pid}/economics/summary
    record_task_economics(
        BrainStore(brain_root),
        TaskEconomicsRecord(
            task_id="e2e-task-1",
            project_id=pid,
            status="verified_passed",
            gear_used="gear1_direct",
            worker_tool="claude_code",
            model="claude-sonnet-4-6",
            attempts=1,
            tier0_autofix_saves=1,
            tokens_in=400,
            tokens_out=400,
            tokens_cache_read=1_600,
            cache_hit_ratio=0.8,
            raw_log_tokens=3_000,
            sliced_log_tokens=200,
        ),
    )

    with TestClient(app, base_url=f"http://127.0.0.1:{settings.api_port}") as client:
        resp = client.get(
            f"/api/projects/{pid}/economics/summary",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["verified_green_tasks"] == 1
        assert body["tier0_zero_token_saves"] == 1
        assert body["overall_cache_hit_ratio"] > 0.7
        assert body["log_compression_pct"] > 80.0
