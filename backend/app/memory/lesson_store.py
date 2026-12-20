"""Vault-bound SQLite LessonStore, CoReMem AST anchors, Dead-Weight tracker & profiles (V8-P2)."""

from __future__ import annotations

import ast
import contextlib
import fnmatch
import hashlib
import json
import re
import sqlite3
import sys
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal

from pydantic import ConfigDict, Field, ValidationError

from app.core.errors import GladronError, ValidationFailure
from app.core.ids import sha256_hex, to_iso_z
from app.core.redactor import get_redactor
from app.core.sqlite_wal import connect_readonly, connect_wal, write_transaction
from app.core.types import FrozenModel
from app.memory.brain_store import BrainStore

__all__ = [
    "BRAIN_PROFILE_FILE",
    "LESSON_DB_NAME",
    "AstAnchor",
    "BrainProfile",
    "BrainProfileConfig",
    "DeadWeightItem",
    "LessonRecord",
    "LessonStatus",
    "LessonStore",
    "LessonUsageSummary",
    "SecretInLessonError",
    "UsageEventKind",
    "VaultMismatchError",
    "compute_symbol_sha256",
    "confirmation_code",
    "load_brain_profile",
    "profile_config_for",
    "save_brain_profile",
]

LESSON_DB_NAME: Final[str] = "brain_v8.sqlite3"
BRAIN_PROFILE_FILE: Final[str] = "brain_profile.json"

LessonStatus = Literal["candidate", "confirmed", "dormant", "discarded"]
UsageEventKind = Literal["injected", "cited", "ok", "wrong", "stale"]
BrainProfile = Literal["normal", "economical", "manual"]

_SECRET_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:api_key|secret_key|password|token)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}"),
)


class VaultMismatchError(GladronError):
    """Raised when a LessonStore SQLite DB is opened against a different canonical repo_root."""

    code = "VAULT_MISMATCH"


class SecretInLessonError(GladronError):
    """Raised fail-closed when a candidate lesson contains a high-confidence secret."""

    code = "SECRET_IN_LESSON"


class AstAnchor(FrozenModel):
    """CoReMem AST anchor tying a lesson to a specific file symbol & body hash."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_rel: str
    symbol_name: str
    symbol_sha256: str


class LessonRecord(FrozenModel):
    """Persisted Brain lesson with 3-session confirmation gate and CoReMem anchors."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    slug: str
    text: str
    scope_globs: list[str] = Field(default_factory=list)
    ast_anchors: list[AstAnchor] = Field(default_factory=list)
    status: LessonStatus = "candidate"
    distinct_sessions_seen: list[str] = Field(default_factory=list)
    source_sha256: str = ""
    anchor_stale: bool = False
    created_at: str = ""
    updated_at: str = ""


class DeadWeightItem(FrozenModel):
    """Brain item injected repeatedly with zero helpful citations or ok verdicts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_id: str
    injections: int = Field(ge=0)
    citations: int = Field(ge=0)
    ok_verdicts: int = Field(ge=0)


class LessonUsageSummary(FrozenModel):
    """Aggregate usage telemetry over `note_usage` within a rolling window (V3.18/V3.22)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    injected: int = Field(default=0, ge=0)
    cited: int = Field(default=0, ge=0)
    ok: int = Field(default=0, ge=0)
    wrong: int = Field(default=0, ge=0)
    stale: int = Field(default=0, ge=0)
    dead_weight: int = Field(default=0, ge=0)


def confirmation_code(record: LessonRecord) -> str:
    """Return deterministic 8-char content-bound confirmation code for a lesson (V3.21)."""
    return sha256_hex(f"{record.id}|{record.slug}|{record.text}")[:8]


class BrainProfileConfig(FrozenModel):
    """Resolved operating limits for `normal` / `economical` / `manual` Brain profiles."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: BrainProfile = "normal"
    passage_budget_tokens: int = Field(default=1_200, ge=0)
    max_passages: int = Field(default=5, ge=0)
    auto_checkpoint: bool = True
    dead_weight_demotion: bool = True
    strict_ack_gate: bool = True


def profile_config_for(profile: BrainProfile) -> BrainProfileConfig:
    """Return canonical BrainProfileConfig for a BrainProfile name."""
    if profile == "economical":
        return BrainProfileConfig(
            profile="economical",
            passage_budget_tokens=500,
            max_passages=2,
            auto_checkpoint=True,
            dead_weight_demotion=True,
            strict_ack_gate=True,
        )
    if profile == "manual":
        return BrainProfileConfig(
            profile="manual",
            passage_budget_tokens=0,
            max_passages=0,
            auto_checkpoint=False,
            dead_weight_demotion=False,
            strict_ack_gate=True,
        )
    return BrainProfileConfig(
        profile="normal",
        passage_budget_tokens=1_200,
        max_passages=5,
        auto_checkpoint=True,
        dead_weight_demotion=True,
        strict_ack_gate=True,
    )


def load_brain_profile(brain: BrainStore) -> BrainProfileConfig:
    """Load persisted Brain operating profile from `<brain.root>/brain_profile.json`."""
    path = brain.root / BRAIN_PROFILE_FILE
    if not path.is_file():
        return profile_config_for("normal")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return BrainProfileConfig.model_validate(raw)
    except (OSError, json.JSONDecodeError, ValidationError):
        return profile_config_for("normal")


def save_brain_profile(brain: BrainStore, profile: BrainProfile) -> BrainProfileConfig:
    """Atomically save Brain operating profile to `<brain.root>/brain_profile.json`."""
    cfg = profile_config_for(profile)
    path = brain.root / BRAIN_PROFILE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.tmp.{uuid.uuid4().hex}"
    tmp.write_text(
        json.dumps(cfg.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    tmp.replace(path)
    return cfg


def compute_symbol_sha256(file_path: Path, symbol_name: str) -> str | None:
    """Compute SHA-256 of a Python AST function/class definition by name, or None if absent."""
    if not file_path.is_file():
        return None
    try:
        src = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return None

    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == symbol_name
        ):
            dumped = ast.dump(node, include_attributes=False)
            return hashlib.sha256(dumped.encode("utf-8")).hexdigest()[:16]
    return None


def _contains_high_confidence_secret(text: str) -> bool:
    for pat in _SECRET_PATTERNS:
        if pat.search(text):
            return True
    redactor = get_redactor()
    if redactor.has_high_confidence_secret(text):
        return True
    redacted = redactor.redact(text)
    return redacted != text and "[REDACTED" in redacted


@contextlib.contextmanager
def _advisory_lock(lock_path: Path) -> Iterator[None]:
    """Cross-process Windows `msvcrt.locking` advisory lock around SQLite writes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    locked = False
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            if fh.tell() == 0 and lock_path.stat().st_size == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            locked = True
        yield
    finally:
        if locked and sys.platform == "win32":
            import msvcrt

            with contextlib.suppress(OSError):
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        fh.close()


class LessonStore:
    """Vault-bound SQLite store for Brain lessons, CoReMem anchors, and dead-weight usage."""

    def __init__(self, brain_root: Path, repo_root: Path, *, db_dir: Path | None = None) -> None:
        self._brain_root = brain_root.resolve()
        self._repo_root = repo_root.resolve()
        self._db_dir = db_dir.resolve() if db_dir is not None else self._brain_root
        self._db_path = self._db_dir / LESSON_DB_NAME
        self._lock_path = self._db_dir / ".locks" / "brain_v8.lock"
        self._db_dir.mkdir(parents=True, exist_ok=True)
        self._init_and_bind_vault()

    def sync_lessons_markdown(self, target_path: Path | None = None) -> Path:
        """Mirror confirmed and candidate lessons to portable, secret-free Markdown for all tools."""
        out_path = target_path if target_path is not None else (self._brain_root / "knowledge" / "Lessons.md")
        confirmed = self.list_lessons(status="confirmed")
        candidates = self.list_lessons(status="candidate")

        lines: list[str] = [
            "# Confirmed & Active Engineering Lessons",
            "",
            "Portable cross-tool memory mirror. Zero PII, zero local paths, zero secrets.",
            "",
            "## Confirmed Lessons",
            "",
        ]
        if confirmed:
            for rec in sorted(confirmed, key=lambda r: r.slug):
                scope = f" _(scope: {', '.join(rec.scope_globs)})_" if rec.scope_globs else ""
                lines.append(f"- **`{rec.slug}`**: {rec.text}{scope}")
        else:
            lines.append("_No confirmed lessons yet._")

        lines.extend(["", "## Candidate Lessons (awaiting 3-session confirmation)", ""])
        if candidates:
            for rec in sorted(candidates, key=lambda r: r.slug):
                seen = len(rec.distinct_sessions_seen)
                scope = f" _(scope: {', '.join(rec.scope_globs)})_" if rec.scope_globs else ""
                lines.append(f"- **`{rec.slug}`** ({seen}/3): {rec.text}{scope}")
        else:
            lines.append("_No candidate lessons yet._")

        rendered = "\n".join(lines).rstrip() + "\n"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.is_file():
            with contextlib.suppress(OSError):
                if out_path.read_text(encoding="utf-8") == rendered:
                    return out_path
        tmp = out_path.parent / f".{out_path.name}.tmp.{uuid.uuid4().hex}"
        tmp.write_text(rendered, encoding="utf-8", newline="\n")
        tmp.replace(out_path)
        return out_path

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        return connect_wal(self._db_path)

    def _connect_ro(self) -> sqlite3.Connection:
        return connect_readonly(self._db_path)

    def _canonical_repo_str(self) -> str:
        return str(self._repo_root).lower() if sys.platform == "win32" else str(self._repo_root)

    def _init_and_bind_vault(self) -> None:
        canonical = self._canonical_repo_str()
        with _advisory_lock(self._lock_path):
            conn = self._connect()
            try:
                with write_transaction(conn):
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS vault_meta (
                            key TEXT PRIMARY KEY,
                            value TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS lessons (
                            id TEXT PRIMARY KEY,
                            slug TEXT NOT NULL UNIQUE,
                            text TEXT NOT NULL,
                            scope_globs TEXT NOT NULL,
                            ast_anchors_json TEXT NOT NULL,
                            status TEXT NOT NULL,
                            distinct_sessions_seen TEXT NOT NULL,
                            source_sha256 TEXT NOT NULL,
                            anchor_stale INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS note_usage (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            item_id TEXT NOT NULL,
                            event TEXT NOT NULL,
                            detail TEXT NOT NULL DEFAULT '',
                            ts_utc TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_note_usage_item_ts ON note_usage(item_id, ts_utc)"
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS audit_events (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            event_type TEXT NOT NULL,
                            item_id TEXT NOT NULL,
                            payload_json TEXT NOT NULL,
                            ts_utc TEXT NOT NULL
                        )
                        """
                    )
                    row = conn.execute("SELECT value FROM vault_meta WHERE key = 'repo_root'").fetchone()
                    if row is None:
                        conn.execute(
                            "INSERT INTO vault_meta(key, value) VALUES ('repo_root', ?)",
                            (canonical,),
                        )
                    else:
                        bound = str(row[0])
                        if bound != canonical:
                            raise VaultMismatchError(
                                f"LessonStore at {self._db_path} is bound to {bound!r}, "
                                f"refusing open for {canonical!r}."
                            )
            finally:
                conn.close()

    @staticmethod
    def _parse_status(raw: str) -> LessonStatus:
        if raw == "confirmed":
            return "confirmed"
        if raw == "dormant":
            return "dormant"
        if raw == "discarded":
            return "discarded"
        return "candidate"

    def _row_to_lesson(self, row: tuple[object, ...]) -> LessonRecord:
        anchors_raw = json.loads(str(row[4])) if row[4] else []
        anchors = [AstAnchor.model_validate(a) for a in anchors_raw if isinstance(a, dict)]
        globs_raw = json.loads(str(row[3])) if row[3] else []
        sessions_raw = json.loads(str(row[6])) if row[6] else []
        status = self._parse_status(str(row[5]))
        return LessonRecord(
            id=str(row[0]),
            slug=str(row[1]),
            text=str(row[2]),
            scope_globs=[str(g) for g in globs_raw],
            ast_anchors=anchors,
            status=status,
            distinct_sessions_seen=[str(s) for s in sessions_raw],
            source_sha256=str(row[7]),
            anchor_stale=bool(row[8]),
            created_at=str(row[9]),
            updated_at=str(row[10]),
        )

    def stage_candidate(
        self,
        *,
        slug: str,
        text: str,
        session_id: str,
        scope_globs: Sequence[str] = (),
        ast_anchors: Sequence[AstAnchor] = (),
    ) -> LessonRecord:
        """Stage a lesson candidate fail-closed on secrets; auto-confirm after >=3 distinct sessions."""
        if "\x00" in text or "\x00" in slug:
            raise ValidationFailure("NUL bytes are forbidden in lesson candidates")
        if _contains_high_confidence_secret(text):
            raise SecretInLessonError(
                "Refusing to stage lesson candidate containing high-confidence secret pattern."
            )

        clean_slug = re.sub(r"[^a-z0-9_-]+", "-", slug.strip().lower()).strip("-") or sha256_hex(text)[:12]
        now = to_iso_z(datetime.now(UTC))
        src_sha = sha256_hex(text)[:16]

        with _advisory_lock(self._lock_path):
            conn = self._connect()
            try:
                with write_transaction(conn):
                    existing = conn.execute(
                        """
                        SELECT id, slug, text, scope_globs, ast_anchors_json, status,
                               distinct_sessions_seen, source_sha256, anchor_stale, created_at, updated_at
                        FROM lessons WHERE slug = ?
                        """,
                        (clean_slug,),
                    ).fetchone()

                    if existing is None:
                        lesson_id = f"les_{uuid.uuid4().hex[:12]}"
                        sessions = [session_id] if session_id else []
                        status: LessonStatus = "confirmed" if len(set(sessions)) >= 3 else "candidate"
                        conn.execute(
                            """
                            INSERT INTO lessons
                                (id, slug, text, scope_globs, ast_anchors_json, status,
                                 distinct_sessions_seen, source_sha256, anchor_stale, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                            """,
                            (
                                lesson_id,
                                clean_slug,
                                text.strip(),
                                json.dumps(list(scope_globs)),
                                json.dumps([a.model_dump(mode="json") for a in ast_anchors]),
                                status,
                                json.dumps(sessions),
                                src_sha,
                                now,
                                now,
                            ),
                        )
                        conn.execute(
                            "INSERT INTO audit_events(event_type, item_id, payload_json, ts_utc) "
                            "VALUES (?, ?, ?, ?)",
                            (
                                "lesson_staged",
                                lesson_id,
                                json.dumps({"slug": clean_slug, "status": status}),
                                now,
                            ),
                        )
                    else:
                        lesson_id = str(existing[0])
                        prev_sessions = list(json.loads(str(existing[6])))
                        if session_id and session_id not in prev_sessions:
                            prev_sessions.append(session_id)
                        prev_status = self._parse_status(str(existing[5]))
                        new_status: LessonStatus = (
                            "confirmed"
                            if (prev_status == "candidate" and len(set(prev_sessions)) >= 3)
                            else prev_status
                        )
                        conn.execute(
                            """
                            UPDATE lessons
                            SET text = ?, scope_globs = ?, ast_anchors_json = ?, status = ?,
                                distinct_sessions_seen = ?, source_sha256 = ?,
                                anchor_stale = 0, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                text.strip(),
                                json.dumps(list(scope_globs)) if scope_globs else str(existing[3]),
                                (
                                    json.dumps([a.model_dump(mode="json") for a in ast_anchors])
                                    if ast_anchors
                                    else str(existing[4])
                                ),
                                new_status,
                                json.dumps(prev_sessions),
                                src_sha,
                                now,
                                lesson_id,
                            ),
                        )
                        if new_status != prev_status:
                            conn.execute(
                                "INSERT INTO audit_events(event_type, item_id, payload_json, ts_utc) "
                                "VALUES (?, ?, ?, ?)",
                                (
                                    "lesson_promoted",
                                    lesson_id,
                                    json.dumps(
                                        {
                                            "from": prev_status,
                                            "to": new_status,
                                            "sessions": len(prev_sessions),
                                        }
                                    ),
                                    now,
                                ),
                            )

                    row = conn.execute(
                        """
                        SELECT id, slug, text, scope_globs, ast_anchors_json, status,
                               distinct_sessions_seen, source_sha256, anchor_stale, created_at, updated_at
                        FROM lessons WHERE id = ?
                        """,
                        (lesson_id,),
                    ).fetchone()
                if row is None:
                    raise GladronError(f"Failed to reload staged lesson {lesson_id}")
                return self._row_to_lesson(row)
            finally:
                conn.close()

    def approve_lesson(self, slug_or_id: str) -> LessonRecord | None:
        """Explicitly confirm a candidate lesson by slug or ID."""
        now = to_iso_z(datetime.now(UTC))
        with _advisory_lock(self._lock_path):
            conn = self._connect()
            try:
                with write_transaction(conn):
                    row = conn.execute(
                        "SELECT id FROM lessons WHERE id = ? OR slug = ?",
                        (slug_or_id, slug_or_id),
                    ).fetchone()
                    if row is None:
                        return None
                    lid = str(row[0])
                    conn.execute(
                        "UPDATE lessons SET status = 'confirmed', anchor_stale = 0, "
                        "updated_at = ? WHERE id = ?",
                        (now, lid),
                    )
                    conn.execute(
                        "INSERT INTO audit_events(event_type, item_id, payload_json, ts_utc) "
                        "VALUES (?, ?, ?, ?)",
                        ("lesson_approved", lid, json.dumps({"status": "confirmed"}), now),
                    )
                    full = conn.execute(
                        """
                        SELECT id, slug, text, scope_globs, ast_anchors_json, status,
                               distinct_sessions_seen, source_sha256, anchor_stale, created_at, updated_at
                        FROM lessons WHERE id = ?
                        """,
                        (lid,),
                    ).fetchone()
                return self._row_to_lesson(full) if full is not None else None
            finally:
                conn.close()

    def list_lessons(self, *, status: LessonStatus | None = None) -> list[LessonRecord]:
        """List stored lessons optionally filtered by status."""
        if not self._db_path.is_file():
            return []
        conn = self._connect_ro()
        try:
            if status is not None:
                rows = conn.execute(
                    """
                    SELECT id, slug, text, scope_globs, ast_anchors_json, status,
                           distinct_sessions_seen, source_sha256, anchor_stale, created_at, updated_at
                    FROM lessons WHERE status = ? ORDER BY updated_at DESC
                    """,
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, slug, text, scope_globs, ast_anchors_json, status,
                           distinct_sessions_seen, source_sha256, anchor_stale, created_at, updated_at
                    FROM lessons ORDER BY updated_at DESC
                    """
                ).fetchall()
            return [self._row_to_lesson(r) for r in rows]
        finally:
            conn.close()

    def verify_ast_anchors(self) -> list[str]:
        """Verify CoReMem AST anchors for confirmed lessons; mark stale ones and return their IDs."""
        confirmed = self.list_lessons(status="confirmed")
        stale_ids: list[str] = []
        now = to_iso_z(datetime.now(UTC))

        for lesson in confirmed:
            if not lesson.ast_anchors:
                continue
            broken = False
            for anchor in lesson.ast_anchors:
                fpath = self._repo_root / anchor.file_rel
                cur_sha = compute_symbol_sha256(fpath, anchor.symbol_name)
                if cur_sha is None or (anchor.symbol_sha256 and cur_sha != anchor.symbol_sha256):
                    broken = True
                    break
            if broken:
                stale_ids.append(lesson.id)

        if stale_ids:
            with _advisory_lock(self._lock_path):
                conn = self._connect()
                try:
                    with write_transaction(conn):
                        for lid in stale_ids:
                            conn.execute(
                                "UPDATE lessons SET anchor_stale = 1, updated_at = ? WHERE id = ?",
                                (now, lid),
                            )
                            conn.execute(
                                "INSERT INTO audit_events(event_type, item_id, payload_json, ts_utc) "
                                "VALUES (?, ?, ?, ?)",
                                ("stale_anchor", lid, json.dumps({"anchor_stale": True}), now),
                            )
                finally:
                    conn.close()
        return stale_ids

    def reject_lesson(self, slug_or_id: str, *, reason: str = "") -> LessonRecord | None:
        """Explicitly discard a lesson candidate by slug or ID with audit trail (V3.21)."""
        now = to_iso_z(datetime.now(UTC))
        with _advisory_lock(self._lock_path):
            conn = self._connect()
            try:
                with write_transaction(conn):
                    row = conn.execute(
                        "SELECT id FROM lessons WHERE id = ? OR slug = ?",
                        (slug_or_id, slug_or_id),
                    ).fetchone()
                    if row is None:
                        return None
                    lid = str(row[0])
                    conn.execute(
                        "UPDATE lessons SET status = 'discarded', updated_at = ? WHERE id = ?",
                        (now, lid),
                    )
                    conn.execute(
                        "INSERT INTO audit_events(event_type, item_id, payload_json, ts_utc) "
                        "VALUES (?, ?, ?, ?)",
                        ("lesson_rejected", lid, json.dumps({"reason": reason[:200]}), now),
                    )
                    full = conn.execute(
                        """
                        SELECT id, slug, text, scope_globs, ast_anchors_json, status,
                               distinct_sessions_seen, source_sha256, anchor_stale, created_at, updated_at
                        FROM lessons WHERE id = ?
                        """,
                        (lid,),
                    ).fetchone()
                return self._row_to_lesson(full) if full is not None else None
            finally:
                conn.close()

    def get_injectable_lessons(
        self,
        *,
        target_files: Sequence[str] | None = None,
    ) -> list[LessonRecord]:
        """Return confirmed lessons whose CoReMem AST anchors are valid (optionally glob-filtered)."""
        self.verify_ast_anchors()
        confirmed = [lesson for lesson in self.list_lessons(status="confirmed") if not lesson.anchor_stale]
        if not target_files:
            return confirmed
        norm_targets = [f.replace("\\", "/").lstrip("./") for f in target_files if f.strip()]
        if not norm_targets:
            return confirmed
        matched: list[LessonRecord] = []
        for lesson in confirmed:
            if not lesson.scope_globs:
                matched.append(lesson)
                continue
            if any(
                fnmatch.fnmatch(t, g) or fnmatch.fnmatch(t, g.replace("**/", "*"))
                for t in norm_targets
                for g in lesson.scope_globs
            ):
                matched.append(lesson)
        return matched

    def usage_summary(self, *, window_days: int = 30) -> LessonUsageSummary:
        """Aggregate note/lesson usage counts and dead-weight count within `window_days` (V3.18/V3.22)."""
        cutoff = to_iso_z(datetime.now(UTC) - timedelta(days=max(1, window_days)))
        if not self._db_path.is_file():
            return LessonUsageSummary()
        conn = self._connect_ro()
        try:
            rows = conn.execute(
                """
                SELECT event, COUNT(*)
                FROM note_usage
                WHERE ts_utc >= ?
                GROUP BY event
                """,
                (cutoff,),
            ).fetchall()
            counts = {str(r[0]): int(r[1]) for r in rows}
        finally:
            conn.close()
        dead = self.find_dead_weight(window_days=window_days)
        return LessonUsageSummary(
            injected=counts.get("injected", 0),
            cited=counts.get("cited", 0),
            ok=counts.get("ok", 0),
            wrong=counts.get("wrong", 0),
            stale=counts.get("stale", 0),
            dead_weight=len(dead),
        )

    def record_cited_passages(
        self,
        assistant_text: str,
        injected_items: Sequence[tuple[str, str, str]],
    ) -> list[str]:
        """Deterministically detect which injected passages/lessons were cited in `assistant_text`."""
        if not assistant_text.strip() or not injected_items:
            return []
        from app.memory.passage_retriever import normalize_bilingual_text, tokenize_bilingual

        reply_norm = normalize_bilingual_text(assistant_text)
        reply_tokens = set(tokenize_bilingual(assistant_text))
        cited_ids: list[str] = []
        for item_id, label, body_text in injected_items:
            id_norm = normalize_bilingual_text(item_id)
            label_norm = normalize_bilingual_text(label)
            stem_norm = (
                normalize_bilingual_text(Path(item_id).stem)
                if "/" in item_id or "." in item_id
                else ""
            )
            direct_hit = (
                (len(id_norm) >= 4 and id_norm in reply_norm)
                or (len(stem_norm) >= 4 and stem_norm in reply_norm)
                or (len(label_norm) >= 5 and label_norm in reply_norm)
            )
            overlap_hit = False
            if not direct_hit and body_text:
                body_tokens = {t for t in tokenize_bilingual(body_text) if len(t) >= 5}
                overlap_hit = len(body_tokens & reply_tokens) >= 3
            if direct_hit or overlap_hit:
                self.record_usage(item_id, "cited", detail=label[:120])
                cited_ids.append(item_id)
        return cited_ids

    def record_usage(
        self,
        item_id: str,
        event: UsageEventKind,
        *,
        detail: str = "",
    ) -> None:
        """Record note/lesson usage + audit event in one BEGIN IMMEDIATE transaction."""
        now = to_iso_z(datetime.now(UTC))
        with _advisory_lock(self._lock_path):
            conn = self._connect()
            try:
                with write_transaction(conn):
                    conn.execute(
                        "INSERT INTO note_usage(item_id, event, detail, ts_utc) VALUES (?, ?, ?, ?)",
                        (item_id, event, detail[:200], now),
                    )
                    conn.execute(
                        "INSERT INTO audit_events(event_type, item_id, payload_json, ts_utc) "
                        "VALUES (?, ?, ?, ?)",
                        (f"usage_{event}", item_id, json.dumps({"detail": detail[:200]}), now),
                    )
            finally:
                conn.close()

    def find_dead_weight(
        self,
        *,
        window_days: int = 30,
        min_injections: int = 10,
    ) -> list[DeadWeightItem]:
        """Return items injected >= min_injections times in window_days with 0 cited/ok verdicts."""
        if not self._db_path.is_file():
            return []
        cutoff = to_iso_z(datetime.now(UTC) - timedelta(days=window_days))
        conn = self._connect_ro()
        try:
            rows = conn.execute(
                """
                SELECT item_id,
                       SUM(CASE WHEN event = 'injected' THEN 1 ELSE 0 END) AS inj,
                       SUM(CASE WHEN event = 'cited' THEN 1 ELSE 0 END) AS cit,
                       SUM(CASE WHEN event = 'ok' THEN 1 ELSE 0 END) AS ok_cnt
                FROM note_usage
                WHERE ts_utc >= ?
                GROUP BY item_id
                HAVING inj >= ? AND cit = 0 AND ok_cnt = 0
                ORDER BY inj DESC
                """,
                (cutoff, min_injections),
            ).fetchall()
            return [
                DeadWeightItem(
                    item_id=str(r[0]),
                    injections=int(r[1]),
                    citations=int(r[2]),
                    ok_verdicts=int(r[3]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def demote_dead_weight(
        self,
        *,
        window_days: int = 30,
        min_injections: int = 10,
    ) -> list[str]:
        """Transition dead-weight confirmed lessons to `dormant` with immutable audit events."""
        dead = self.find_dead_weight(window_days=window_days, min_injections=min_injections)
        if not dead:
            return []
        demoted: list[str] = []
        now = to_iso_z(datetime.now(UTC))
        with _advisory_lock(self._lock_path):
            conn = self._connect()
            try:
                with write_transaction(conn):
                    for item in dead:
                        row = conn.execute(
                            "SELECT id FROM lessons WHERE (id = ? OR slug = ?) AND status = 'confirmed'",
                            (item.item_id, item.item_id),
                        ).fetchone()
                        if row is None:
                            continue
                        lid = str(row[0])
                        conn.execute(
                            "UPDATE lessons SET status = 'dormant', updated_at = ? WHERE id = ?",
                            (now, lid),
                        )
                        conn.execute(
                            "INSERT INTO audit_events(event_type, item_id, payload_json, ts_utc) "
                            "VALUES (?, ?, ?, ?)",
                            (
                                "dead_weight_demoted",
                                lid,
                                json.dumps({"injections": item.injections, "window_days": window_days}),
                                now,
                            ),
                        )
                        demoted.append(lid)
            finally:
                conn.close()
        return demoted
