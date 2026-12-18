"""Google AI Pro integrations: quota-backed Gemini catalog, free-quota rotation,
Gemini Embedding 2 semantic code search, Google Search Grounding, and asset generation.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Final

import httpx
from pydantic import ConfigDict, Field

from app.core.errors import ConfigError, GladronError
from app.core.types import FrozenModel

DEFAULT_GEMINI_API_BASE: Final[str] = "https://generativelanguage.googleapis.com/v1beta"

_EXCLUDED_GEMINI_MARKERS: Final[tuple[str, ...]] = (
    ":batch",
    ":free",
    "tts",
    "image",
    "transcribe",
    "robotics",
    "computer-use",
    "lyria",
    "deep-research",
    "embedding",
    "imagen",
    "veo",
    "banana",
    "omni",
    "live",
    "audio",
    "aqa",
)

_LEGACY_GEMINI_PREFIXES: Final[tuple[str, ...]] = (
    "gemini-1.",
    "gemini-2.0",
    "gemma-2",
    "gemma-3",
)

_QUOTA_BACKED_PREFIXES: Final[tuple[str, ...]] = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash",
    "gemma-4-31b",
    "gemma-4-26b",
)

FREE_GEMINI_ROTATION_ORDER: Final[tuple[str, ...]] = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemma-4-31b-it",
)

_SOURCE_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".rs",
        ".go",
        ".java",
        ".cs",
        ".cpp",
        ".c",
        ".h",
        ".html",
        ".css",
        ".md",
        ".sql",
        ".toml",
        ".yaml",
        ".yml",
        ".json",
    }
)

_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".gladron",
        ".gladron_brain",
        "graphify-out",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
    }
)

_SAFE_MODEL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


class QuotaGeminiModelInfo(FrozenModel):
    """Metadata for a verified quota-backed Google AI Studio Gemini text model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    label: str
    rpm: int
    tpm: str
    rpd: str
    tier: str


QUOTA_BACKED_GEMINI_CATALOG: Final[tuple[QuotaGeminiModelInfo, ...]] = (
    QuotaGeminiModelInfo(
        id="gemini-4-hydrogen",
        label="Gemini 4 Hydrogen",
        rpm=5,
        tpm="250K",
        rpd="20",
        tier="Primary Free",
    ),
    QuotaGeminiModelInfo(
        id="gemini-3.8-flash",
        label="Gemini 3.8 Flash",
        rpm=5,
        tpm="250K",
        rpd="20",
        tier="Fast Free",
    ),
    QuotaGeminiModelInfo(
        id="gemini-3.6-flash",
        label="Gemini 3.6 Flash",
        rpm=5,
        tpm="250K",
        rpd="20",
        tier="Fast Free",
    ),
    QuotaGeminiModelInfo(
        id="gemini-3.5-flash-lite",
        label="Gemini 3.5 Flash Lite",
        rpm=15,
        tpm="250K",
        rpd="500",
        tier="High-Volume Free",
    ),
    QuotaGeminiModelInfo(
        id="gemini-3.1-flash-lite",
        label="Gemini 3.1 Flash Lite",
        rpm=15,
        tpm="250K",
        rpd="500",
        tier="High-Volume Free",
    ),
    QuotaGeminiModelInfo(
        id="gemini-3-flash-preview",
        label="Gemini 3 Flash",
        rpm=5,
        tpm="250K",
        rpd="20",
        tier="Fast Free",
    ),
    QuotaGeminiModelInfo(
        id="gemma-4-31b-it",
        label="Gemma 4 31B",
        rpm=30,
        tpm="16K",
        rpd="14.4K",
        tier="Ultra-Volume Free",
    ),
    QuotaGeminiModelInfo(
        id="gemma-4-26b-a4b-it",
        label="Gemma 4 26B",
        rpm=30,
        tpm="16K",
        rpd="14.4K",
        tier="Ultra-Volume Free",
    ),
)


class SemanticSearchHit(FrozenModel):
    """Single semantically matched repository file ranked by cosine similarity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    score: float


class SemanticSearchResult(FrozenModel):
    """Result of Gemini Embedding semantic code search."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    indexed_files: int
    newly_embedded: int
    hits: list[SemanticSearchHit] = Field(default_factory=list)


def is_clean_gemini_text_model(model_id: str) -> bool:
    """Return True if `model_id` is a current text-generation Gemini/Gemma model (no media/batch/legacy)."""
    cleaned = model_id.strip().lower()
    if not cleaned:
        return False
    if any(marker in cleaned for marker in _EXCLUDED_GEMINI_MARKERS):
        return False
    return not any(cleaned.startswith(prefix) for prefix in _LEGACY_GEMINI_PREFIXES)


def is_quota_backed_gemini_text_model(model_id: str) -> bool:
    """Return True only for clean Gemini/Gemma text models with active free-tier quota."""
    if not is_clean_gemini_text_model(model_id):
        return False
    cleaned = model_id.strip().lower()
    return any(cleaned.startswith(prefix) for prefix in _QUOTA_BACKED_PREFIXES)


def _validate_model_id(model: str) -> str:
    cleaned = model.strip()
    if not _SAFE_MODEL_RE.fullmatch(cleaned):
        raise ConfigError(f"Invalid Gemini model ID: {model!r}")
    return cleaned


def _collect_index_candidates(repo_root: Path, max_files: int) -> list[tuple[str, str, str]]:
    """Collect up to max_files text source files for semantic embedding."""
    candidates: list[tuple[str, str, str]] = []
    if not repo_root.is_dir():
        return candidates
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        cur = Path(dirpath)
        for fname in sorted(filenames):
            fp = cur / fname
            if fp.suffix.lower() not in _SOURCE_EXTENSIONS:
                continue
            try:
                raw = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if not raw.strip():
                continue
            rel = fp.relative_to(repo_root).as_posix()
            sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
            candidates.append((rel, sha, f"FILE: {rel}\n{raw[:3_500]}"))
            if len(candidates) >= max_files:
                return candidates
    return candidates


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


class SemanticEmbeddingIndex:
    """SQLite-cached Gemini Embedding semantic code search index (zero redundant API calls)."""

    def __init__(
        self,
        db_path: Path,
        *,
        model: str = "gemini-embedding-001",
        base_url: str = DEFAULT_GEMINI_API_BASE,
    ) -> None:
        self._db_path = db_path
        self._model = _validate_model_id(model)
        self._base_url = base_url.rstrip("/")

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_embeddings (
                rel_path TEXT PRIMARY KEY,
                content_sha256 TEXT NOT NULL,
                model TEXT NOT NULL,
                vector_json TEXT NOT NULL
            )
            """
        )

    async def _embed_text(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str,
        text: str,
    ) -> list[float]:
        url = f"{self._base_url}/models/{self._model}:embedContent"
        payload: dict[str, object] = {
            "content": {"parts": [{"text": text[:6_000]}]},
        }
        resp = await client.post(
            url,
            headers={"x-goog-api-key": api_key.strip()},
            json=payload,
        )
        if resp.status_code >= 400:
            raise GladronError(f"Gemini embedding request failed (HTTP {resp.status_code}).")
        data = resp.json()
        emb = data.get("embedding") if isinstance(data, dict) else None
        vals = emb.get("values") if isinstance(emb, dict) else None
        if not isinstance(vals, list) or not vals:
            raise GladronError("Gemini embedding response missing vector values.")
        return [float(v) for v in vals]

    async def sync_and_search(
        self,
        *,
        repo_root: Path,
        query: str,
        api_key: str,
        top_k: int = 6,
        max_files: int = 60,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 30.0,
    ) -> SemanticSearchResult:
        """Index new/modified source files in SQLite and rank files by cosine similarity."""
        if not api_key.strip():
            raise ConfigError("Google Gemini API key is required for semantic embeddings.")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        candidates = _collect_index_candidates(repo_root, max_files)

        conn = sqlite3.connect(self._db_path)
        newly_embedded = 0
        vectors: dict[str, list[float]] = {}
        try:
            self._ensure_schema(conn)
            cached: dict[str, tuple[str, str, str]] = {
                row[0]: (row[1], row[2], row[3])
                for row in conn.execute(
                    "SELECT rel_path, content_sha256, model, vector_json FROM file_embeddings"
                ).fetchall()
            }
            async with httpx.AsyncClient(transport=transport, timeout=timeout_s) as client:
                for rel, sha, snippet in candidates:
                    prev = cached.get(rel)
                    if prev is not None and prev[0] == sha and prev[1] == self._model:
                        vectors[rel] = [float(x) for x in json.loads(prev[2])]
                        continue
                    vec = await self._embed_text(client, api_key=api_key, text=snippet)
                    vectors[rel] = vec
                    conn.execute(
                        """
                        INSERT INTO file_embeddings (rel_path, content_sha256, model, vector_json)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(rel_path) DO UPDATE SET
                            content_sha256 = excluded.content_sha256,
                            model = excluded.model,
                            vector_json = excluded.vector_json
                        """,
                        (rel, sha, self._model, json.dumps(vec)),
                    )
                    newly_embedded += 1
                conn.commit()
                query_vec = await self._embed_text(client, api_key=api_key, text=query.strip())
        finally:
            conn.close()

        scored = [
            SemanticSearchHit(path=rel, score=round(_cosine_similarity(query_vec, vec), 4))
            for rel, vec in vectors.items()
        ]
        scored.sort(key=lambda h: h.score, reverse=True)
        return SemanticSearchResult(
            model=self._model,
            indexed_files=len(vectors),
            newly_embedded=newly_embedded,
            hits=scored[: max(1, top_k)],
        )
