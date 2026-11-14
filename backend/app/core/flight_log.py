"""Continuous full-lifecycle flight recorder service and session diagnostics."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import uuid
import weakref
from collections import Counter, deque
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import IO, Final, Literal, TypeAlias

from pydantic import Field

from app.core.errors import ConfigError, PathEscapeError, ValidationFailure
from app.core.ids import new_id, to_iso_z, utcnow
from app.core.paths import is_reserved_windows_name
from app.core.redactor import Redactor, get_redactor
from app.core.types import FrozenModel

FlightSource: TypeAlias = Literal["backend", "frontend", "worker", "tauri", "lifecycle"]
FlightLevel: TypeAlias = Literal["DEBUG", "INFO", "WARN", "ERROR"]

VALID_SOURCES: Final[frozenset[str]] = frozenset(
    {"backend", "frontend", "worker", "tauri", "lifecycle"}
)
VALID_LEVELS: Final[tuple[FlightLevel, ...]] = ("DEBUG", "INFO", "WARN", "ERROR")
VALID_LEVEL_SET: Final[frozenset[str]] = frozenset(VALID_LEVELS)

REPORT_JSON_FILENAME: Final[str] = "last-session-report.json"
REPORT_MD_FILENAME: Final[str] = "last-session-report.md"


class FlightLogEntry(FrozenModel):
    """Immutable, redacted diagnostic event captured by the flight recorder."""

    seq: int = Field(ge=1)
    ts: str = Field(min_length=1)
    source: FlightSource
    category: str = Field(min_length=1)
    level: FlightLevel
    component: str = Field(min_length=1)
    message: str
    detail: dict[str, object] = Field(default_factory=dict)
    duration_ms: float | None = None


class FlightSessionSummary(FrozenModel):
    """Aggregate session diagnostics written on shutdown or manual report export."""

    session_id: str = Field(min_length=1)
    started_at: str = Field(min_length=1)
    ended_at: str = Field(min_length=1)
    uptime_s: float = Field(ge=0.0)
    total_events: int = Field(ge=0)
    counts_by_level: dict[str, int]
    counts_by_category: dict[str, int]
    ui_clicks: int = Field(ge=0)
    http_requests: int = Field(ge=0)
    http_errors: int = Field(ge=0)
    unhandled_errors: list[dict[str, object]]
    report_json_path: str
    report_md_path: str


def _validate_session_id(session_id: str) -> str:
    """Validate that session_id is safe for constructing a Windows filename."""
    cleaned = session_id.strip()
    if not cleaned:
        raise ValidationFailure("session_id must not be empty")
    if "/" in cleaned or "\\" in cleaned or "\x00" in cleaned or ".." in cleaned:
        raise PathEscapeError("session_id contains forbidden path characters")
    if is_reserved_windows_name(f"flight-{cleaned}.jsonl"):
        raise PathEscapeError("session_id resolves to a reserved Windows filename")
    return cleaned


def _sanitize_value(redactor: Redactor, value: object) -> object:
    """Recursively redact strings and coerce values into JSON-safe primitives."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, Mapping):
        return {
            redactor.redact(str(k)): _sanitize_value(redactor, v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize_value(redactor, item) for item in value]
    return redactor.redact(str(value))


def _sanitize_detail(redactor: Redactor, detail: Mapping[str, object] | None) -> dict[str, object]:
    """Return a fresh, redacted, JSON-serializable detail mapping."""
    if detail is None:
        return {}
    return {
        redactor.redact(str(k)): _sanitize_value(redactor, v)
        for k, v in detail.items()
    }


def _close_stream(stream: IO[str]) -> None:
    """Safely close a file stream during finalization."""
    if not stream.closed:
        with contextlib.suppress(OSError):
            stream.flush()
            stream.close()


def _atomic_write_text(target: Path, content: str) -> None:
    """Write text atomically to target using a unique sibling temp file and Path.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fp:
            fp.write(content)
            fp.flush()
            os.fsync(fp.fileno())
        tmp_path.replace(target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _md_cell(value: object) -> str:
    """Escape pipes and newlines so values cannot break Markdown table cells."""
    text = str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _extract_status_code(detail: Mapping[str, object]) -> int | None:
    """Extract integer HTTP status code from an entry detail mapping if present."""
    raw = detail.get("status_code", detail.get("status"))
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None


def _render_markdown_report(
    summary: FlightSessionSummary,
    entries: list[FlightLogEntry],
    *,
    reason: str,
) -> str:
    """Render a human-readable Markdown diagnostic report for the session."""
    lines: list[str] = [
        f"# Gladron Flight Recorder Session Report (`{summary.session_id}`)",
        "",
        "## Session Metrics",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Session ID | `{_md_cell(summary.session_id)}` |",
        f"| Started At (UTC) | `{_md_cell(summary.started_at)}` |",
        f"| Ended At (UTC) | `{_md_cell(summary.ended_at)}` |",
        f"| Exit Reason | `{_md_cell(reason)}` |",
        f"| Uptime (s) | `{summary.uptime_s:.3f}` |",
        f"| Total Events | `{summary.total_events}` |",
        f"| UI Clicks | `{summary.ui_clicks}` |",
        f"| HTTP Requests | `{summary.http_requests}` |",
        f"| HTTP Errors (4xx/5xx) | `{summary.http_errors}` |",
        f"| DEBUG / INFO / WARN / ERROR | "
        f"`{summary.counts_by_level.get('DEBUG', 0)}` / "
        f"`{summary.counts_by_level.get('INFO', 0)}` / "
        f"`{summary.counts_by_level.get('WARN', 0)}` / "
        f"`{summary.counts_by_level.get('ERROR', 0)}` |",
        "",
    ]

    click_counts: Counter[tuple[str, str]] = Counter()
    for entry in entries:
        if entry.category == "button.click":
            target = str(
                entry.detail.get("button")
                or entry.detail.get("target")
                or entry.detail.get("id")
                or entry.message
                or "-"
            )
            click_counts[(entry.component, target)] += 1

    lines.extend(["## Button Click Counts", ""])
    if click_counts:
        lines.extend(["| Component | Target / Message | Clicks |", "| --- | --- | --- |"])
        for (component, target), count in sorted(
            click_counts.items(), key=lambda item: (-item[1], item[0])
        ):
            lines.append(f"| `{_md_cell(component)}` | {_md_cell(target)} | {count} |")
    else:
        lines.append("_No button clicks recorded._")
    lines.append("")

    http_error_rows: list[tuple[str, str, str, int | str, str, str]] = []
    for entry in entries:
        if entry.category == "http.request":
            status_code = _extract_status_code(entry.detail)
            if (status_code is not None and status_code >= 400) or entry.level in (
                "WARN",
                "ERROR",
            ):
                method = str(entry.detail.get("method", "-"))
                path = str(entry.detail.get("path", "-"))
                duration_str = (
                    f"{entry.duration_ms:.2f}" if entry.duration_ms is not None else "-"
                )
                http_error_rows.append(
                    (
                        entry.ts,
                        method,
                        path,
                        status_code if status_code is not None else "-",
                        entry.level,
                        duration_str,
                    )
                )

    lines.extend(["## HTTP 4xx/5xx Routes", ""])
    if http_error_rows:
        lines.extend(
            [
                "| Timestamp (UTC) | Method | Path | Status | Level | Duration (ms) |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for ts, method, path, status_val, level, dur in http_error_rows:
            lines.append(
                f"| `{_md_cell(ts)}` | `{_md_cell(method)}` | `{_md_cell(path)}` "
                f"| `{_md_cell(status_val)}` | `{_md_cell(level)}` | `{_md_cell(dur)}` |"
            )
    else:
        lines.append("_No HTTP 4xx/5xx routes recorded._")
    lines.append("")

    warn_error_entries = [e for e in entries if e.level in ("WARN", "ERROR")]
    lines.extend(["## Warnings and Errors (`WARN` / `ERROR`)", ""])
    if warn_error_entries:
        lines.extend(
            [
                "| Timestamp (UTC) | Level | Source | Category | Component | Message |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        lines.extend(
            f"| `{_md_cell(entry.ts)}` | `{entry.level}` | `{entry.source}` "
            f"| `{_md_cell(entry.category)}` | `{_md_cell(entry.component)}` "
            f"| {_md_cell(entry.message)} |"
            for entry in warn_error_entries
        )
    else:
        lines.append("_No warnings or errors recorded._")
    lines.append("")

    return "\n".join(lines)


class FlightRecorder:
    """Thread-safe continuous flight recorder with JSONL audit log and session reports."""

    def __init__(
        self,
        log_dir: Path,
        session_id: str | None = None,
        max_memory_entries: int = 2000,
        *,
        redactor: Redactor | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if max_memory_entries < 1:
            raise ValidationFailure("max_memory_entries must be at least 1")

        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._session_id = _validate_session_id(session_id) if session_id is not None else new_id()
        self._max_memory_entries = max_memory_entries
        self._redactor = redactor if redactor is not None else get_redactor()
        self._custom_clock = clock is not None
        self._clock: Callable[[], datetime] = clock if clock is not None else utcnow

        self._lock = threading.RLock()
        self._seq = 0
        self._entries: deque[FlightLogEntry] = deque(maxlen=max_memory_entries)
        self._started_dt = self._clock()
        self._started_at = to_iso_z(self._started_dt)
        self._started_monotonic = time.monotonic()

        self._jsonl_path = self._log_dir / f"flight-{self._session_id}.jsonl"
        self._fp: IO[str] = self._jsonl_path.open("a", encoding="utf-8", newline="\n")
        self._finalizer = weakref.finalize(self, _close_stream, self._fp)

        self.record(
            source="lifecycle",
            category="app.start",
            level="INFO",
            component="flight_recorder",
            message="Flight recorder session started",
            detail={"session_id": self._session_id},
        )

    @property
    def session_id(self) -> str:
        """Return the active flight recorder session identifier."""
        return self._session_id

    @property
    def log_dir(self) -> Path:
        """Return the directory where JSONL logs and session reports are stored."""
        return self._log_dir

    @property
    def jsonl_path(self) -> Path:
        """Return the path to the active session JSONL audit file."""
        return self._jsonl_path

    @property
    def started_at(self) -> str:
        """Return the ISO-8601 UTC start timestamp of this session."""
        return self._started_at

    @property
    def current_seq(self) -> int:
        """Return the highest assigned sequence number."""
        with self._lock:
            return self._seq

    def _ensure_open(self) -> IO[str]:
        if self._fp.closed:
            self._fp = self._jsonl_path.open("a", encoding="utf-8", newline="\n")
            self._finalizer = weakref.finalize(self, _close_stream, self._fp)
        return self._fp

    def record(
        self,
        source: FlightSource,
        category: str,
        level: FlightLevel,
        component: str,
        message: str,
        detail: Mapping[str, object] | None = None,
        duration_ms: float | None = None,
    ) -> FlightLogEntry:
        """Redact, append to the in-memory ring buffer, and flush a JSONL entry to disk."""
        if source not in VALID_SOURCES:
            raise ValidationFailure(f"invalid flight log source: {source}")
        if level not in VALID_LEVEL_SET:
            raise ValidationFailure(f"invalid flight log level: {level}")

        safe_category = self._redactor.redact(category.strip() or "uncategorized")
        safe_component = self._redactor.redact(component.strip() or "unknown")
        safe_message = self._redactor.redact(message)
        safe_detail = _sanitize_detail(self._redactor, detail)

        with self._lock:
            self._seq += 1
            now_dt = self._clock()
            entry = FlightLogEntry(
                seq=self._seq,
                ts=to_iso_z(now_dt),
                source=source,
                category=safe_category,
                level=level,
                component=safe_component,
                message=safe_message,
                detail=safe_detail,
                duration_ms=duration_ms,
            )
            self._entries.append(entry)
            stream = self._ensure_open()
            stream.write(entry.model_dump_json() + "\n")
            stream.flush()
            return entry

    def list_entries(
        self,
        limit: int = 200,
        level: str | None = None,
        source: str | None = None,
        category: str | None = None,
    ) -> list[FlightLogEntry]:
        """Return up to `limit` most recent matching in-memory entries in newest-last order."""
        if limit <= 0:
            return []

        level_filter = level.upper() if level is not None else None
        with self._lock:
            matched: list[FlightLogEntry] = []
            for entry in self._entries:
                if level_filter is not None and entry.level != level_filter:
                    continue
                if source is not None and entry.source != source:
                    continue
                if category is not None and entry.category != category:
                    continue
                matched.append(entry)
            return matched[-limit:]

    def counts_by_level(self) -> dict[str, int]:
        """Return counts per log level for entries currently buffered in memory."""
        counts: dict[str, int] = dict.fromkeys(VALID_LEVELS, 0)
        with self._lock:
            for entry in self._entries:
                counts[entry.level] = counts.get(entry.level, 0) + 1
        return counts

    def clear(self) -> int:
        """Clear in-memory entries while keeping the JSONL audit file intact."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            return count

    def _read_session_entries_locked(self) -> list[FlightLogEntry]:
        """Load all entries from the active session JSONL audit file."""
        if not self._fp.closed:
            self._fp.flush()
        if not self._jsonl_path.is_file():
            return list(self._entries)

        entries: list[FlightLogEntry] = []
        with self._jsonl_path.open("r", encoding="utf-8") as fp:
            for line_num, raw in enumerate(fp, start=1):
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    entries.append(FlightLogEntry.model_validate_json(stripped))
                except ValueError as exc:
                    raise ConfigError(
                        f"corrupted flight log JSONL at line {line_num}"
                    ) from exc
        return entries

    def write_shutdown_report(self, reason: str = "normal_exit") -> FlightSessionSummary:
        """Record `app.stop`, compute session diagnostics, and write JSON + Markdown reports."""
        safe_reason = self._redactor.redact(reason)
        with self._lock:
            stop_entry = self.record(
                source="lifecycle",
                category="app.stop",
                level="INFO",
                component="flight_recorder",
                message=f"Flight recorder session stopped ({safe_reason})",
                detail={"session_id": self._session_id, "reason": safe_reason},
            )
            ended_dt = self._clock()
            if self._custom_clock:
                uptime_s = round(max(0.0, (ended_dt - self._started_dt).total_seconds()), 3)
            else:
                uptime_s = round(max(0.0, time.monotonic() - self._started_monotonic), 3)

            all_entries = self._read_session_entries_locked()

            counts_by_level: dict[str, int] = dict.fromkeys(VALID_LEVELS, 0)
            counts_by_category: dict[str, int] = {}
            ui_clicks = 0
            http_requests = 0
            http_errors = 0
            unhandled_errors: list[dict[str, object]] = []

            for entry in all_entries:
                counts_by_level[entry.level] = counts_by_level.get(entry.level, 0) + 1
                counts_by_category[entry.category] = (
                    counts_by_category.get(entry.category, 0) + 1
                )

                if entry.category == "button.click":
                    ui_clicks += 1

                if entry.category == "http.request":
                    http_requests += 1
                    status_code = _extract_status_code(entry.detail)
                    if (status_code is not None and status_code >= 400) or entry.level in (
                        "WARN",
                        "ERROR",
                    ):
                        http_errors += 1

                if entry.level == "ERROR":
                    unhandled_errors.append(
                        {
                            "seq": entry.seq,
                            "ts": entry.ts,
                            "source": entry.source,
                            "category": entry.category,
                            "level": entry.level,
                            "component": entry.component,
                            "message": entry.message,
                            "detail": dict(entry.detail),
                        }
                    )

            json_path = self._log_dir / REPORT_JSON_FILENAME
            md_path = self._log_dir / REPORT_MD_FILENAME

            summary = FlightSessionSummary(
                session_id=self._session_id,
                started_at=self._started_at,
                ended_at=stop_entry.ts,
                uptime_s=uptime_s,
                total_events=len(all_entries),
                counts_by_level=counts_by_level,
                counts_by_category=counts_by_category,
                ui_clicks=ui_clicks,
                http_requests=http_requests,
                http_errors=http_errors,
                unhandled_errors=unhandled_errors,
                report_json_path=str(json_path),
                report_md_path=str(md_path),
            )

            json_text = json.dumps(summary.model_dump(), indent=2, ensure_ascii=False) + "\n"
            md_text = self._redactor.redact(
                _render_markdown_report(summary, all_entries, reason=safe_reason)
            )

            _atomic_write_text(json_path, json_text)
            _atomic_write_text(md_path, md_text)
            return summary

    def close(self) -> None:
        """Flush and close the underlying JSONL audit stream."""
        with self._lock:
            self._finalizer.detach()
            _close_stream(self._fp)
