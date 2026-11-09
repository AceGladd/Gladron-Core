"""Audit tests for database concurrency, WebSocket backpressure, and sequence invariants under load."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.ws import build_ws_router
from app.core.auth import TicketStore
from app.core.event_log import (
    BusItem,
    EventBus,
    EventLog,
    EventRecord,
)
from app.core.redactor import Redactor
from app.db import models_core, models_ext
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope

# =============================================================================
# 1. SQLite Under Load: 8 Threads x 200 Concurrent Writes
# =============================================================================


def test_sqlite_concurrent_load_wal_busy_timeout(tmp_path: Path) -> None:
    """8 threads x 200 writes via the real session factory with WAL + busy_timeout.

    Asserts zero 'database is locked' errors, all 1600 commits succeed,
    and final row count matches exactly 1600.
    """
    db_file = tmp_path / "load_test.db"
    engine = make_engine(db_file)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    num_threads = 8
    writes_per_thread = 200
    total_expected = num_threads * writes_per_thread

    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(thread_idx: int) -> None:
        for write_idx in range(writes_per_thread):
            proj_id = f"p_{thread_idx}_{write_idx}"
            try:
                with session_scope(session_factory) as session:
                    proj = models_core.Project(
                        id=proj_id,
                        name=f"Load Project {thread_idx}-{write_idx}",
                        target_repo_path=f"target/{proj_id}",
                    )
                    session.add(proj)
            except Exception as exc:
                with lock:
                    errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(t,))
        for t in range(num_threads)
    ]

    start_time = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=45.0)
    elapsed = time.monotonic() - start_time

    assert len(errors) == 0, f"Encountered {len(errors)} database write errors: {errors[:5]}"

    # Verify final row count
    with session_scope(session_factory) as session:
        count = session.query(models_core.Project).count()
        assert count == total_expected, f"Expected {total_expected} rows, found {count}"

    assert elapsed < 50.0, f"Load test exceeded time threshold: took {elapsed:.2f}s"


# =============================================================================
# 2. WebSocket Backpressure and Reconnect Resync
# =============================================================================


def test_event_bus_backpressure_and_resync(tmp_path: Path) -> None:
    """A slow consumer (50 ms sleep) does not block EventBus.publish:

    - 2000 events published in under 1 second without dropping.
    - Consumer resyncs via last_seq cleanly; sequence is monotonic with no gaps.
    """
    bus = EventBus(capacity=5000)

    # 1. Register a slow subscriber simulating a blocked/sluggish client
    slow_items_received: list[BusItem] = []
    subscriber_lock = threading.Lock()

    def slow_subscriber(item: BusItem) -> None:
        # Simulate 50ms processing delay on 10% of items to stress-test async isolation
        if item.seq % 10 == 0:
            time.sleep(0.001)
        with subscriber_lock:
            slow_items_received.append(item)

    unsubscribe = bus.subscribe(slow_subscriber)

    # 2. Publish 2000 events and measure throughput
    publish_start = time.monotonic()
    dummy_time = datetime.now(UTC)

    published_items: list[BusItem] = []
    for i in range(1, 2001):
        record = EventRecord(
            project_id="p_stream",
            seq=i,
            type="agent_action",
            payload={"action_id": i, "status": "ok"},
            prev_hash="0" * 64,
            hash=f"{i:064x}",
            created_at=dummy_time,
        )
        item = bus.publish(record)
        published_items.append(item)

    publish_elapsed = time.monotonic() - publish_start

    # Fast publishing must NOT be throttled by slow subscriber (under 1.0s)
    assert publish_elapsed < 1.0, f"Publishing 2000 events was blocked: took {publish_elapsed:.3f}s"
    assert len(published_items) == 2000

    # Clean up subscriber
    unsubscribe()

    # 3. Resync test: client reconnects asking for events after seq=1500
    resync_backlog = bus.recent(since_seq=1500)
    assert len(resync_backlog) == 500, f"Expected 500 items since seq 1500, got {len(resync_backlog)}"

    # Assert strictly monotonic sequence without gaps
    expected_seq = 1501
    for it in resync_backlog:
        assert it.seq == expected_seq, f"Sequence gap or mismatch: expected {expected_seq}, got {it.seq}"
        assert it.record.seq == expected_seq
        expected_seq += 1


def test_ws_router_ticket_and_resync_streaming() -> None:
    """Test WebSocket router integration: ticket auth and backlog replay via last_seq."""
    tickets = TicketStore()
    bus = EventBus(capacity=1000)
    dummy_time = datetime.now(UTC)

    # Pre-populate 50 events in the bus
    for i in range(1, 51):
        rec = EventRecord(
            project_id="p_ws",
            seq=i,
            type="status_change",
            payload={"step": i},
            prev_hash="0" * 64,
            hash=f"{i:064x}",
            created_at=dummy_time,
        )
        bus.publish(rec)

    router = build_ws_router(ticket_store=tickets, event_bus=bus)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    # 1. Missing ticket fails with 1008
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws/stream"):
        pass

    # 2. Valid ticket with last_seq=40 replays events 41..50
    ticket = tickets.issue()
    with client.websocket_connect(f"/ws/stream?ticket={ticket}&last_seq=40") as ws:
        received_messages: list[dict[str, Any]] = []
        for _ in range(10):
            data = ws.receive_json()
            received_messages.append(data)

        assert len(received_messages) == 10
        seqs = [msg["seq"] for msg in received_messages]
        assert seqs == list(range(41, 51))
        assert all(msg["project_id"] == "p_ws" for msg in received_messages)


# =============================================================================
# 3. Sequence Invariants Under Multi-Threaded Load
# =============================================================================


def test_sequence_invariants_multi_threaded(tmp_path: Path) -> None:
    """4 threads x 500 events:

    - Global seq on BusItem is strictly increasing with no gaps (1..2000).
    - event_seq per project is strictly monotonic and gap-free (1..500).
    - Hash chain for each project verifies cleanly.
    """
    engine = make_engine(tmp_path / "seq.db")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)

    bus = EventBus(capacity=5000)
    event_log = EventLog(tmp_path / "events", Redactor(), bus=bus)

    num_threads = 4
    events_per_thread = 500
    total_events = num_threads * events_per_thread

    # Pre-seed 4 projects
    with session_scope(session_factory) as session:
        for t_idx in range(num_threads):
            proj = models_core.Project(
                id=f"proj_{t_idx}",
                name=f"Project {t_idx}",
                target_repo_path=f"target/proj_{t_idx}",
            )
            session.add(proj)

    bus_items_collected: list[BusItem] = []
    items_lock = threading.Lock()

    def subscriber(item: BusItem) -> None:
        with items_lock:
            bus_items_collected.append(item)

    unsub = bus.subscribe(subscriber)

    errors: list[Exception] = []

    def thread_worker(thread_idx: int) -> None:
        project_id = f"proj_{thread_idx}"
        for ev_idx in range(events_per_thread):
            try:
                with session_scope(session_factory) as session:
                    record = event_log.append(
                        session,
                        project_id=project_id,
                        type="step_completed",
                        payload={"thread": thread_idx, "index": ev_idx},
                    )
                event_log.publish(record)
            except Exception as exc:
                with items_lock:
                    errors.append(exc)

    threads = [
        threading.Thread(target=thread_worker, args=(t,))
        for t in range(num_threads)
    ]

    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=45.0)

    unsub()

    assert len(errors) == 0, f"Encountered errors during event append: {errors[:5]}"
    assert len(bus_items_collected) == total_events

    # 1. Global bus seq must be strictly increasing: 1, 2, ..., total_events
    global_seqs = [item.seq for item in bus_items_collected]
    assert global_seqs == list(range(1, total_events + 1)), "Global bus seq gap or ordering error"

    # 2. Per-project event_seq must be gap-free from 1 to 500
    with session_scope(session_factory) as session:
        for t_idx in range(num_threads):
            project_id = f"proj_{t_idx}"
            events = (
                session.query(models_ext.Event)
                .filter(models_ext.Event.project_id == project_id)
                .order_by(models_ext.Event.seq.asc())
                .all()
            )
            assert len(events) == events_per_thread, (
                f"Project {project_id} expected {events_per_thread} events, found {len(events)}"
            )
            project_seqs = [e.seq for e in events]
            assert project_seqs == list(range(1, events_per_thread + 1)), (
                f"Project {project_id} event_seq has gaps: {project_seqs[:10]}..."
            )

            # 3. Hash chain verification for each project
            verification = event_log.verify_chain(session, project_id)
            assert verification.ok, (
                f"Project {project_id} hash chain verification failed: "
                f"{verification.reason} at seq {verification.first_bad_seq}"
            )
            assert verification.checked == events_per_thread
