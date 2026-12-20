"""Heading-aware passage retrieval (V3.22: TR/EN stemming, privacy aliases, incremental sync & balanced)."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field

from app.core.sqlite_wal import connect_readonly, connect_wal, write_transaction
from app.core.types import FrozenModel
from app.memory.context_builder import estimate_tokens

__all__ = [
    "ACK_PHRASES",
    "GLOSSARY_FILENAMES",
    "PASSAGE_INDEX_DB",
    "PassageHit",
    "PassageRetrievalResult",
    "PassageRetriever",
    "expand_terms_with_glossary",
    "is_ack_message",
    "is_private_or_untrusted_note",
    "is_sensitive_path",
    "load_glossary",
    "normalize_bilingual_text",
    "tokenize_bilingual",
]

PASSAGE_INDEX_DB: Final[str] = "passages_v8.sqlite3"
GLOSSARY_FILENAMES: Final[tuple[str, ...]] = ("knowledge/Glossary.md", "knowledge/Sozluk.md")
_GLOSSARY_MAX_BYTES: Final[int] = 65_536
_GLOSSARY_MAX_LINES: Final[int] = 512
_GLOSSARY_MAX_TERMS_PER_ENTRY: Final[int] = 8
_GLOSSARY_MAX_EXPANSION_TERMS: Final[int] = 16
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
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
    }
)

# Hyphenated identifiers like ADR-0007, V8-P2, CVE-2026-109619 are preserved intact & catenated.
_HYPHEN_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[a-z0-9]{1,12}(?:-[a-z0-9]{1,12})+\b",
    re.IGNORECASE,
)
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9_]+")
_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FRONTMATTER_RE: Final[re.Pattern[str]] = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_URL_CLEAN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w.@/-])(?:"
    r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?:[^\s/@]+@)?(?P<host>[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::\d+)?"
    r"|(?P<bare>(?:[a-z0-9-]+\.)+[a-z]{2,6})"
    r")(?![\w-]|\.[a-z0-9])",
    re.IGNORECASE,
)
_SECOND_LEVEL_TLDS: Final[frozenset[str]] = frozenset({"co", "com", "net", "org", "gov", "edu", "ac"})
_GENERIC_TLDS: Final[frozenset[str]] = frozenset(
    {"com", "net", "org", "io", "dev", "app", "ai", "info", "xyz"}
)

_TR_EN_SUFFIXES: Final[tuple[str, ...]] = (
    "miyor",
    "iyor",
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

# V3.16/V3.21 Turkish question wrappers & discourse fillers stripped from queries (not indexed notes).
_QUERY_FILLER_SURFACES: Final[frozenset[str]] = frozenset(
    {
        "hakkinda",
        "nedir",
        "nasil",
        "biliyoruz",
        "bilgiler",
        "konusunda",
        "konu",
        "da",
        "de",
        "ta",
        "te",
        "ki",
        "sey",
        "degil",
        "mi",
        "mu",
        "misin",
        "musun",
        "what",
        "about",
        "know",
        "tell",
        "please",
    }
)

_SENSITIVE_DIR_WORDS: Final[frozenset[str]] = frozenset(
    {
        "kasa",
        "sifre",
        "parola",
        "kimlik",
        "finans",
        "fatura",
        "maas",
        "ozel",
        "gizli",
        "gizlilik",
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

_PRIVACY_ALIAS_KEYS: Final[frozenset[str]] = frozenset({"private", "gizli"})
_PRIVACY_FALSY_VALUES: Final[frozenset[str]] = frozenset(
    {"", "false", "no", "n", "off", "0", "hayir", "yok", "yanlis"}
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
    """NFC-normalize and Turkish-fold text into lowercase ASCII-friendly form (v3.28.2 ASCII fast-path)."""
    if text.isascii():
        return text.lower()
    nfc = unicodedata.normalize("NFC", text)
    folded = nfc.translate(_TR_FOLD_MAP).lower()
    decomposed = unicodedata.normalize("NFKD", folded)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _has_supersedes_frontmatter(raw_text: str) -> bool:
    stripped = raw_text.lstrip("\ufeff")
    match = _FRONTMATTER_RE.match(stripped)
    if not match:
        return False
    for line in match.group(1).splitlines():
        if re.match(r"^\s*supersedes\s*:\s*\S+", line, re.IGNORECASE):
            return True
    return False


def load_glossary(roots: Sequence[Path]) -> list[frozenset[str]]:
    """Load bounded synonym groups from `knowledge/Glossary.md` or `knowledge/Sozluk.md` (v3.25.0)."""
    groups: list[frozenset[str]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for rel in GLOSSARY_FILENAMES:
            cand = root / rel
            if not cand.is_file() or cand.is_symlink() or is_sensitive_path(cand):
                continue
            try:
                raw_bytes = cand.read_bytes()[:_GLOSSARY_MAX_BYTES]
                raw_text = raw_bytes.decode("utf-8-sig", errors="replace")
            except OSError:
                continue
            if is_private_or_untrusted_note(raw_text) or _has_supersedes_frontmatter(raw_text):
                continue
            body = _FRONTMATTER_RE.sub("", raw_text, count=1)
            for line in body.splitlines()[:_GLOSSARY_MAX_LINES]:
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                if stripped.startswith(("- ", "* ")):
                    stripped = stripped[2:].strip()
                parts = [p.strip() for p in stripped.split("=") if p.strip()]
                if len(parts) < 2:
                    continue
                group_tokens: list[str] = []
                for part in parts[:_GLOSSARY_MAX_TERMS_PER_ENTRY]:
                    for tok in tokenize_bilingual(part, strip_fillers=False):
                        if tok not in group_tokens:
                            group_tokens.append(tok)
                if len(group_tokens) >= 2:
                    groups.append(frozenset(group_tokens))
    return groups


def expand_terms_with_glossary(
    terms: Sequence[str],
    glossary: Sequence[frozenset[str]],
) -> list[str]:
    """Return bounded synonym expansion tokens not already present in `terms` (max 16)."""
    if not terms or not glossary:
        return []
    base = set(terms)
    added: list[str] = []
    for group in glossary:
        if base & group:
            for syn in sorted(group):
                if syn not in base and syn not in added:
                    added.append(syn)
                    if len(added) >= _GLOSSARY_MAX_EXPANSION_TERMS:
                        return added
    return added


def _clean_query_urls(query: str) -> str:
    """Strip URL scheme/TLD/www/IPv4 noise while preserving meaningful host/path tokens (V3.21)."""

    def _replace(match: re.Match[str]) -> str:
        host = (match.group("host") or match.group("bare") or "").lower()
        labels = host.split(".")
        if (
            not match.group("scheme")
            and labels[0] != "www"
            and labels[-1] not in _GENERIC_TLDS
            and not (len(labels) >= 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL_TLDS)
        ):
            return match.group(0)
        if len(labels) == 4 and all(lbl.isdigit() for lbl in labels):
            return " "
        if len(labels) > 1:
            tld = labels.pop()
            if len(tld) == 2 and labels and labels[-1] in _SECOND_LEVEL_TLDS:
                labels.pop()
        kept = [lbl for lbl in labels if lbl != "www"]
        return (" ".join(kept) + " ") if kept else " "

    return _URL_CLEAN_RE.sub(_replace, query)


def _strip_query_fillers(norm_text: str) -> str:
    """Remove Turkish/EN question filler surfaces from normalized query text (V3.16)."""
    return re.sub(
        r"\b[a-z0-9]+\b",
        lambda m: " " if m.group(0) in _QUERY_FILLER_SURFACES else m.group(0),
        norm_text,
    )


def _stem_token(tok: str) -> str:
    if "-" in tok or len(tok) <= 4:
        return tok
    for suf in _TR_EN_SUFFIXES:
        if tok.endswith(suf) and len(tok) - len(suf) >= 3:
            return tok[: -len(suf)]
    return tok


def tokenize_bilingual(text: str, *, strip_fillers: bool = False) -> list[str]:
    """Tokenize TR/EN text preserving hyphenated and catenated identifiers (`ADR-0007` & `adr0007`)."""
    cleaned = _clean_query_urls(text) if strip_fillers else text
    norm = normalize_bilingual_text(cleaned)
    if strip_fillers:
        norm = _strip_query_fillers(norm)
    tokens: list[str] = []

    for m in _HYPHEN_ID_RE.finditer(norm):
        ident = m.group(0).lower()
        tokens.append(ident)
        catenated = ident.replace("-", "")
        if catenated and catenated != ident:
            tokens.append(catenated)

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


def is_private_or_untrusted_note(raw_text: str) -> bool:
    """Fail-closed frontmatter privacy & trust check (V3.19/V3.22, BOM-safe).

    Recognizes `Visibility: private` (case-insensitive), `private: true`/`1`/`evet`,
    `gizli: evet`/`true`, `tags: [private]`/`[gizli]`/`#private/...`, and `trust: untrusted`.
    """
    text = raw_text.lstrip("\ufeff")
    m = _FRONTMATTER_RE.match(text)
    if m is None:
        return False
    fm_block = m.group(1)
    in_tags_list = False
    for raw_line in fm_block.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if in_tags_list and stripped.startswith("- "):
            tag_val = normalize_bilingual_text(stripped[2:].strip().strip("\"'").lstrip("#"))
            if tag_val in _PRIVACY_ALIAS_KEYS or tag_val.startswith(("private/", "gizli/")):
                return True
            continue
        if ":" not in stripped:
            in_tags_list = False
            continue
        in_tags_list = False
        raw_key, _, raw_val = stripped.partition(":")
        key = normalize_bilingual_text(raw_key.strip().strip("\"'"))
        val = normalize_bilingual_text(raw_val.strip().strip("\"'"))

        if key == "visibility" and val == "private":
            return True
        if key == "trust" and val == "untrusted":
            return True
        if key in _PRIVACY_ALIAS_KEYS and val not in _PRIVACY_FALSY_VALUES:
            return True
        if key in ("tags", "tag"):
            if not raw_val.strip():
                in_tags_list = True
            else:
                inner = raw_val.strip().strip("[]")
                for part in re.split(r"[,\s]+", inner):
                    tok = normalize_bilingual_text(part.strip().strip("\"'").lstrip("#"))
                    if tok in _PRIVACY_ALIAS_KEYS or tok.startswith(("private/", "gizli/")):
                        return True
    return False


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
    """Split markdown on headings into ~900-char passages with 200-char overlap (BOM-safe)."""
    clean_text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = clean_text.splitlines()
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
            back_chars = 0
            next_i = i
            while next_i > start_i + 1 and back_chars < overlap_chars:
                next_i -= 1
                back_chars += len(sec_lines[next_i][1]) + 1
            start_i = max(start_i + 1, next_i)
    return chunks


def _trim_passage_around_matches(body: str, search_terms: Sequence[str], max_tokens: int) -> str:
    """Center-crop a passage around the line with highest query-term overlap for balanced mode."""
    if estimate_tokens(body) <= max_tokens:
        return body
    lines = body.splitlines()
    if not lines:
        return body
    term_set = set(search_terms)
    best_idx = 0
    best_score = -1
    for idx, ln in enumerate(lines):
        score = len(set(tokenize_bilingual(ln)) & term_set)
        if score > best_score:
            best_score = score
            best_idx = idx
    kept: list[str] = [lines[best_idx]]
    used = estimate_tokens(lines[best_idx])
    lo, hi = best_idx - 1, best_idx + 1
    while (lo >= 0 or hi < len(lines)) and used < max_tokens:
        added = False
        if hi < len(lines):
            cost = estimate_tokens(lines[hi])
            if used + cost <= max_tokens:
                kept.append(lines[hi])
                used += cost
                hi += 1
                added = True
        if lo >= 0 and used < max_tokens:
            cost = estimate_tokens(lines[lo])
            if used + cost <= max_tokens:
                kept.insert(0, lines[lo])
                used += cost
                lo -= 1
                added = True
        if not added:
            break
    return "\n".join(kept).strip()


def _resolve_abstain_threshold(explicit: float | None) -> float:
    if explicit is not None:
        return max(0.0, min(1.0, float(explicit)))
    raw = (
        os.environ.get("GLADRON_BRAIN_ABSTAIN_COVERAGE", "").strip()
        or os.environ.get("BEYIN_V3_ABSTAIN_COVERAGE", "").strip()
    )
    if not raw:
        return 0.0
    try:
        val = float(raw)
        return max(0.0, min(1.0, val)) if math.isfinite(val) else 0.0
    except ValueError:
        return 0.0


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
    """Aggregate result from PassageRetriever with freshness, coverage & ACK-gate telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passages: list[PassageHit] = Field(default_factory=list)
    unmatched_terms: list[str] = Field(default_factory=list)
    stale_excluded_count: int = Field(default=0, ge=0)
    skipped_reason: str | None = None
    estimated_tokens: int = Field(default=0, ge=0)
    coverage_ratio: float = Field(default=1.0, ge=0.0, le=1.0)


class PassageRetriever:
    """SQLite FTS5 heading-aware passage retriever with incremental sync, privacy & balanced share."""

    def __init__(self, db_path: Path, roots: Sequence[Path]) -> None:
        self._db_path = db_path
        self._roots = [r.resolve() for r in roots]
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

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
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_passages_abs ON passages(abs_path)")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS file_index_meta (
                        abs_path TEXT PRIMARY KEY,
                        mtime_ns INTEGER NOT NULL,
                        size INTEGER NOT NULL,
                        source_sha256 TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
                        norm_tokens,
                        content='passages',
                        content_rowid='id'
                    )
                    """
                )
        finally:
            conn.close()

    def passage_count(self) -> int:
        """Return total indexed passage chunks."""
        if not self._db_path.is_file():
            return 0
        conn = self._connect_ro()
        try:
            row = conn.execute("SELECT COUNT(*) FROM passages").fetchone()
            return int(row[0]) if row else 0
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
                    part.startswith(".") and part not in (".gladron_brain", ".devbrain", ".agents")
                    for part in md.relative_to(root).parts
                ):
                    continue
                seen.add(resolved)
                rel = md.relative_to(root).as_posix()
                found.append((resolved, rel))
        return found

    def _insert_file_passages(
        self,
        conn: sqlite3.Connection,
        abs_path: Path,
        rel_path: str,
        sha: str,
        raw: str,
        mtime_ns: int,
        size: int,
    ) -> int:
        indexed = 0
        stem_tokens = " ".join(tokenize_bilingual(abs_path.stem))
        for heading, sline, eline, body in _chunk_markdown_headings(raw):
            toks = " ".join(tokenize_bilingual(f"{stem_tokens} {heading} {body}"))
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
            indexed += 1
        conn.execute(
            """
            INSERT OR REPLACE INTO file_index_meta(abs_path, mtime_ns, size, source_sha256)
            VALUES (?, ?, ?, ?)
            """,
            (str(abs_path), mtime_ns, size, sha),
        )
        return indexed

    def _delete_file_passages(self, conn: sqlite3.Connection, abs_str: str) -> None:
        rows = conn.execute(
            "SELECT id, norm_tokens FROM passages WHERE abs_path = ?",
            (abs_str,),
        ).fetchall()
        for row_id, norm_toks in rows:
            conn.execute(
                "INSERT INTO passages_fts(passages_fts, rowid, norm_tokens) VALUES('delete', ?, ?)",
                (row_id, norm_toks),
            )
        conn.execute("DELETE FROM passages WHERE abs_path = ?", (abs_str,))
        conn.execute("DELETE FROM file_index_meta WHERE abs_path = ?", (abs_str,))

    def index_all(self) -> int:
        """Index all eligible non-sensitive, non-private Markdown files across configured roots."""
        files = self._discover_markdown_files()
        prepared: list[tuple[Path, str, str, str, int, int]] = []
        for abs_path, rel_path in files:
            sha = _file_sha256(abs_path)
            if sha is None:
                continue
            try:
                st = abs_path.stat()
                raw = abs_path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            if is_private_or_untrusted_note(raw):
                continue
            prepared.append((abs_path, rel_path, sha, raw, st.st_mtime_ns, st.st_size))

        conn = self._connect()
        indexed_chunks = 0
        try:
            with write_transaction(conn):
                conn.execute("DELETE FROM passages")
                conn.execute("DELETE FROM passages_fts")
                conn.execute("DELETE FROM file_index_meta")
                for abs_path, rel_path, sha, raw, mtime_ns, size in prepared:
                    indexed_chunks += self._insert_file_passages(
                        conn, abs_path, rel_path, sha, raw, mtime_ns, size
                    )
        finally:
            conn.close()
        return indexed_chunks

    def ensure_fresh_index(self) -> tuple[int, int]:
        """Incrementally sync only new, modified, or removed Markdown files (V3.21).

        Returns `(files_reindexed, files_removed)`. Warm no-op performs zero SQLite writes.
        """
        files = self._discover_markdown_files()
        current_map: dict[str, tuple[Path, str]] = {str(p): (p, rel) for p, rel in files}
        existing_meta: dict[str, tuple[int, int, str]] = {}
        if self._db_path.is_file():
            ro_conn = self._connect_ro()
            try:
                meta_rows = ro_conn.execute(
                    "SELECT abs_path, mtime_ns, size, source_sha256 FROM file_index_meta"
                ).fetchall()
                existing_meta = {
                    str(r[0]): (int(r[1]), int(r[2]), str(r[3])) for r in meta_rows
                }
            finally:
                ro_conn.close()

        to_remove = [p for p in existing_meta if p not in current_map]
        to_reindex: list[tuple[Path, str, int, int, str, str | None]] = []
        for abs_str, (abs_path, rel_path) in current_map.items():
            try:
                st = abs_path.stat()
            except OSError:
                continue
            prev = existing_meta.get(abs_str)
            if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                continue
            sha = _file_sha256(abs_path)
            if sha is None:
                continue
            if prev is not None and prev[2] == sha:
                continue
            try:
                raw: str | None = abs_path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                raw = None
            to_reindex.append((abs_path, rel_path, st.st_mtime_ns, st.st_size, sha, raw))

        if not to_remove and not to_reindex:
            return (0, 0)

        conn = self._connect()
        try:
            with write_transaction(conn):
                for abs_str in to_remove:
                    self._delete_file_passages(conn, abs_str)
                reindexed_count = 0
                for abs_path, rel_path, mtime_ns, size, sha, raw in to_reindex:
                    self._delete_file_passages(conn, str(abs_path))
                    if raw is None or is_private_or_untrusted_note(raw):
                        continue
                    self._insert_file_passages(conn, abs_path, rel_path, sha, raw, mtime_ns, size)
                    reindexed_count += 1
            return (reindexed_count, len(to_remove))
        finally:
            conn.close()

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
            present = 1 if df > 0 else 0
            return (present, idf + is_id * 1.5, len(t))

        ranked = sorted(unique, key=_idf_score, reverse=True)
        return ranked[:_RARE_IDF_TOP_K]

    def _execute_query(
        self,
        queries: Sequence[str],
        *,
        max_passages: int,
        token_budget: int,
        strip_fillers: bool,
        share: Literal["top", "balanced"],
        abstain_threshold: float,
    ) -> PassageRetrievalResult:
        raw_terms: list[str] = []
        for q in queries:
            raw_terms.extend(tokenize_bilingual(q, strip_fillers=strip_fillers))
        raw_terms = list(dict.fromkeys(raw_terms))
        if not raw_terms:
            return PassageRetrievalResult(
                passages=[],
                unmatched_terms=[],
                stale_excluded_count=0,
                skipped_reason="empty_query",
                estimated_tokens=0,
                coverage_ratio=0.0,
            )

        combined_len = sum(len(q) for q in queries)
        glossary_terms: list[str] = []
        if len(queries) == 1:
            glossary_groups = load_glossary(self._roots)
            glossary_terms = expand_terms_with_glossary(raw_terms, glossary_groups)

        if not self._db_path.is_file():
            return PassageRetrievalResult(
                passages=[],
                unmatched_terms=raw_terms[:24],
                stale_excluded_count=0,
                skipped_reason=None,
                estimated_tokens=0,
                coverage_ratio=0.0,
            )

        conn = self._connect_ro()
        try:
            direct_terms = (
                self._reduce_long_prompt_terms(conn, raw_terms)
                if combined_len > _LONG_PROMPT_CHARS
                else raw_terms[:24]
            )
            search_terms = list(dict.fromkeys([*direct_terms, *glossary_terms]))
            fts_terms = [f'"{t}"' for t in search_terms if t]
            if not fts_terms:
                return PassageRetrievalResult(skipped_reason="empty_query", coverage_ratio=0.0)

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
                (fts_expr, max(24, max_passages * 5)),
            ).fetchall()

            # v3.26.0 single-identifier fallback when strict FTS yields no match
            if not rows and len(direct_terms) <= 2:
                needle = direct_terms[0]
                all_rows = conn.execute(
                    """
                    SELECT abs_path, source_path, heading, start_line, end_line,
                           text, norm_tokens, source_sha256
                    FROM passages
                    LIMIT 400
                    """
                ).fetchall()
                fallback_rows = []
                for abs_s, src_p, head, sl, el, body_t, ntoks, isha in all_rows:
                    haystack = normalize_bilingual_text(f"{src_p} {head} {body_t}")
                    if needle in haystack or needle in str(ntoks).split():
                        fallback_rows.append((abs_s, src_p, head, sl, el, body_t, ntoks, isha, -0.5))
                rows = fallback_rows[: max(12, max_passages * 3)]
        finally:
            conn.close()

        stale_excluded = 0
        direct_set = set(direct_terms)
        candidates: list[tuple[int, str, str, int, int, str, str, float, set[str]]] = []
        seen_keys: set[tuple[str, int, int]] = set()
        sha_cache: dict[str, str | None] = {}

        for abs_str, src_path, heading, sline, eline, body, norm_toks, idx_sha, rank in rows:
            dedup_key = (str(abs_str), int(sline), int(eline))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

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
            tok_set.update(tokenize_bilingual(Path(str(src_path)).stem))
            tok_set.update(tokenize_bilingual(str(heading)))
            overlap = [t for t in search_terms if t in tok_set]
            if not overlap:
                body_norm = normalize_bilingual_text(str(body))
                if not any(t in body_norm for t in direct_terms):
                    continue
                tok_set.update(t for t in direct_terms if t in body_norm)
            has_direct = 1 if (direct_set & tok_set) else 0
            candidates.append(
                (
                    has_direct,
                    str(src_path),
                    str(heading),
                    int(sline),
                    int(eline),
                    str(body),
                    str(idx_sha),
                    round(-float(rank), 4),
                    tok_set,
                )
            )

        # Direct matches always sort ahead of glossary-only expansions (v3.25.0 guarantee).
        candidates.sort(key=lambda item: (item[0], item[7]), reverse=True)

        hits: list[PassageHit] = []
        matched_term_set: set[str] = set()
        used_tokens = 0
        target_slots = max(1, min(max_passages, len(candidates)))
        per_hit_cap = max(120, token_budget // target_slots) if share == "balanced" else token_budget

        for _direct_flag, src_path, heading, sline, eline, body, idx_sha, score, tok_set in candidates:
            if len(hits) >= max_passages:
                break
            rendered_body = (
                _trim_passage_around_matches(body, search_terms, per_hit_cap)
                if share == "balanced"
                else body
            )
            cost = estimate_tokens(rendered_body)
            if hits and used_tokens + cost > token_budget:
                continue
            matched_term_set.update(t for t in direct_terms if t in tok_set)
            hits.append(
                PassageHit(
                    source_path=src_path,
                    heading=heading,
                    start_line=sline,
                    end_line=eline,
                    text=rendered_body,
                    source_sha256=idx_sha,
                    score=score,
                )
            )
            used_tokens += cost

        unmatched = [t for t in direct_terms if t not in matched_term_set]
        coverage_ratio = (
            round((len(direct_terms) - len(unmatched)) / len(direct_terms), 4)
            if direct_terms
            else 1.0
        )

        if hits and abstain_threshold > 0.0 and coverage_ratio < abstain_threshold:
            return PassageRetrievalResult(
                passages=[],
                unmatched_terms=unmatched,
                stale_excluded_count=stale_excluded,
                skipped_reason="low_coverage",
                estimated_tokens=0,
                coverage_ratio=coverage_ratio,
            )

        return PassageRetrievalResult(
            passages=hits,
            unmatched_terms=unmatched,
            stale_excluded_count=stale_excluded,
            skipped_reason=None,
            estimated_tokens=used_tokens,
            coverage_ratio=coverage_ratio,
        )

    def retrieve(
        self,
        query: str,
        *,
        max_passages: int = 5,
        token_budget: int = 1_200,
        auto_reindex_stale: bool = False,
        strip_fillers: bool = True,
        share: Literal["top", "balanced"] = "top",
        also_queries: Sequence[str] = (),
        abstain_coverage: float | None = None,
    ) -> PassageRetrievalResult:
        """Retrieve fresh heading-aware passages matching `query` (+ optional `also_queries`)."""
        all_queries = [q for q in (query, *also_queries) if q and q.strip()]
        if not all_queries or (not also_queries and is_ack_message(query)):
            return PassageRetrievalResult(
                passages=[],
                unmatched_terms=[],
                stale_excluded_count=0,
                skipped_reason="ack_message" if query.strip() else "empty_query",
                estimated_tokens=0,
                coverage_ratio=0.0,
            )

        abstain_threshold = _resolve_abstain_threshold(abstain_coverage)
        if auto_reindex_stale and self.passage_count() == 0:
            self.ensure_fresh_index()

        result = self._execute_query(
            all_queries,
            max_passages=max_passages,
            token_budget=token_budget,
            strip_fillers=strip_fillers,
            share=share,
            abstain_threshold=abstain_threshold,
        )
        if auto_reindex_stale and result.stale_excluded_count > 0:
            self.ensure_fresh_index()
            result = self._execute_query(
                all_queries,
                max_passages=max_passages,
                token_budget=token_budget,
                strip_fillers=strip_fillers,
                share=share,
                abstain_threshold=abstain_threshold,
            )
        return result
