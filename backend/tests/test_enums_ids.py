"""Tests for core enums and ID / timestamp helpers."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

from app.core.enums import (
    HUMAN_RESUME_ATTEMPTS_DEFAULT,
    MAX_ATTEMPTS,
    AutonomyMode,
    GateId,
    ModuleKind,
    ModuleStatus,
    RunState,
    Severity,
)
from app.core.ids import (
    new_id,
    sha256_hex,
    to_iso_z,
    utcnow,
)


def test_run_state_members_and_values() -> None:
    # 1. RunState has exactly 16 members and each member's value equals its name.
    assert len(RunState) == 16
    for member in RunState:
        assert member.value == member.name


def test_module_status_members() -> None:
    # 2. ModuleStatus members are exactly PENDING, READY, IN_PROGRESS,
    # PASSED, DIRTY, HALTED, SKIPPED, SUPERSEDED.
    expected = [
        "PENDING",
        "READY",
        "IN_PROGRESS",
        "PASSED",
        "DIRTY",
        "HALTED",
        "SKIPPED",
        "SUPERSEDED",
    ]
    assert [m.name for m in ModuleStatus] == expected


def test_module_kind_and_autonomy_mode_values() -> None:
    # 3. ModuleKind values are contract, feature, maint, slice;
    # AutonomyMode values are strict_architect, collaborative_partner, silent_autopilot.
    assert [m.value for m in ModuleKind] == ["contract", "feature", "maint", "slice"]
    assert [m.value for m in AutonomyMode] == [
        "strict_architect",
        "collaborative_partner",
        "silent_autopilot",
    ]


def test_gate_id_order_and_count() -> None:
    # 4. GateId has exactly the 13 ids P0, G0, G1, G2, G2R, G2M, G3, G4, G5, G6, G6R, G7, G8 in that order.
    expected = [
        "P0",
        "G0",
        "G1",
        "G2",
        "G2R",
        "G2M",
        "G3",
        "G4",
        "G5",
        "G6",
        "G6R",
        "G7",
        "G8",
    ]
    assert len(GateId) == 13
    assert [g.value for g in GateId] == expected


def test_severity_order_and_constants() -> None:
    # 5. Severity order is INFO, LOW, MEDIUM, HIGH, CRITICAL;
    # MAX_ATTEMPTS == 5; HUMAN_RESUME_ATTEMPTS_DEFAULT == 3.
    assert [s.value for s in Severity] == ["INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"]
    assert MAX_ATTEMPTS == 5
    assert HUMAN_RESUME_ATTEMPTS_DEFAULT == 3


def test_new_id_uniqueness_and_format() -> None:
    # 6. new_id() returns 32 lowercase hex characters and 1000 consecutive calls are unique.
    generated = [new_id() for _ in range(1000)]
    assert len(set(generated)) == 1000
    hex_pattern = re.compile(r"^[0-9a-f]{32}$")
    for identifier in generated[:50]:
        assert hex_pattern.match(identifier) is not None


def test_utcnow_timezone_aware_utc() -> None:
    # 7. utcnow().tzinfo is not None and its offset is zero.
    now = utcnow()
    assert now.tzinfo is not None
    offset = now.utcoffset()
    assert offset is not None
    assert offset.total_seconds() == 0


def test_to_iso_z_formatting() -> None:
    # 8. to_iso_z returns a string ending in Z with milliseconds for an aware datetime,
    # treats a naive datetime as UTC, and converts a +02:00 datetime to the correct UTC instant.
    # Aware UTC datetime
    aware_utc = datetime(2026, 10, 29, 1, 15, 30, 123456, tzinfo=UTC)
    iso_aware = to_iso_z(aware_utc)
    assert iso_aware.endswith("Z")
    assert iso_aware == "2026-10-29T01:15:30.123Z"

    # Naive datetime treated as UTC
    naive = datetime(2026, 10, 29, 1, 15, 30, 500000)
    iso_naive = to_iso_z(naive)
    assert iso_naive.endswith("Z")
    assert iso_naive == "2026-10-29T01:15:30.500Z"

    # +02:00 datetime converted to UTC instant (3 AM in +02:00 is 1 AM UTC)
    tz_plus_two = timezone(timedelta(hours=2))
    aware_plus_two = datetime(2026, 10, 29, 3, 15, 30, 250000, tzinfo=tz_plus_two)
    iso_converted = to_iso_z(aware_plus_two)
    assert iso_converted.endswith("Z")
    assert iso_converted == "2026-10-29T01:15:30.250Z"


def test_sha256_hex_digest() -> None:
    # 9. sha256_hex("abc") equals ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad
    # and bytes input gives the same digest.
    expected = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert sha256_hex("abc") == expected
    assert sha256_hex(b"abc") == expected
