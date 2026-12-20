"""Shared SQLite WAL concurrency helpers with manual BEGIN IMMEDIATE write transactions."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final
from urllib.parse import quote

__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_TIMEOUT_S",
    "connect_readonly",
    "connect_wal",
    "sqlite_readonly_uri",
    "write_transaction",
]

DEFAULT_BUSY_TIMEOUT_MS: Final[int] = 5_000
DEFAULT_TIMEOUT_S: Final[float] = 5.0


def sqlite_readonly_uri(db_path: Path) -> str:
    """Format an escaped SQLite read-only URI safe for Windows paths containing spaces or symbols."""
    posix = db_path.resolve().as_posix()
    encoded = quote(posix, safe="/:")
    return f"file:{encoded}?mode=ro"


def connect_wal(db_path: Path, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> sqlite3.Connection:
    """Open a read-write SQLite connection configured with WAL, NORMAL sync, busy_timeout, and FKs."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    busy_ms = max(1, int(timeout_s * 1_000))
    conn = sqlite3.connect(str(db_path), timeout=timeout_s, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception:
        conn.close()
        raise
    return conn


def connect_readonly(db_path: Path, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> sqlite3.Connection:
    """Open a strict read-only SQLite URI connection (?mode=ro) that never creates WAL/SHM sidecars."""
    busy_ms = max(1, int(timeout_s * 1_000))
    uri = sqlite_readonly_uri(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=timeout_s, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception:
        conn.close()
        raise
    return conn


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Wrap a short (<50 ms) SQLite write section in explicit BEGIN IMMEDIATE ... COMMIT/ROLLBACK."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")
