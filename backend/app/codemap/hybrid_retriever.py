"""Zero-token SQLite Hybrid RRF Retriever: FTS5 BM25 + Git Co-Change + Seeded 2-Hop PPR (V7-P3)."""

from __future__ import annotations

import ast
import math
import os
import re
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.codemap.provider import CodeGraph
from app.codemap.repomap import compute_pagerank
from app.core.ids import sha256_hex
from app.core.safe_exec import safe_run
from app.core.sqlite_wal import connect_readonly, connect_wal, write_transaction
from app.core.types import FrozenModel

__all__ = [
    "RETRIEVAL_INDEX_DB",
    "DeltaIndexReport",
    "HybridRetriever",
    "RetrievedFile",
    "split_code_identifiers",
]

RETRIEVAL_INDEX_DB: Final[str] = "retrieval_index.db"

_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        ".venv-spikes",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "graphify-out",
        ".gladron",
        ".gladron_brain",
        "dist",
        "dist.staging",
        "build",
        "out",
        "target",
        ".devbrain",
        "archive_refs",
        "bin",
        "obj",
        ".output",
        ".wxt",
        "playwright-report",
        "test-results",
        "coverage",
    }
)

_SOURCE_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".rs",
        ".go",
        ".java",
        ".cs",
        ".rb",
        ".axaml",
        ".proto",
        ".toml",
        ".csproj",
        ".props",
        ".ps1",
        ".sql",
        ".css",
    }
)
_MAX_INDEX_FILE_BYTES: Final[int] = 250_000
_CAMEL_RE: Final[re.Pattern[str]] = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_]+")
_TS_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:function|class|interface|type|enum|const)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_TS_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?from\s+)?['"]([^'"]+)['"]"""
)
_RS_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?"
    r"(?:fn|struct|enum|trait|type|mod|const)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_RS_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?(?:use\s+([A-Za-z0-9_:]+)|mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;)"
)
_FTS_SCHEMA_VERSION: Final[str] = "2"
_CS_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*(?:public|internal|private|protected)?\s*(?:sealed|abstract|static|partial)?\s*"
    r"(?:class|struct|interface|record|enum)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_CS_IMPORT_RE: Final[re.Pattern[str]] = re.compile(r"(?m)^\s*using\s+([A-Za-z0-9_.]+)\s*;")
_PROTO_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*(?:message|enum|service|rpc)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_SQL_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?im)^\s*create\s+(?:or\s+replace\s+)?(?:unique\s+)?"
    r"(?:table|view|index|function|procedure|trigger|policy|type|extension)\s+"
    r"(?:if\s+not\s+exists\s+)?([A-Za-z_][A-Za-z0-9_.]*)"
)


class DeltaIndexReport(FrozenModel):
    """Summary of an incremental SHA-256 delta index synchronization."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total_indexed_files: int = 0
    added_or_updated: int = 0
    removed: int = 0
    co_change_edges: int = 0
    duration_ms: int = 0


class RetrievedFile(FrozenModel):
    """Ranked candidate file fused via Reciprocal Rank Fusion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    rrf_score: float
    bm25_rank: int | None = None
    co_change_rank: int | None = None
    ppr_rank: int | None = None
    matched_symbols: list[str] = Field(default_factory=list)


def split_code_identifiers(text: str) -> str:
    """Expand camelCase, PascalCase, snake_case, and path tokens for BM25 indexing."""
    raw_tokens = _TOKEN_RE.findall(text)
    expanded: list[str] = []
    for tok in raw_tokens:
        low = tok.lower()
        expanded.append(low)
        spaced = _CAMEL_RE.sub(r"\1\3 \2\4", tok).replace("_", " ")
        for part in spaced.split():
            p_low = part.lower()
            if len(p_low) >= 2 and p_low != low:
                expanded.append(p_low)
    return " ".join(expanded)


def _extract_symbols_and_imports(rel_path: str, content: str) -> tuple[list[str], str, list[str]]:
    """Extract declared symbol names, docstring text, and raw import hints."""
    symbols: list[str] = []
    docstrings: list[str] = []
    imports: list[str] = []

    if rel_path.endswith(".py"):
        try:
            tree = ast.parse(content)
            mod_doc = ast.get_docstring(tree)
            if mod_doc:
                docstrings.append(mod_doc[:400])
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(node.name)
                    doc = ast.get_docstring(node)
                    if doc:
                        docstrings.append(doc[:200])
                elif isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
        except SyntaxError as exc:
            _ = exc
    elif rel_path.endswith(".rs"):
        symbols.extend(_RS_SYMBOL_RE.findall(content)[:100])
        for use_ref, mod_ref in _RS_IMPORT_RE.findall(content)[:60]:
            if use_ref:
                imports.append(use_ref)
            elif mod_ref:
                imports.append(f"mod::{mod_ref}")
    elif rel_path.endswith(".cs"):
        symbols.extend(_CS_SYMBOL_RE.findall(content)[:100])
        imports.extend(_CS_IMPORT_RE.findall(content)[:50])
    elif rel_path.endswith(".proto"):
        symbols.extend(_PROTO_SYMBOL_RE.findall(content)[:100])
    elif rel_path.endswith(".sql"):
        symbols.extend(_SQL_SYMBOL_RE.findall(content)[:100])
    else:
        symbols.extend(_TS_SYMBOL_RE.findall(content)[:80])
        imports.extend(_TS_IMPORT_RE.findall(content)[:40])

    return symbols[:120], " ".join(docstrings)[:1_200], imports[:60]


def _resolve_import_target(
    src_rel: str,
    imp: str,
    known_files: set[str],
) -> str | None:
    if src_rel.endswith(".py"):
        as_path = imp.replace(".", "/") + ".py"
        if as_path in known_files:
            return as_path
        prefixed = f"backend/{as_path}"
        if prefixed in known_files:
            return prefixed
        return None
    if src_rel.endswith(".rs"):
        cur_dir = Path(src_rel).parent.as_posix()
        cur_dir = "" if cur_dir == "." else cur_dir
        stem = Path(src_rel).stem
        prefix = f"{cur_dir}/" if cur_dir else ""
        if imp.startswith("mod::"):
            mod_name = imp[5:]
            mod_base = prefix if stem in ("lib", "main", "mod") else f"{prefix}{stem}/"
            for cand in (f"{mod_base}{mod_name}.rs", f"{mod_base}{mod_name}/mod.rs"):
                if cand in known_files:
                    return cand
            return None
        parts = [p for p in imp.split("::") if p]
        if not parts:
            return None
        head = parts[0]
        if head == "crate" and len(parts) >= 2:
            src_idx = src_rel.find("/src/")
            crate_src = src_rel[: src_idx + 5] if src_idx != -1 else ""
            for cand in (f"{crate_src}{parts[1]}.rs", f"{crate_src}{parts[1]}/mod.rs"):
                if cand in known_files:
                    return cand
        elif head == "self" and len(parts) >= 2:
            mod_base = prefix if stem in ("lib", "main", "mod") else f"{prefix}{stem}/"
            for cand in (f"{mod_base}{parts[1]}.rs", f"{mod_base}{parts[1]}/mod.rs"):
                if cand in known_files:
                    return cand
        elif head == "super" and len(parts) >= 2:
            parent = Path(cur_dir).parent.as_posix() if stem in ("lib", "main", "mod") else cur_dir
            parent_pref = "" if parent in ("", ".") else f"{parent}/"
            for cand in (f"{parent_pref}{parts[1]}.rs", f"{parent_pref}{parts[1]}/mod.rs"):
                if cand in known_files:
                    return cand
        else:
            dashed = head.replace("_", "-")
            for known in known_files:
                if known.endswith(f"/{head}/src/lib.rs") or known.endswith(f"/{dashed}/src/lib.rs"):
                    return known
            if "_" in head:
                suffix_crate = head.split("_", 1)[1].replace("_", "-")
                for known in known_files:
                    if known.endswith(f"/{suffix_crate}/src/lib.rs"):
                        return known
        return None
    if src_rel.endswith(".cs"):
        seg_path = imp.replace(".", "/")
        tail_seg = imp.rsplit(".", 1)[-1]
        for known in known_files:
            if not known.endswith(".cs"):
                continue
            if f"/{seg_path}/" in f"/{known}" or known.endswith(f"/{tail_seg}.cs"):
                return known
        return None
    if imp.startswith("."):
        base_dir = Path(src_rel).parent
        joined = (base_dir / imp).as_posix()
        norm_parts: list[str] = []
        for seg in joined.split("/"):
            if seg in ("", "."):
                continue
            if seg == ".." and norm_parts:
                norm_parts.pop()
            else:
                norm_parts.append(seg)
        stem = "/".join(norm_parts)
        for ext in (".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx"):
            cand = stem + ext
            if cand in known_files:
                return cand
    return None


class HybridRetriever:
    """Zero-token SQLite FTS5 + Git Co-Change + Seeded 2-Hop PPR code retriever."""

    def __init__(self, db_path: Path, repo_root: Path) -> None:
        self._db_path = db_path
        self._repo_root = repo_root
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return connect_wal(self._db_path)

    def _connect_ro(self) -> sqlite3.Connection:
        return connect_readonly(self._db_path)

    def _init_schema(self) -> None:
        con = self._connect()
        try:
            with write_transaction(con):
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS indexed_files (
                        path TEXT PRIMARY KEY,
                        sha256 TEXT NOT NULL,
                        mtime_ns INTEGER NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        symbols_csv TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS co_change_edges (
                        file_a TEXT NOT NULL,
                        file_b TEXT NOT NULL,
                        weight REAL NOT NULL,
                        co_commits INTEGER NOT NULL,
                        PRIMARY KEY (file_a, file_b)
                    )
                    """
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS import_edges (
                        src_file TEXT NOT NULL,
                        dst_file TEXT NOT NULL,
                        weight REAL NOT NULL,
                        PRIMARY KEY (src_file, dst_file)
                    )
                    """
                )
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                ver_row = con.execute(
                    "SELECT value FROM meta WHERE key = 'fts_schema_version'"
                ).fetchone()
                cur_ver = str(ver_row[0]) if ver_row is not None else ""
                if cur_ver != _FTS_SCHEMA_VERSION:
                    con.execute("DROP TABLE IF EXISTS code_fts")
                    con.execute("DELETE FROM indexed_files")
                    con.execute("DELETE FROM import_edges")
                    con.execute(
                        """
                        CREATE VIRTUAL TABLE code_fts USING fts5(
                            raw_path UNINDEXED,
                            path,
                            symbols,
                            docstrings,
                            body_tokens,
                            tokenize='unicode61'
                        )
                        """
                    )
                    con.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES ('fts_schema_version', ?)",
                        (_FTS_SCHEMA_VERSION,),
                    )
                else:
                    con.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS code_fts USING fts5(
                            raw_path UNINDEXED,
                            path,
                            symbols,
                            docstrings,
                            body_tokens,
                            tokenize='unicode61'
                        )
                        """
                    )
        finally:
            con.close()

    def _walk_source_files(self) -> list[tuple[str, Path, int, int]]:
        found: list[tuple[str, Path, int, int]] = []
        for root_str, dirs, files in os.walk(self._repo_root):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".venv")]
            root_p = Path(root_str)
            for fname in files:
                fpath = root_p / fname
                if fpath.suffix.lower() not in _SOURCE_SUFFIXES:
                    continue
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_size > _MAX_INDEX_FILE_BYTES:
                    continue
                rel = fpath.relative_to(self._repo_root).as_posix()
                found.append((rel, fpath, st.st_mtime_ns, st.st_size))
        return found

    def _collect_co_change_updates(
        self,
        *,
        prev_head: str | None,
        max_commits: int,
    ) -> tuple[str | None, dict[tuple[str, str], tuple[float, int]] | None]:
        """Run git log outside SQLite write transactions; return (head_sha, edges or None)."""
        if not (self._repo_root / ".git").exists():
            return None, None
        head_res = safe_run(["git", "rev-parse", "HEAD"], cwd=self._repo_root, timeout_s=10.0)
        head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""
        if head_sha and prev_head == head_sha:
            return head_sha, None

        log_res = safe_run(
            [
                "git",
                "log",
                "--no-merges",
                f"-n{max_commits}",
                "--pretty=format:===C===%ct",
                "--name-only",
            ],
            cwd=self._repo_root,
            timeout_s=20.0,
        )
        if log_res.returncode != 0:
            return None, None

        now_ts = int(datetime.now(UTC).timestamp())
        pair_weights: dict[tuple[str, str], tuple[float, int]] = {}
        cur_ts = now_ts
        cur_files: list[str] = []

        def _flush_commit() -> None:
            uniq = sorted(
                {
                    f.replace("\\", "/")
                    for f in cur_files
                    if Path(f).suffix.lower() in _SOURCE_SUFFIXES
                }
            )
            if not (2 <= len(uniq) <= 20):
                return
            age_days = max(0.0, (now_ts - cur_ts) / 86_400.0)
            decay = math.pow(0.5, age_days / 90.0)
            for i in range(len(uniq)):
                for j in range(i + 1, len(uniq)):
                    key = (uniq[i], uniq[j])
                    prev_w, prev_c = pair_weights.get(key, (0.0, 0))
                    pair_weights[key] = (prev_w + decay, prev_c + 1)

        for raw in log_res.stdout.splitlines():
            ln = raw.strip()
            if ln.startswith("===C==="):
                _flush_commit()
                try:
                    cur_ts = int(ln[len("===C===") :])
                except ValueError:
                    cur_ts = now_ts
                cur_files = []
            elif ln:
                cur_files.append(ln)
        _flush_commit()
        return head_sha or None, pair_weights

    def _apply_co_change_updates(
        self,
        con: sqlite3.Connection,
        head_sha: str | None,
        pair_weights: dict[tuple[str, str], tuple[float, int]] | None,
    ) -> int:
        if pair_weights is None:
            cnt_row = con.execute("SELECT COUNT(*) FROM co_change_edges").fetchone()
            return int(cnt_row[0]) if cnt_row else 0
        con.execute("DELETE FROM co_change_edges")
        if pair_weights:
            con.executemany(
                "INSERT INTO co_change_edges(file_a, file_b, weight, co_commits) VALUES (?, ?, ?, ?)",
                [(a, b, round(w, 4), c) for (a, b), (w, c) in pair_weights.items()],
            )
        if head_sha:
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('co_change_head', ?)",
                (head_sha,),
            )
        return len(pair_weights)

    def sync_delta(self, *, max_commits: int = 200) -> DeltaIndexReport:
        """Incrementally sync FTS5, import edges, and git co-change matrix via SHA-256."""
        t0 = time.monotonic()
        disk_files = self._walk_source_files()
        disk_map = {rel: (p, mtime, size) for rel, p, mtime, size in disk_files}
        known_set = set(disk_map.keys())

        existing: dict[str, tuple[str, int, int]] = {}
        prev_head: str | None = None
        if self._db_path.is_file():
            ro_con = self._connect_ro()
            try:
                existing = {
                    row[0]: (row[1], int(row[2]), int(row[3]))
                    for row in ro_con.execute(
                        "SELECT path, sha256, mtime_ns, size_bytes FROM indexed_files"
                    )
                }
                head_row = ro_con.execute(
                    "SELECT value FROM meta WHERE key = 'co_change_head'"
                ).fetchone()
                prev_head = str(head_row[0]) if head_row is not None else None
            finally:
                ro_con.close()

        to_remove = [p for p in existing if p not in disk_map]
        stat_only_updates: list[tuple[int, int, str]] = []
        upserts: list[tuple[str, str, int, int, list[str], str, str, list[str]]] = []

        for rel, (fpath, mtime_ns, size_bytes) in disk_map.items():
            prev = existing.get(rel)
            if prev is not None and prev[1] == mtime_ns and prev[2] == size_bytes:
                continue
            try:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            digest = sha256_hex(text)
            if prev is not None and prev[0] == digest:
                stat_only_updates.append((mtime_ns, size_bytes, rel))
                continue
            symbols, docs, raw_imports = _extract_symbols_and_imports(rel, text)
            targets = [
                tgt
                for imp in raw_imports
                if (tgt := _resolve_import_target(rel, imp, known_set)) and tgt != rel
            ]
            upserts.append((rel, digest, mtime_ns, size_bytes, symbols, docs, text[:8_000], targets))

        head_sha, pair_weights = self._collect_co_change_updates(
            prev_head=prev_head, max_commits=max_commits
        )

        added_or_updated = 0
        removed = 0
        con = self._connect()
        try:
            with write_transaction(con):
                for rel in to_remove:
                    con.execute("DELETE FROM indexed_files WHERE path = ?", (rel,))
                    con.execute("DELETE FROM code_fts WHERE raw_path = ?", (rel,))
                    con.execute(
                        "DELETE FROM import_edges WHERE src_file = ? OR dst_file = ?", (rel, rel)
                    )
                    removed += 1

                for mtime_ns, size_bytes, rel in stat_only_updates:
                    con.execute(
                        "UPDATE indexed_files SET mtime_ns = ?, size_bytes = ? WHERE path = ?",
                        (mtime_ns, size_bytes, rel),
                    )

                for rel, digest, mtime_ns, size_bytes, symbols, docs, body_head, targets in upserts:
                    con.execute("DELETE FROM code_fts WHERE raw_path = ?", (rel,))
                    con.execute(
                        "INSERT INTO code_fts(raw_path, path, symbols, docstrings, body_tokens) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            rel,
                            split_code_identifiers(rel),
                            split_code_identifiers(" ".join(symbols)),
                            split_code_identifiers(docs),
                            split_code_identifiers(body_head),
                        ),
                    )
                    con.execute(
                        "INSERT OR REPLACE INTO indexed_files("
                        "path, sha256, mtime_ns, size_bytes, symbols_csv"
                        ") VALUES (?, ?, ?, ?, ?)",
                        (rel, digest, mtime_ns, size_bytes, ",".join(symbols[:40])),
                    )
                    con.execute("DELETE FROM import_edges WHERE src_file = ?", (rel,))
                    for tgt in targets:
                        con.execute(
                            "INSERT OR REPLACE INTO import_edges(src_file, dst_file, weight) "
                            "VALUES (?, ?, ?)",
                            (rel, tgt, 1.0),
                        )
                    added_or_updated += 1

                co_edges = self._apply_co_change_updates(con, head_sha, pair_weights)
                total_row = con.execute("SELECT COUNT(*) FROM indexed_files").fetchone()
                total_indexed = int(total_row[0]) if total_row else 0
        finally:
            con.close()

        dur = int((time.monotonic() - t0) * 1000)
        return DeltaIndexReport(
            total_indexed_files=total_indexed,
            added_or_updated=added_or_updated,
            removed=removed,
            co_change_edges=co_edges,
            duration_ms=dur,
        )

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 8,
        graph: CodeGraph | None = None,
    ) -> list[RetrievedFile]:
        """Fuse FTS5 BM25 + Git Co-Change + Seeded 2-Hop Personalized PageRank via RRF."""
        _ = graph
        tokens = [t for t in split_code_identifiers(query).split() if len(t) >= 2]
        if not tokens:
            return []
        uniq_tokens = list(dict.fromkeys(tokens))[:14]
        fts_query = " OR ".join(f'"{t}"' for t in uniq_tokens)

        if not self._db_path.is_file():
            return []

        con = self._connect_ro()
        try:
            # Map indexed file rowids/paths
            all_paths = [
                row[0] for row in con.execute("SELECT path FROM indexed_files ORDER BY path")
            ]
            if not all_paths:
                return []
            symbols_by_path: dict[str, list[str]] = {
                row[0]: [s for s in str(row[1]).split(",") if s]
                for row in con.execute("SELECT path, symbols_csv FROM indexed_files")
            }

            # 1. BM25 over FTS5 (column weights: raw_path=0, path=4.0, symbols=3.5, docstrings=1.5, body=1.0)
            bm25_paths: list[str] = []
            try:
                rows = con.execute(
                    """
                    SELECT raw_path, bm25(code_fts, 0.0, 4.0, 3.5, 1.5, 1.0) AS score
                    FROM code_fts
                    WHERE code_fts MATCH ?
                    ORDER BY score ASC
                    LIMIT ?
                    """,
                    (fts_query, max(top_k * 3, 20)),
                ).fetchall()
                bm25_paths = [str(r[0]) for r in rows if str(r[0]) in symbols_by_path]
            except sqlite3.OperationalError:
                bm25_paths = []

            # Also boost exact path mentions in query
            q_norm = query.replace("\\", "/")
            explicit_hits = [p for p in all_paths if p in q_norm or Path(p).name in q_norm]
            for hit in reversed(explicit_hits):
                if hit in bm25_paths:
                    bm25_paths.remove(hit)
                bm25_paths.insert(0, hit)

            if not bm25_paths:
                return []

            # 2. Git Co-Change expansion from top BM25 seeds
            seeds = bm25_paths[:5]
            co_scores: dict[str, float] = {}
            for seed in seeds:
                for row in con.execute(
                    "SELECT file_b, weight FROM co_change_edges WHERE file_a = ? "
                    "UNION ALL "
                    "SELECT file_a, weight FROM co_change_edges WHERE file_b = ?",
                    (seed, seed),
                ):
                    nbr = str(row[0])
                    w = float(row[1])
                    if nbr in symbols_by_path:
                        co_scores[nbr] = co_scores.get(nbr, 0.0) + w
            co_ranked = [p for p, _ in sorted(co_scores.items(), key=lambda kv: kv[1], reverse=True)]

            # 3. Seeded 2-Hop Personalized PageRank over import + co-change graph
            adj: dict[str, dict[str, float]] = {}
            for src, dst, w in con.execute("SELECT src_file, dst_file, weight FROM import_edges"):
                adj.setdefault(str(src), {})[str(dst)] = float(w)
                adj.setdefault(str(dst), {})[str(src)] = float(w) * 0.5
            for a, b, w in con.execute("SELECT file_a, file_b, weight FROM co_change_edges"):
                adj.setdefault(str(a), {})[str(b)] = adj.get(str(a), {}).get(str(b), 0.0) + float(w)
                adj.setdefault(str(b), {})[str(a)] = adj.get(str(b), {}).get(str(a), 0.0) + float(w)

            pers: dict[str, float] = {}
            for idx, p in enumerate(bm25_paths[:8]):
                pers[p] = pers.get(p, 0.0) + (1.0 / (idx + 1))
            ppr_scores = compute_pagerank(all_paths, adj, personalization=pers)
            ppr_ranked = [
                p
                for p, _ in sorted(ppr_scores.items(), key=lambda kv: kv[1], reverse=True)[: top_k * 3]
            ]
        finally:
            con.close()

        # Reciprocal Rank Fusion (RRF, k=60)
        bm25_pos = {p: i + 1 for i, p in enumerate(bm25_paths)}
        co_pos = {p: i + 1 for i, p in enumerate(co_ranked)}
        ppr_pos = {p: i + 1 for i, p in enumerate(ppr_ranked)}

        candidates = set(bm25_pos) | set(co_pos) | set(ppr_pos)
        fused: list[RetrievedFile] = []
        for path in candidates:
            r_bm25 = bm25_pos.get(path)
            r_co = co_pos.get(path)
            r_ppr = ppr_pos.get(path)
            score = 0.0
            if r_bm25 is not None:
                score += 1.2 / (60.0 + r_bm25)
            if r_co is not None:
                score += 0.9 / (60.0 + r_co)
            if r_ppr is not None:
                score += 0.7 / (60.0 + r_ppr)
            if path in explicit_hits:
                score += 0.05
            fused.append(
                RetrievedFile(
                    path=path,
                    rrf_score=round(score, 6),
                    bm25_rank=r_bm25,
                    co_change_rank=r_co,
                    ppr_rank=r_ppr,
                    matched_symbols=symbols_by_path.get(path, [])[:6],
                )
            )

        fused.sort(key=lambda item: (-item.rrf_score, item.path))
        return fused[:top_k]
