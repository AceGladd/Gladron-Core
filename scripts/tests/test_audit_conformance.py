"""Unit tests for the audit_conformance specification compliance auditor."""

from __future__ import annotations

from pathlib import Path
import shutil
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audit_conformance
from audit_conformance import (
    Requirement,
    check_command,
    dump_conformance_toml,
    extract_command,
    extract_requirements,
    load_conformance_toml,
    natural_sort_key,
    render_matrix,
    validate_conformance,
)

MINI_SPEC: str = """# Mini Spec

## 1. Product Summary
Some intro text.

### 1.1 Core Architecture
Details on core architecture.

## 15. Verification pipeline
| Gate | Phase | Purpose |
| --- | --- | --- |
| **P0 Preflight** | before dispatch | Deterministic preflight checks. |
| **G0 Policy/anti-cheat** | after commit | Anti-cheat checks. |

## 20. Security model
| Threat | Controls |
| --- | --- |
| **T1 Prompt injection** | Gates are authoritative. |

## 26. Operating Protocol
### 26.1 Rules F1–F14
- **F1 Single task.** Do only the current micro-prompt.
"""

MINI_WS_EVENTS: str = """# WebSocket Event Protocol

## 3. Registered Event Payloads (21 Types)

### `run_state_changed`
Payload for state changes.
"""


@pytest.fixture
def mini_env(tmp_path: Path) -> dict[str, Path]:
    """Create a temporary directory fixture containing mini spec and ws-events files."""
    spec_file = tmp_path / "GLADRON_MASTER_SPEC.md"
    spec_file.write_text(MINI_SPEC, encoding="utf-8", newline="\n")

    events_file = tmp_path / "docs" / "ws-events.md"
    events_file.parent.mkdir(parents=True, exist_ok=True)
    events_file.write_text(MINI_WS_EVENTS, encoding="utf-8", newline="\n")

    conformance_file = tmp_path / "docs" / "conformance.toml"
    matrix_file = tmp_path / "docs" / "CONFORMANCE_MATRIX.md"

    # Create dummy source and test files
    impl_file = tmp_path / "backend" / "app" / "core.py"
    impl_file.parent.mkdir(parents=True, exist_ok=True)
    impl_file.write_text("def core_logic() -> None:\n    return None\n", encoding="utf-8")

    test_file = tmp_path / "backend" / "tests" / "test_core.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("def test_core_logic() -> None:\n    assert True\n", encoding="utf-8")

    collect_file = tmp_path / "collected_tests.txt"
    collect_file.write_text(
        "backend/tests/test_core.py::test_core_logic\n",
        encoding="utf-8",
        newline="\n",
    )

    return {
        "root": tmp_path,
        "spec": spec_file,
        "events": events_file,
        "conformance": conformance_file,
        "matrix": matrix_file,
        "collect": collect_file,
        "impl": impl_file,
        "test": test_file,
    }


def test_natural_sort_key_ordering() -> None:
    """Verify natural sorting order handles section numbers, gates, and letters correctly."""
    ids = ["S10", "S2", "S1", "S1.1", "S1.2", "G2R", "G2M", "G2", "G1", "P0", "T10", "T2", "T1", "F10", "F1"]
    sorted_ids = sorted(ids, key=natural_sort_key)
    expected = [
        "F1", "F10",
        "G1", "G2", "G2M", "G2R",
        "P0",
        "S1", "S1.1", "S1.2", "S2", "S10",
        "T1", "T2", "T10",
    ]
    assert sorted_ids == expected


def test_extract_ids_miniature_fixture(mini_env: dict[str, Path]) -> None:
    """Verify extraction identifies section headings, T-threats, F-rules, gates, and events."""
    extracted = extract_requirements(mini_env["spec"], mini_env["events"])
    extracted_ids = [item[0] for item in extracted]
    assert extracted_ids == ["S1", "S1.1", "S15", "S20", "S26", "S26.1", "T1", "F1", "P0", "G0", "E:run_state_changed"]


def test_extract_idempotent_and_preserves_manual_entries(mini_env: dict[str, Path]) -> None:
    """Verify extract creates initial TOML and preserves manually edited fields across runs."""
    exit_code_1 = extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    assert exit_code_1 == 0
    assert mini_env["conformance"].is_file()

    # Manually populate an assessment for S1
    reqs = load_conformance_toml(mini_env["conformance"])
    updated_reqs: list[Requirement] = []
    for r in reqs:
        if r.id == "S1":
            updated_reqs.append(
                Requirement(
                    id=r.id,
                    title=r.title,
                    status="OK",
                    implemented_in=["backend/app/core.py"],
                    tests=["backend/tests/test_core.py::test_core_logic"],
                    note="Manually assessed clean implementation",
                )
            )
        else:
            updated_reqs.append(r)

    mini_env["conformance"].write_text(dump_conformance_toml(updated_reqs), encoding="utf-8")

    # Re-extract and ensure S1 remains preserved
    exit_code_2 = extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    assert exit_code_2 == 0

    reloaded = load_conformance_toml(mini_env["conformance"])
    s1_entry = next(r for r in reloaded if r.id == "S1")
    assert s1_entry.status == "OK"
    assert s1_entry.implemented_in == ["backend/app/core.py"]
    assert s1_entry.tests == ["backend/tests/test_core.py::test_core_logic"]
    assert s1_entry.note == "Manually assessed clean implementation"

    # Third run: verify byte-for-byte identical output
    content_before = mini_env["conformance"].read_bytes()
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    content_after = mini_env["conformance"].read_bytes()
    assert content_before == content_after


def test_check_accepts_consistent_fixture(mini_env: dict[str, Path]) -> None:
    """Verify check exits 0 when all requirements satisfy validation constraints."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])

    # Mark all rows as valid
    valid_reqs: list[Requirement] = []
    for r in reqs:
        if r.id in ("S1", "P0"):
            valid_reqs.append(
                Requirement(
                    id=r.id,
                    title=r.title,
                    status="OK",
                    implemented_in=["backend/app/core.py"],
                    tests=["backend/tests/test_core.py::test_core_logic"],
                    note="",
                )
            )
        elif r.id in ("T1", "F1"):
            valid_reqs.append(
                Requirement(
                    id=r.id,
                    title=r.title,
                    status="PARTIAL",
                    implemented_in=["backend/app/core.py"],
                    tests=[],
                    note="Partial implementation pending verification",
                )
            )
        else:
            valid_reqs.append(
                Requirement(
                    id=r.id,
                    title=r.title,
                    status="NA",
                    implemented_in=[],
                    tests=[],
                    note="This requirement is non-applicable to core runtime (>= 20 chars)",
                )
            )

    mini_env["conformance"].write_text(dump_conformance_toml(valid_reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 0
    assert mini_env["matrix"].is_file()
    matrix_text = mini_env["matrix"].read_text(encoding="utf-8")
    assert "| **S1**:" in matrix_text
    assert "## Summary" in matrix_text


def test_check_rejects_orphan_row(mini_env: dict[str, Path]) -> None:
    """Verify check rejects an orphan requirement row not found in the spec."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    reqs.append(
        Requirement(
            id="S999",
            title="Invented requirement",
            status="NA",
            implemented_in=[],
            tests=[],
            note="This requirement does not exist anywhere in spec.",
        )
    )
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_missing_row(mini_env: dict[str, Path]) -> None:
    """Verify check rejects missing requirement rows derived from the spec."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    # Drop S1 row
    reqs = [r for r in reqs if r.id != "S1"]
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_bad_status(mini_env: dict[str, Path]) -> None:
    """Verify check rejects unknown or invalid status strings."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    reqs[0] = Requirement(
        id=reqs[0].id,
        title=reqs[0].title,
        status="INVALID_STATUS",
        implemented_in=[],
        tests=[],
        note="",
    )
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_ok_without_test(mini_env: dict[str, Path]) -> None:
    """Verify check rejects OK status rows missing a test citation."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    reqs[0] = Requirement(
        id=reqs[0].id,
        title=reqs[0].title,
        status="OK",
        implemented_in=["backend/app/core.py"],
        tests=[],
        note="",
    )
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_ok_with_nonexistent_path(mini_env: dict[str, Path]) -> None:
    """Verify check rejects OK status rows with nonexistent implementation paths."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    reqs[0] = Requirement(
        id=reqs[0].id,
        title=reqs[0].title,
        status="OK",
        implemented_in=["backend/app/nonexistent_file.py"],
        tests=["backend/tests/test_core.py::test_core_logic"],
        note="",
    )
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_ok_with_uncollected_test_name(mini_env: dict[str, Path]) -> None:
    """Verify check rejects OK status rows referencing a test node name not found in pytest collect."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    reqs[0] = Requirement(
        id=reqs[0].id,
        title=reqs[0].title,
        status="OK",
        implemented_in=["backend/app/core.py"],
        tests=["backend/tests/test_core.py::test_uncollected_phantom_test"],
        note="",
    )
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_na_without_long_note(mini_env: dict[str, Path]) -> None:
    """Verify check rejects NA status rows whose note is shorter than 20 characters."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    reqs[0] = Requirement(
        id=reqs[0].id,
        title=reqs[0].title,
        status="NA",
        implemented_in=[],
        tests=[],
        note="Too short",
    )
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_missing_present(mini_env: dict[str, Path]) -> None:
    """Verify check exits with 1 when any MISSING status requirement is present."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    reqs = load_conformance_toml(mini_env["conformance"])
    reqs[0] = Requirement(
        id=reqs[0].id,
        title=reqs[0].title,
        status="MISSING",
        implemented_in=[],
        tests=[],
        note="Feature not yet implemented in any milestone.",
    )
    mini_env["conformance"].write_text(dump_conformance_toml(reqs), encoding="utf-8")

    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_check_rejects_unassessed_present(mini_env: dict[str, Path]) -> None:
    """Verify check exits with 1 when unassessed requirements exist."""
    extract_command(mini_env["spec"], mini_env["events"], mini_env["conformance"])
    # All are UNASSESSED initially
    exit_code = check_command(
        spec_path=mini_env["spec"],
        events_path=mini_env["events"],
        conformance_path=mini_env["conformance"],
        matrix_path=mini_env["matrix"],
        repo_root=mini_env["root"],
        collect_file=mini_env["collect"],
    )
    assert exit_code == 1


def test_rendered_matrix_deterministic_and_lf(mini_env: dict[str, Path]) -> None:
    """Verify matrix rendering is deterministic and ends with LF without CRLF."""
    reqs = [
        Requirement(
            id="S1",
            title="Product Summary",
            status="OK",
            implemented_in=["backend/app/core.py"],
            tests=["backend/tests/test_core.py"],
            note="",
        ),
        Requirement(
            id="T1",
            title="Threat 1",
            status="PARTIAL",
            implemented_in=[],
            tests=[],
            note="Pending tests",
        ),
    ]
    counts = {"OK": 1, "PARTIAL": 1, "MISSING": 0, "NA": 0, "UNASSESSED": 0}
    incomplete = [reqs[1]]

    matrix_1 = render_matrix(reqs, counts, incomplete)
    matrix_2 = render_matrix(reqs, counts, incomplete)

    assert matrix_1 == matrix_2
    assert "\r" not in matrix_1
    assert matrix_1.endswith("\n")


def test_real_repository_extraction(tmp_path: Path) -> None:
    """Verify extraction on the real repository spec and ws-events yields all required categories."""
    repo_root = Path(__file__).resolve().parents[2]
    real_spec = repo_root / "GLADRON_MASTER_SPEC.md"
    real_events = repo_root / "docs" / "ws-events.md"

    assert real_spec.is_file()
    assert real_events.is_file()

    temp_spec = tmp_path / "GLADRON_MASTER_SPEC.md"
    temp_events = tmp_path / "ws-events.md"
    shutil.copy2(real_spec, temp_spec)
    shutil.copy2(real_events, temp_events)

    extracted = extract_requirements(temp_spec, temp_events)
    extracted_ids = {item[0] for item in extracted}

    # 1. 14 T rows
    for i in range(1, 15):
        assert f"T{i}" in extracted_ids, f"Missing T{i} row in extraction"

    # 2. 14 F rows
    for i in range(1, 15):
        assert f"F{i}" in extracted_ids, f"Missing F{i} row in extraction"

    # 3. 13 Gate rows
    expected_gates = ["P0", "G0", "G1", "G2", "G2R", "G2M", "G3", "G4", "G5", "G6", "G6R", "G7", "G8"]
    for g in expected_gates:
        assert g in extracted_ids, f"Missing {g} gate row in extraction"

    # 4. 21 Event rows
    event_ids = [item_id for item_id in extracted_ids if item_id.startswith("E:")]
    assert len(event_ids) == 21, f"Expected 21 event types, got {len(event_ids)}: {event_ids}"
