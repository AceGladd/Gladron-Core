"""Event log and in-memory event bus (master spec section 6.3)."""

from __future__ import annotations

import collections
import json
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import GladronError, StaleStateError, ValidationFailure
from app.core.ids import sha256_hex, to_iso_z, utcnow
from app.core.redactor import Redactor
from app.db.models_ext import Event

logger = logging.getLogger(__name__)

GENESIS_HASH: Final[str] = "0" * 64
GLOBAL_PROJECT: Final[str] = "global"


def canonical_json(obj: Mapping[str, object]) -> str:
    """Format mapping as compact, deterministic canonical JSON without NaN."""
    try:
        data = dict(obj) if not isinstance(obj, dict) else obj
        return json.dumps(
            data,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValidationFailure(f"cannot serialize to canonical JSON: {exc}") from exc


def compute_hash(prev_hash: str, canonical: str) -> str:
    """Compute sha256 digest of prev_hash + newline + canonical json."""
    return sha256_hex(prev_hash + "\n" + canonical)


@dataclass(frozen=True, slots=True)
class EventRecord:
    """Immutable record of an event appended to the event log."""

    project_id: str
    seq: int
    type: str
    payload: Mapping[str, object]
    prev_hash: str
    hash: str
    created_at: datetime

    def to_envelope(self, bus_seq: int) -> dict[str, object]:
        """Convert record to an external WebSocket / API event envelope."""
        return {
            "seq": bus_seq,
            "event_seq": self.seq,
            "project_id": None if self.project_id == GLOBAL_PROJECT else self.project_id,
            "type": self.type,
            "timestamp": to_iso_z(self.created_at),
            "payload": dict(self.payload),
        }


@dataclass(frozen=True, slots=True)
class BusItem:
    """An event record wrapped with a monotonic bus sequence number."""

    seq: int
    record: EventRecord


@dataclass(frozen=True, slots=True)
class ChainVerification:
    """Result of verifying hash chain integrity in DB or JSONL."""

    ok: bool
    checked: int
    first_bad_seq: int | None
    reason: str | None


class EventBus:
    """Thread-safe publish/subscribe bus with ring-buffer history."""

    def __init__(self, *, capacity: int = 5000) -> None:
        self._capacity = capacity
        self._lock = threading.Lock()
        self._seq = 0
        self._items: collections.deque[BusItem] = collections.deque(maxlen=capacity)
        self._subscribers: dict[int, Callable[[BusItem], None]] = {}
        self._sub_counter = 0

    def subscribe(self, callback: Callable[[BusItem], None]) -> Callable[[], None]:
        """Register a subscriber callback; returns an idempotent unsubscribe callable."""
        with self._lock:
            sub_id = self._sub_counter
            self._sub_counter += 1
            self._subscribers[sub_id] = callback

        unsubscribed = False

        def unsubscribe() -> None:
            nonlocal unsubscribed
            with self._lock:
                if not unsubscribed:
                    self._subscribers.pop(sub_id, None)
                    unsubscribed = True

        return unsubscribe

    def publish(self, record: EventRecord) -> BusItem:
        """Publish record with next global seq, notifying subscribers outside lock."""
        with self._lock:
            self._seq += 1
            item = BusItem(seq=self._seq, record=record)
            self._items.append(item)
            subscribers = list(self._subscribers.values())

        for cb in subscribers:
            try:
                cb(item)
            except Exception:
                logger.exception("EventBus subscriber failed for bus_seq=%d", item.seq)

        return item

    def recent(self, since_seq: int = 0, project_id: str | None = None) -> list[BusItem]:
        """Return buffered items with seq > since_seq, optionally filtered by project_id."""
        with self._lock:
            items = list(self._items)

        return [
            item
            for item in items
            if item.seq > since_seq and (project_id is None or item.record.project_id == project_id)
        ]

    def subscriber_count(self) -> int:
        """Return the current number of active subscribers."""
        with self._lock:
            return len(self._subscribers)


class EventLog:
    """Manages transactional event appending, JSONL persistence, and hash chain verification."""

    def __init__(
        self,
        jsonl_dir: Path,
        redactor: Redactor,
        bus: EventBus | None = None,
    ) -> None:
        self._jsonl_dir = jsonl_dir
        self._redactor = redactor
        self._bus = bus
        self._jsonl_dir.mkdir(parents=True, exist_ok=True)

    @property
    def bus(self) -> EventBus | None:
        return self._bus

    @property
    def jsonl_dir(self) -> Path:
        return self._jsonl_dir

    @property
    def redactor(self) -> Redactor:
        return self._redactor

    def append(
        self,
        session: Session,
        *,
        project_id: str,
        type: str,
        payload: Mapping[str, object],
    ) -> EventRecord:
        """Append an event inside the caller's transaction; flushes without committing."""
        last = (
            session.query(Event)
            .filter(Event.project_id == project_id)
            .order_by(Event.seq.desc())
            .first()
        )
        seq = (last.seq + 1) if last is not None else 1
        prev_hash = last.hash if last is not None else GENESIS_HASH

        redacted = self._redactor.redact_obj(dict(payload))
        clean_payload: dict[str, object] = dict(redacted) if isinstance(redacted, Mapping) else {}

        now = utcnow()
        created_at = now.replace(microsecond=now.microsecond - (now.microsecond % 1000))

        doc: dict[str, object] = {
            "project_id": project_id,
            "seq": seq,
            "type": type,
            "payload": clean_payload,
            "created_at": to_iso_z(created_at),
        }
        canonical_doc = canonical_json(doc)
        h = compute_hash(prev_hash, canonical_doc)

        row = Event(
            project_id=project_id,
            seq=seq,
            type=type,
            payload_json=clean_payload,
            prev_hash=prev_hash,
            hash=h,
            created_at=created_at,
        )
        session.add(row)
        try:
            session.flush()
        except IntegrityError as exc:
            raise StaleStateError("event sequence conflict") from exc

        return EventRecord(
            project_id=project_id,
            seq=seq,
            type=type,
            payload=clean_payload,
            prev_hash=prev_hash,
            hash=h,
            created_at=created_at,
        )

    def publish(self, record: EventRecord) -> BusItem | None:
        """Append canonical JSON line to JSONL file and publish to in-memory bus."""
        doc: dict[str, object] = {
            "project_id": record.project_id,
            "seq": record.seq,
            "type": record.type,
            "payload": dict(record.payload),
            "prev_hash": record.prev_hash,
            "hash": record.hash,
            "created_at": to_iso_z(record.created_at),
        }
        line = canonical_json(doc) + "\n"
        jsonl_path = self._jsonl_dir / f"{record.project_id}.jsonl"

        io_error: Exception | None = None
        try:
            with jsonl_path.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError as exc:
            logger.exception("Failed to write event to JSONL at %s: %s", jsonl_path, exc)
            io_error = exc

        bus_item: BusItem | None = None
        if self._bus is not None:
            try:
                bus_item = self._bus.publish(record)
            except Exception:
                logger.exception("EventBus publish failed")
                if io_error is None:
                    raise

        if io_error is not None:
            raise GladronError("event publish failed") from io_error

        return bus_item

    def verify_chain(self, session: Session, project_id: str) -> ChainVerification:
        """Verify the integrity of the database event hash chain for a project."""
        rows = (
            session.query(Event)
            .filter(Event.project_id == project_id)
            .order_by(Event.seq.asc())
            .all()
        )
        if not rows:
            return ChainVerification(ok=True, checked=0, first_bad_seq=None, reason=None)

        expected_seq = 1
        expected_prev_hash = GENESIS_HASH
        checked = 0

        for row in rows:
            if row.seq != expected_seq:
                return ChainVerification(ok=False, checked=checked, first_bad_seq=row.seq, reason="gap")

            if row.prev_hash != expected_prev_hash:
                return ChainVerification(
                    ok=False, checked=checked, first_bad_seq=row.seq, reason="prev_hash mismatch"
                )

            doc: dict[str, object] = {
                "project_id": row.project_id,
                "seq": row.seq,
                "type": row.type,
                "payload": dict(row.payload_json),
                "created_at": to_iso_z(row.created_at),
            }
            expected_hash = compute_hash(row.prev_hash, canonical_json(doc))
            if row.hash != expected_hash:
                return ChainVerification(
                    ok=False, checked=checked, first_bad_seq=row.seq, reason="hash mismatch"
                )

            checked += 1
            expected_seq += 1
            expected_prev_hash = row.hash

        return ChainVerification(ok=True, checked=checked, first_bad_seq=None, reason=None)

    def verify_jsonl(self, project_id: str) -> ChainVerification:
        """Verify the integrity of the JSONL event log file for a project."""
        jsonl_path = self._jsonl_dir / f"{project_id}.jsonl"
        if not jsonl_path.is_file():
            return ChainVerification(ok=True, checked=0, first_bad_seq=None, reason=None)

        checked = 0
        expected_seq = 1
        expected_prev_hash = GENESIS_HASH

        try:
            with jsonl_path.open(encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        data = json.loads(stripped)
                        if not isinstance(data, dict):
                            return ChainVerification(
                                ok=False, checked=checked, first_bad_seq=None, reason="malformed line"
                            )
                        required = (
                            "project_id",
                            "seq",
                            "type",
                            "payload",
                            "prev_hash",
                            "hash",
                            "created_at",
                        )
                        if not all(k in data for k in required):
                            return ChainVerification(
                                ok=False, checked=checked, first_bad_seq=None, reason="malformed line"
                            )
                        if not isinstance(data["seq"], int) or not isinstance(data["payload"], dict):
                            return ChainVerification(
                                ok=False, checked=checked, first_bad_seq=None, reason="malformed line"
                            )
                    except Exception:
                        return ChainVerification(
                            ok=False, checked=checked, first_bad_seq=None, reason="malformed line"
                        )

                    seq = data["seq"]
                    if seq != expected_seq:
                        return ChainVerification(ok=False, checked=checked, first_bad_seq=seq, reason="gap")

                    prev_hash = str(data["prev_hash"])
                    if prev_hash != expected_prev_hash:
                        return ChainVerification(
                            ok=False, checked=checked, first_bad_seq=seq, reason="prev_hash mismatch"
                        )

                    doc: dict[str, object] = {
                        "project_id": str(data["project_id"]),
                        "seq": seq,
                        "type": str(data["type"]),
                        "payload": dict(data["payload"]),
                        "created_at": str(data["created_at"]),
                    }
                    expected_hash = compute_hash(prev_hash, canonical_json(doc))
                    if str(data["hash"]) != expected_hash:
                        return ChainVerification(
                            ok=False, checked=checked, first_bad_seq=seq, reason="hash mismatch"
                        )

                    checked += 1
                    expected_seq += 1
                    expected_prev_hash = str(data["hash"])
        except OSError as exc:
            return ChainVerification(
                ok=False, checked=checked, first_bad_seq=None, reason=f"io error: {exc}"
            )

        return ChainVerification(ok=True, checked=checked, first_bad_seq=None, reason=None)
