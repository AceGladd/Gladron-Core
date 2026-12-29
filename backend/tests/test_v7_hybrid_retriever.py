"""Tests for V7 Prompt 03A: SQLite Hybrid RRF Retriever (FTS5 + Co-Change + Seeded PPR) & Eval."""

from __future__ import annotations

import subprocess
from pathlib import Path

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


def test_hybrid_retriever_v2_no_fts_orphans_and_rust_csharp_edges(tmp_path: Path) -> None:
    import sqlite3

    repo = tmp_path / "poly_repo"
    (repo / "crates" / "policy" / "src").mkdir(parents=True)
    (repo / "crates" / "core" / "src").mkdir(parents=True)
    (repo / "apps" / "ui" / "ViewModels").mkdir(parents=True)
    (repo / "apps" / "ui" / "Views").mkdir(parents=True)

    (repo / "crates" / "policy" / "src" / "lib.rs").write_text(
        "pub mod broker;\npub struct PolicyEngine;\n",
        encoding="utf-8",
    )
    (repo / "crates" / "policy" / "src" / "broker.rs").write_text(
        "pub fn evaluate_access_request() -> bool { true }\n",
        encoding="utf-8",
    )
    (repo / "crates" / "core" / "src" / "lib.rs").write_text(
        "use sample_policy::PolicyEngine;\npub fn boot_daemon() {}\n",
        encoding="utf-8",
    )
    (repo / "apps" / "ui" / "ViewModels" / "MainViewModel.cs").write_text(
        "namespace SampleApp.Ui.ViewModels;\npublic sealed class MainViewModel {}\n",
        encoding="utf-8",
    )
    (repo / "apps" / "ui" / "Views" / "MainWindow.cs").write_text(
        "using SampleApp.Ui.ViewModels;\npublic sealed partial class MainWindow {}\n",
        encoding="utf-8",
    )

    db_path = tmp_path / RETRIEVAL_INDEX_DB
    # Simulate a corrupted legacy v1 database (no raw_path column, duplicate orphan FTS rows)
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE indexed_files "
        "(path TEXT PRIMARY KEY, sha256 TEXT, mtime_ns INTEGER, size_bytes INTEGER, symbols_csv TEXT)"
    )
    con.execute("CREATE VIRTUAL TABLE code_fts USING fts5(path, symbols, docstrings, body_tokens)")
    con.execute("INSERT INTO code_fts VALUES ('stale orphan', 'orphan', '', '')")
    con.execute("INSERT INTO code_fts VALUES ('stale orphan 2', 'orphan', '', '')")
    con.commit()
    con.close()

    retriever = HybridRetriever(db_path, repo)
    d1 = retriever.sync_delta()
    assert d1.total_indexed_files == 5

    # Update a file multiple times and confirm ZERO orphan rows accumulate in code_fts
    for i in range(3):
        (repo / "crates" / "policy" / "src" / "broker.rs").write_text(
            f"pub fn evaluate_access_request() -> usize {{ {i + 1} }}\n",
            encoding="utf-8",
        )
        retriever.sync_delta()

    ro = sqlite3.connect(str(db_path))
    try:
        idx_cnt = ro.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0]
        fts_cnt = ro.execute("SELECT COUNT(*) FROM code_fts").fetchone()[0]
        imp_cnt = ro.execute("SELECT COUNT(*) FROM import_edges").fetchone()[0]
    finally:
        ro.close()

    assert idx_cnt == 5
    assert fts_cnt == idx_cnt, f"FTS orphan leak: indexed={idx_cnt} vs fts={fts_cnt}"
    assert imp_cnt >= 2

    hits = retriever.retrieve("evaluate_access_request", top_k=5)
    assert hits and hits[0].path == "crates/policy/src/broker.rs"
