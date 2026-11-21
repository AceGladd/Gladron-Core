"""Tests for V7 Prompt 03A: SQLite Hybrid RRF Retriever (FTS5 + Co-Change + Seeded PPR) & Eval."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.benchmark.retrieval_eval import evaluate_git_retrieval
from app.codemap.hybrid_retriever import (
    RETRIEVAL_INDEX_DB,
    HybridRetriever,
    split_code_identifiers,
)


def _setup_cochange_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)

    (repo / "billing_engine.py").write_text(
        "class InvoiceCalculator:\n"
        "    def compute_subtotal(self, cents: int) -> int:\n"
        "        return cents\n",
        encoding="utf-8",
    )
    (repo / "billing_hook.ts").write_text(
        "export function useInvoiceTotals() { return 0; }\n",
        encoding="utf-8",
    )
    (repo / "unrelated_logger.py").write_text(
        "def log_info(msg: str) -> None:\n    _ = msg\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial billing engine and logger"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    # Co-change billing_engine.py + billing_hook.ts twice to establish strong coupling
    for step in (1, 2):
        (repo / "billing_engine.py").write_text(
            f"class InvoiceCalculator:\n    def compute_subtotal(self, cents: int) -> int:\n"
            f"        return cents + {step}\n",
            encoding="utf-8",
        )
        (repo / "billing_hook.ts").write_text(
            f"export function useInvoiceTotals() {{ return {step}; }}\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", f"Update InvoiceCalculator subtotal and hook v{step}"],
            cwd=repo,
            check=True,
            capture_output=True,
        )


def test_split_code_identifiers_handles_camel_pascal_and_snake_case() -> None:
    tokens = split_code_identifiers("AutonomousTaskLoop compute_subtotal billing_hook.ts")
    assert "autonomous" in tokens
    assert "task" in tokens
    assert "loop" in tokens
    assert "subtotal" in tokens
    assert "billing" in tokens


def test_hybrid_retriever_fuses_bm25_cochange_ppr_and_delta_skips_unchanged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _setup_cochange_repo(repo)
    retriever = HybridRetriever(tmp_path / RETRIEVAL_INDEX_DB, repo)

    d1 = retriever.sync_delta()
    assert d1.total_indexed_files == 3
    assert d1.added_or_updated == 3
    assert d1.co_change_edges >= 1

    # Second delta sync with no file edits must skip all files via mtime/SHA-256
    d2 = retriever.sync_delta()
    assert d2.added_or_updated == 0
    assert d2.removed == 0

    hits = retriever.retrieve("Fix InvoiceCalculator subtotal bug", top_k=5)
    paths = [h.path for h in hits]
    assert paths[0] == "billing_engine.py"
    # Co-changed TS hook must be surfaced alongside the Python engine!
    assert "billing_hook.ts" in paths[:3]

    # Git-history retrieval eval reports real recall@5 and MRR > 0
    eval_rep = evaluate_git_retrieval(repo, retriever, limit=10, k=5)
    assert eval_rep.cases_evaluated >= 1
    assert eval_rep.recall_at_k > 0.5
    assert eval_rep.mrr > 0.5
