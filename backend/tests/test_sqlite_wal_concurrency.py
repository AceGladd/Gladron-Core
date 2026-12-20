"""Concurrency tests verifying SQLite WAL + BEGIN IMMEDIATE + ?mode=ro isolation."""

from __future__ import annotations

import multiprocessing
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.codemap.hybrid_retriever import HybridRetriever
from app.core.output_externalizer import OutputExternalizer
from app.core.sqlite_wal import connect_readonly, connect_wal, write_transaction
from app.memory.lesson_store import LessonStore
from app.memory.passage_retriever import PassageRetriever


def _mp_writer_worker(db_path_str: str, worker_id: int, count: int) -> int:
    """Top-level spawn-safe worker performing BEGIN IMMEDIATE writes across processes."""
    conn = connect_wal(Path(db_path_str))
    try:
        written = 0
        for idx in range(count):
            with write_transaction(conn):
                conn.execute(
                    "INSERT INTO items(worker_id, seq, payload) VALUES (?, ?, ?)",
                    (worker_id, idx, f"w{worker_id}-{idx}"),
                )
            written += 1
        return written
    finally:
        conn.close()


def test_connect_wal_and_readonly_sidecar_and_write_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "ro_check.sqlite3"
    conn = connect_wal(db_path)
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert mode == "wal"
        with write_transaction(conn):
            conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            conn.execute("INSERT INTO notes(body) VALUES ('hello')")
    finally:
        conn.close()

    # Verify ?mode=ro reads cleanly, blocks writes, and creates no WAL/SHM sidecars on a clean DB
    clean_dir = tmp_path / "clean_ro"
    clean_dir.mkdir()
    clean_db = clean_dir / "ro.sqlite3"
    src = connect_wal(db_path)
    dst = sqlite3.connect(str(clean_db))
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.commit()
    finally:
        dst.close()
        src.close()
    assert not (clean_dir / "ro.sqlite3-wal").exists()
    assert not (clean_dir / "ro.sqlite3-shm").exists()

    ro_conn = connect_readonly(clean_db)
    try:
        rows = ro_conn.execute("SELECT body FROM notes").fetchall()
        assert rows == [("hello",)]
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("INSERT INTO notes(body) VALUES ('forbidden')")
    finally:
        ro_conn.close()

    assert not (clean_dir / "ro.sqlite3-wal").exists()
    assert not (clean_dir / "ro.sqlite3-shm").exists()


def test_multiprocess_begin_immediate_writes_zero_busy_errors(tmp_path: Path) -> None:
    db_path = tmp_path / "mp_wal.sqlite3"
    conn = connect_wal(db_path)
    try:
        with write_transaction(conn):
            conn.execute(
                "CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "worker_id INTEGER NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL)"
            )
    finally:
        conn.close()

    ctx = multiprocessing.get_context("spawn")
    workers = 4
    per_worker = 25
    with ctx.Pool(processes=workers) as pool:
        results = pool.starmap(
            _mp_writer_worker,
            [(str(db_path), wid, per_worker) for wid in range(workers)],
        )
    assert sum(results) == workers * per_worker

    ro = connect_readonly(db_path)
    try:
        total = int(ro.execute("SELECT COUNT(*) FROM items").fetchone()[0])
        assert total == workers * per_worker
    finally:
        ro.close()


def test_24_threads_concurrent_reads_and_writes_across_all_stores(tmp_path: Path) -> None:
    ext = OutputExternalizer(tmp_path / "outputs.sqlite3")
    brain_dir = tmp_path / "brain"
    repo = tmp_path / "repo"
    repo.mkdir()
    lessons = LessonStore(brain_dir, repo, db_dir=tmp_path / "lessons_db")
    notes_root = tmp_path / "notes_root"
    notes_root.mkdir()
    passages = PassageRetriever(tmp_path / "passages.sqlite3", [notes_root])

    (repo / "alpha.py").write_text(
        "def compute_invoice(amount: int) -> int:\n    return amount\n",
        encoding="utf-8",
    )
    retriever = HybridRetriever(tmp_path / "hybrid.sqlite3", repo)
    retriever.sync_delta()

    errors: list[Exception] = []
    large_payload = "ok line\n" * 600

    def _run_task(tid: int) -> None:
        try:
            if tid % 4 == 0:
                res = ext.maybe_externalize(large_payload + f"marker_{tid}\n", label=f"t{tid}")
                assert res.externalized and res.output_id is not None
                hits = ext.query(res.output_id, f"marker_{tid}", limit=2)
                assert hits.hits
            elif tid % 4 == 1:
                rec = lessons.stage_candidate(
                    slug=f"wal-lesson-{tid}",
                    text=f"Always guard transaction {tid} with BEGIN IMMEDIATE.",
                    session_id=f"sess-{tid}",
                )
                assert rec.slug == f"wal-lesson-{tid}"
                _ = lessons.list_lessons()
            elif tid % 4 == 2:
                (notes_root / f"note_{tid}.md").write_text(
                    f"# Heading {tid}\nWal concurrency token_{tid}\n",
                    encoding="utf-8",
                )
                passages.ensure_fresh_index()
                _ = passages.retrieve(f"token_{tid}", max_passages=3)
            else:
                hits_h = retriever.retrieve("compute_invoice", top_k=3)
                assert hits_h
                _ = lessons.list_lessons()
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=24) as pool:
        futures = [pool.submit(_run_task, i) for i in range(24)]
        for fut in futures:
            fut.result()

    assert errors == [], f"Unexpected concurrency errors: {errors}"
    assert len(lessons.list_lessons()) == 6
