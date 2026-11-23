"""Heading-aware passage retrieval with TR/EN stemming, ACK gate & SHA-256 freshness (V8-P2)."""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel
from app.memory.context_builder import estimate_tokens

__all__ = [
    "ACK_PHRASES",
    "PASSAGE_INDEX_DB",
    "PassageHit",
    "PassageRetrievalResult",
    "PassageRetriever",
    "is_ack_message",
    "is_sensitive_path",
    "normalize_bilingual_text",
    "tokenize_bilingual",
]

PASSAGE_INDEX_DB: Final[str] = "passages_v8.sqlite3"
_CHUNK_TARGET_CHARS: Final[int] = 900
_CHUNK_OVERLAP_CHARS: Final[int] = 200
_LONG_PROMPT_CHARS: Final[int] = 400
_RARE_IDF_TOP_K: Final[int] = 12

_TR_FOLD_MAP: Final[dict[int, str]] = str.maketrans(
    {
        "\u0130": "i",
        "I": "i",
        "\u0131": "i",
        "Ş": "s",
        "ş": "s",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)

# Hyphenated identifiers like ADR-0007, V8-P2, M12-4 are preserved intact.
_HYPHEN_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[a-z0-9]{1,12}(?:-[a-z0-9]{1,12})+\b",
    re.IGNORECASE,
)
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9_]+")
_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FRONTMATTER_RE: Final[re.Pattern[str]] = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)

_TR_EN_SUFFIXES: Final[tuple[str, ...]] = (
    "miyor",
    "iyor",
    "uyor",
    "uyor",
    "lar",
    "ler",
    "lik",
    "luk",
    "mak",
    "mek",
    "dan",
    "den",
    "tan",
    "ten",
    "nin",
    "nun",
    "ing",
    "tion",
    "ment",
    "ed",
    "es",
    "ma",
    "me",
)

_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "into",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "not",
        "but",
        "you",
        "your",
        "bir",
        "ve",
        "ile",
        "icin",
        "ama",
        "gibi",
        "daha",
        "olan",
        "olarak",
        "bu",
        "su",
    }
)

_SENSITIVE_DIR_WORDS: Final[frozenset[str]] = frozenset(
    {
        "kasa",
        "sifre",
        "password",
        "passwords",
        "secret",
        "secrets",
        "private",
        ".env",
        "credentials",
        "vault_raw",
    }
)

ACK_PHRASES: Final[frozenset[str]] = frozenset(
    {
        "evet",
        "tamam",
        "ok",
        "olur",
        "devam",
        "anladim",
        "aynen",
        "super",
        "harika",
        "tesekkurler",
        "tesekkur",
        "sagol",
        "yes",
        "okay",
        "continue",
        "go ahead",
        "thanks",
        "thank you",
        "lgtm",
        "sounds good",
        "sure",
        "yep",
        "yup",
        "alright",
    }
)


def normalize_bilingual_text(text: str) -> str:
    """NFC-normalize and Turkish-fold text into lowercase ASCII-friendly form."""
    nfc = unicodedata.normalize("NFC", text)
    folded = nfc.translate(_TR_FOLD_MAP).lower()
    decomposed = unicodedata.normalize("NFKD", folded)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _stem_token(tok: str) -> str:
    if "-" in tok or len(tok) <= 4:
        return tok
    for suf in _TR_EN_SUFFIXES:
        if tok.endswith(suf) and len(tok) - len(suf) >= 3:
            return tok[: -len(suf)]
    return tok


def tokenize_bilingual(text: str) -> list[str]:
    """Tokenize TR/EN text preserving hyphenated identifiers (`ADR-0007`, `V8-P2`)."""
    norm = normalize_bilingual_text(text)
    tokens: list[str] = []
    seen_spans: set[str] = set()

    for m in _HYPHEN_ID_RE.finditer(norm):
        ident = m.group(0).lower()
        tokens.append(ident)
        seen_spans.add(ident)

    for m in _WORD_RE.finditer(norm):
        w = m.group(0)
        if len(w) < 2 or w in _STOPWORDS:
            continue
        stemmed = _stem_token(w)
        tokens.append(stemmed)
        if stemmed != w:
            tokens.append(w)

    return tokens


def is_ack_message(prompt: str) -> bool:
    """Return True if prompt is a pure TR/EN acknowledgement/continuation message."""
    norm = normalize_bilingual_text(prompt)
    cleaned = re.sub(r"[^\w\s]", " ", norm)
    collapsed = " ".join(cleaned.split())
    if not collapsed:
        return True
    if collapsed in ACK_PHRASES:
        return True
    words = collapsed.split()
    return len(words) <= 2 and all(w in ACK_PHRASES for w in words)


def is_sensitive_path(path: Path) -> bool:
    """Return True if any path segment matches Unicode-folded sensitive folder names."""
    for part in path.parts:
        norm = normalize_bilingual_text(part)
        if norm in _SENSITIVE_DIR_WORDS:
            return True
        words = re.findall(r"[a-z0-9_.]+", norm)
        if any(w in _SENSITIVE_DIR_WORDS for w in words):
            return True
    return False


def _has_private_or_untrusted_frontmatter(raw_text: str) -> bool:
    m = _FRONTMATTER_RE.match(raw_text)
    if m is None:
        return False
    fm = m.group(1).lower()
    if re.search(r"\bvisibility\s*:\s*private\b", fm):
        return True
    return bool(re.search(r"\btrust\s*:\s*untrusted\b", fm))


def _file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _chunk_markdown_headings(
    text: str,
    *,
    target_chars: int = _CHUNK_TARGET_CHARS,
    overlap_chars: int = _CHUNK_OVERLAP_CHARS,
) -> list[tuple[str, int, int, str]]:
    """Split markdown on headings into ~900-char passages with 200-char overlap."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if not lines:
        return []

    sections: list[tuple[str, int, list[tuple[int, str]]]] = []
    cur_heading = "(root)"
    cur_start = 1
    cur_lines: list[tuple[int, str]] = []

    for idx, line in enumerate(lines, start=1):
        hm = _HEADING_RE.match(line)
        if hm is not None:
            if cur_lines:
                sections.append((cur_heading, cur_start, cur_lines))
            cur_heading = hm.group(2).strip()
            cur_start = idx
            cur_lines = [(idx, line)]
        else:
            cur_lines.append((idx, line))
    if cur_lines:
        sections.append((cur_heading, cur_start, cur_lines))

    chunks: list[tuple[str, int, int, str]] = []
    for heading, _sline, sec_lines in sections:
        sec_text = "\n".join(ln for _, ln in sec_lines).strip()
        if not sec_text:
            continue
        if len(sec_text) <= target_chars:
            chunks.append((heading, sec_lines[0][0], sec_lines[-1][0], sec_text))
            continue

        # Sliding window by lines with ~overlap_chars overlap
        start_i = 0
        while start_i < len(sec_lines):
            acc: list[tuple[int, str]] = []
            acc_len = 0
            i = start_i
            while i < len(sec_lines):
                ln = sec_lines[i][1]
                if acc and acc_len + len(ln) + 1 > target_chars:
                    break
                acc.append(sec_lines[i])
                acc_len += len(ln) + 1
                i += 1
            body = "\n".join(ln for _, ln in acc).strip()
            if body:
                chunks.append((heading, acc[0][0], acc[-1][0], body))
            if i >= len(sec_lines):
                break
            # Rewind for overlap
            back_chars = 0
            next_i = i
            while next_i > start_i + 1 and back_chars < overlap_chars:
                next_i -= 1
                back_chars += len(sec_lines[next_i][1]) + 1
            start_i = max(start_i + 1, next_i)
    return chunks


class PassageHit(FrozenModel):
    """Single retrieved heading-aware Brain passage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_path: str
    heading: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    text: str
    source_sha256: str
    score: float = 0.0


class PassageRetrievalResult(FrozenModel):
    """Aggregate result from PassageRetriever with freshness & ACK-gate telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passages: list[PassageHit] = Field(default_factory=list)
    unmatched_terms: list[str] = Field(default_factory=list)
    stale_excluded_count: int = Field(default=0, ge=0)
    skipped_reason: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)


class PassageRetriever:
    """SQLite FTS5 heading-aware passage retriever with SHA-256 freshness & ACK gate."""

    def __init__(self, db_path: Path, roots: Sequence[Path]) -> None:
        self._db_path = db_path
        self._roots = [r.resolve() for r in roots]
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS passages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    abs_path TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    heading TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    norm_tokens TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_passages_abs ON passages(abs_path);
                CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
                    norm_tokens,
                    content='passages',
                    content_rowid='id'
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _discover_markdown_files(self) -> list[tuple[Path, str]]:
        found: list[tuple[Path, str]] = []
        seen: set[Path] = set()
        for root in self._roots:
            if not root.is_dir():
                continue
            for md in sorted(root.rglob("*.md")):
                resolved = md.resolve()
                if resolved in seen:
                    continue
                if is_sensitive_path(resolved):
                    continue
                if any(
                    part.startswith(".") and part not in (".gladron_brain", ".agents")
                    for part in md.relative_to(root).parts
                ):
                    continue
                seen.add(resolved)
                rel = md.relative_to(root).as_posix()
                found.append((resolved, rel))
        return found

    def index_all(self) -> int:
        """Index all eligible non-sensitive Markdown files across configured roots."""
        files = self._discover_markdown_files()
        conn = self._connect()
        indexed_chunks = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM passages")
            conn.execute("DELETE FROM passages_fts")
            for abs_path, rel_path in files:
                sha = _file_sha256(abs_path)
                if sha is None:
                    continue
                try:
                    raw = abs_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if _has_private_or_untrusted_frontmatter(raw):
                    continue
                for heading, sline, eline, body in _chunk_markdown_headings(raw):
                    toks = " ".join(tokenize_bilingual(f"{heading} {body}"))
                    cur = conn.execute(
                """
                INSERT INTO passages (
                    abs_path, source_path, heading, start_line,
                    end_line, text, norm_tokens, source_sha256
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                        (str(abs_path), rel_path, heading, sline, eline, body, toks, sha),
                    )
                    rowid = cur.lastrowid
                    conn.execute(
                        "INSERT INTO passages_fts(rowid, norm_tokens) VALUES (?, ?)",
                        (rowid, toks),
                    )
                    indexed_chunks += 1
            conn.commit()
        finally:
            conn.close()
        return indexed_chunks

    def _reduce_long_prompt_terms(
        self,
        conn: sqlite3.Connection,
        terms: Sequence[str],
    ) -> list[str]:
        unique = list(dict.fromkeys(terms))
        if len(unique) <= _RARE_IDF_TOP_K:
            return unique
        total_docs = int(conn.execute("SELECT COUNT(*) FROM passages").fetchone()[0] or 1)
        doc_freq: Counter[str] = Counter()
        rows = conn.execute("SELECT norm_tokens FROM passages").fetchall()
        for (tok_str,) in rows:
            tok_set = set(str(tok_str).split())
            for t in unique:
                if t in tok_set:
                    doc_freq[t] += 1

        def _idf_score(t: str) -> tuple[int, float, int]:
            df = doc_freq.get(t, 0)
            is_id = 1 if "-" in t else 0
            idf = math.log((total_docs + 1.0) / (df + 1.0)) + 1.0
            # Prefer terms that actually appear in at least 1 doc, then highest IDF
            present = 1 if df > 0 else 0
            return (present, idf + is_id * 1.5, len(t))

        ranked = sorted(unique, key=_idf_score, reverse=True)
        return ranked[:_RARE_IDF_TOP_K]

    def retrieve(
        self,
        query: str,
        *,
        max_passages: int = 5,
        token_budget: int = 1_200,
        auto_reindex_stale: bool = False,
    ) -> PassageRetrievalResult:
        """Retrieve fresh heading-aware passages matching `query` within `token_budget`."""
        if is_ack_message(query):
            return PassageRetrievalResult(
                passages=[],
                unmatched_terms=[],
                stale_excluded_count=0,
                skipped_reason="ack_message",
                estimated_tokens=0,
            )

        raw_terms = list(dict.fromkeys(tokenize_bilingual(query)))
        if not raw_terms:
            return PassageRetrievalResult(
                passages=[],
                unmatched_terms=[],
                stale_excluded_count=0,
                skipped_reason="empty_query",
                estimated_tokens=0,
            )

        conn = self._connect()
        try:
            search_terms = (
                self._reduce_long_prompt_terms(conn, raw_terms)
                if len(query) > _LONG_PROMPT_CHARS
                else raw_terms[:20]
            )
            fts_terms = [f'"{t}"' for t in search_terms if t]
            if not fts_terms:
                return PassageRetrievalResult(skipped_reason="empty_query")

            fts_expr = " OR ".join(fts_terms)
            rows = conn.execute(
                """
                SELECT p.abs_path, p.source_path, p.heading, p.start_line, p.end_line,
                       p.text, p.norm_tokens, p.source_sha256, bm25(passages_fts) AS rank
                FROM passages_fts
                JOIN passages p ON p.id = passages_fts.rowid
                WHERE passages_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                """,
                (fts_expr, max(20, max_passages * 4)),
            ).fetchall()
        finally:
            conn.close()

        stale_excluded = 0
        hits: list[PassageHit] = []
        matched_term_set: set[str] = set()
        used_tokens = 0
        sha_cache: dict[str, str | None] = {}

        for abs_str, src_path, heading, sline, eline, body, norm_toks, idx_sha, rank in rows:
            abs_p = Path(abs_str)
            if is_sensitive_path(abs_p):
                continue
            if abs_str not in sha_cache:
                sha_cache[abs_str] = _file_sha256(abs_p)
            disk_sha = sha_cache[abs_str]
            if disk_sha is None or disk_sha != idx_sha:
                stale_excluded += 1
                continue

            tok_set = set(str(norm_toks).split())
            overlap = [t for t in search_terms if t in tok_set]
            if not overlap:
                continue
            matched_term_set.update(overlap)

            cost = estimate_tokens(body)
            if hits and used_tokens + cost > token_budget:
                continue
            if len(hits) >= max_passages:
                break

            hits.append(
                PassageHit(
                    source_path=str(src_path),
                    heading=str(heading),
                    start_line=int(sline),
                    end_line=int(eline),
                    text=str(body),
                    source_sha256=str(idx_sha),
                    score=round(-float(rank), 4),
                )
            )
            used_tokens += cost

        if stale_excluded > 0 and auto_reindex_stale:
            self.index_all()

        unmatched = [t for t in search_terms if t not in matched_term_set]
        return PassageRetrievalResult(
            passages=hits,
            unmatched_terms=unmatched,
            stale_excluded_count=stale_excluded,
            skipped_reason=None,
            estimated_tokens=used_tokens,
        )
