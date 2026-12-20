"""SQLite FTS5 Large-Output Externalizer (>4 KB spill + BM25 query) (V8-P5)."""

from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.ids import to_iso_z
from app.core.sqlite_wal import connect_readonly, connect_wal, write_transaction
from app.core.types import FrozenModel

__all__ = [
    "EXTERNALIZE_THRESHOLD_BYTES",
    "TOOL_OUTPUTS_DB",
    "ExternalizeResult",
    "OutputChunkHit",
    "OutputExternalizer",
    "OutputQueryResult",
]

EXTERNALIZE_THRESHOLD_BYTES: Final[int] = 4_096
TOOL_OUTPUTS_DB: Final[str] = "tool_outputs.sqlite3"
_CHUNK_WINDOW_LINES: Final[int] = 40
_SAFE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_]+")


class ExternalizeResult(FrozenModel):
    """Outcome of `maybe_externalize`: inline text if <= 4 KB, compact stub + output_id if > 4 KB."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    externalized: bool
    output_id: str | None = None
    text: str
    total_bytes: int = Field(default=0, ge=0)
    total_lines: int = Field(default=0, ge=0)


class OutputChunkHit(FrozenModel):
    """Single matching line-range chunk from an externalized tool output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    output_id: str
    chunk_idx: int = Field(ge=0)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    content: str
    score: float = 0.0


class OutputQueryResult(FrozenModel):
    """Search result returned by `gladron_query_output`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    output_id: str
    query: str
    hits: list[OutputChunkHit] = Field(default_factory=list)
    used_fallback: bool = False


class OutputExternalizer:
    """Persists >4 KB tool outputs into SQLite FTS5 and serves BM25 / literal line-range queries."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        return connect_wal(self._db_path)

    def _connect_ro(self) -> sqlite3.Connection:
        return connect_readonly(self._db_path)

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            with write_transaction(conn):
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS output_meta (
                        output_id TEXT PRIMARY KEY,
                        label TEXT NOT NULL,
                        total_bytes INTEGER NOT NULL,
                        total_lines INTEGER NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS output_chunks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        output_id TEXT NOT NULL,
                        chunk_idx INTEGER NOT NULL,
                        start_line INTEGER NOT NULL,
                        end_line INTEGER NOT NULL,
                        content TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_output_chunks_oid ON output_chunks(output_id)"
                )
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS output_chunks_fts USING fts5(
                        content,
                        content='output_chunks',
                        content_rowid='id'
                    )
                    """
                )
        finally:
            conn.close()

    def maybe_externalize(
        self,
        content: str,
        *,
        label: str = "tool_output",
        threshold_bytes: int = EXTERNALIZE_THRESHOLD_BYTES,
    ) -> ExternalizeResult:
        """Return content inline if <= threshold_bytes; else spill to SQLite FTS5 and return <=600c stub."""
        norm = content.replace("\r\n", "\n").replace("\r", "\n")
        total_bytes = len(norm.encode("utf-8"))
        lines = norm.splitlines()
        total_lines = len(lines)

        if total_bytes <= threshold_bytes:
            return ExternalizeResult(
                externalized=False,
                output_id=None,
                text=norm,
                total_bytes=total_bytes,
                total_lines=total_lines,
            )

        output_id = f"out_{uuid.uuid4().hex[:12]}"
        now = to_iso_z(datetime.now(UTC))
        conn = self._connect()
        try:
            with write_transaction(conn):
                conn.execute(
                    "INSERT INTO output_meta(output_id, label, total_bytes, total_lines, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (output_id, label[:80], total_bytes, total_lines, now),
                )
                for chunk_idx, start_i in enumerate(range(0, max(1, total_lines), _CHUNK_WINDOW_LINES)):
                    slice_lines = lines[start_i : start_i + _CHUNK_WINDOW_LINES]
                    s_ln = start_i + 1
                    e_ln = start_i + len(slice_lines)
                    numbered = "\n".join(
                        f"{ln_no}: {txt}" for ln_no, txt in enumerate(slice_lines, start=s_ln)
                    )
                    cur = conn.execute(
                        "INSERT INTO output_chunks(output_id, chunk_idx, start_line, end_line, content) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (output_id, chunk_idx, s_ln, max(s_ln, e_ln), numbered),
                    )
                    conn.execute(
                        "INSERT INTO output_chunks_fts(rowid, content) VALUES (?, ?)",
                        (cur.lastrowid, numbered),
                    )
        finally:
            conn.close()

        head_preview = "\n".join(ln[:60] for ln in lines[:4])
        tail_preview = "\n".join(ln[:60] for ln in lines[-3:])
        hint = f'Query full output via gladron_query_output(output_id="{output_id}", query="...")'
        stub = (
            f"[EXTERNALIZED {output_id}: {total_bytes}B / {total_lines}L]\n"
            f"HEAD:\n{head_preview}\n...\nTAIL:\n{tail_preview}\n{hint}"
        )
        if len(stub) > 600:
            stub = (
                f"[EXTERNALIZED {output_id}: {total_bytes}B / {total_lines}L]\n"
                f"{head_preview[:160]}\n...\n{tail_preview[-120:]}\n{hint}"
            )[:600]

        return ExternalizeResult(
            externalized=True,
            output_id=output_id,
            text=stub,
            total_bytes=total_bytes,
            total_lines=total_lines,
        )

    def query(
        self,
        output_id: str,
        query: str,
        *,
        limit: int = 8,
    ) -> OutputQueryResult:
        """Query an externalized output via safe FTS5 BM25 with literal substring fallback."""
        clean_q = query.strip()
        if not clean_q:
            return OutputQueryResult(output_id=output_id, query=query, hits=[])

        tokens = [m.group(0) for m in _SAFE_TOKEN_RE.finditer(clean_q) if m.group(0)]
        hits: list[OutputChunkHit] = []
        used_fallback = False

        if not self._db_path.is_file():
            return OutputQueryResult(output_id=output_id, query=query, hits=[])

        conn = self._connect_ro()
        try:
            if tokens:
                fts_expr = " AND ".join(f'"{tok}"' for tok in tokens[:10])
                try:
                    rows = conn.execute(
                        """
                        SELECT c.chunk_idx, c.start_line, c.end_line, c.content, bm25(output_chunks_fts)
                        FROM output_chunks_fts
                        JOIN output_chunks c ON c.id = output_chunks_fts.rowid
                        WHERE c.output_id = ? AND output_chunks_fts MATCH ?
                        ORDER BY bm25(output_chunks_fts) ASC
                        LIMIT ?
                        """,
                        (output_id, fts_expr, max(1, min(limit, 20))),
                    ).fetchall()
                    hits = [
                        OutputChunkHit(
                            output_id=output_id,
                            chunk_idx=int(r[0]),
                            start_line=int(r[1]),
                            end_line=int(r[2]),
                            content=str(r[3]),
                            score=round(-float(r[4]), 4),
                        )
                        for r in rows
                    ]
                except sqlite3.OperationalError:
                    hits = []

            if not hits:
                used_fallback = True
                like_pat = f"%{clean_q.lower()}%"
                rows = conn.execute(
                    """
                    SELECT chunk_idx, start_line, end_line, content
                    FROM output_chunks
                    WHERE output_id = ? AND lower(content) LIKE ?
                    ORDER BY chunk_idx ASC
                    LIMIT ?
                    """,
                    (output_id, like_pat, max(1, min(limit, 20))),
                ).fetchall()
                hits = [
                    OutputChunkHit(
                        output_id=output_id,
                        chunk_idx=int(r[0]),
                        start_line=int(r[1]),
                        end_line=int(r[2]),
                        content=str(r[3]),
                        score=1.0,
                    )
                    for r in rows
                ]
        finally:
            conn.close()

        return OutputQueryResult(
            output_id=output_id,
            query=query,
            hits=hits,
            used_fallback=used_fallback,
        )

    def prune_old_outputs(self, *, max_age_hours: int = 72) -> int:
        """Delete externalized outputs older than `max_age_hours`."""
        cutoff = to_iso_z(datetime.now(UTC) - timedelta(hours=max(1, max_age_hours)))
        conn = self._connect()
        try:
            with write_transaction(conn):
                old_ids = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT output_id FROM output_meta WHERE created_at < ?",
                        (cutoff,),
                    ).fetchall()
                ]
                for oid in old_ids:
                    conn.execute("DELETE FROM output_chunks WHERE output_id = ?", (oid,))
                    conn.execute("DELETE FROM output_meta WHERE output_id = ?", (oid,))
                if old_ids:
                    conn.execute("INSERT INTO output_chunks_fts(output_chunks_fts) VALUES ('rebuild')")
                return len(old_ids)
        finally:
            conn.close()
