"""Tests for TechLock schema validation, canonical serialization, and DB mirroring."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError, ValidationFailure
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import TechComponent
from app.db.session import make_engine, make_session_factory
from app.techintel.tech_lock import (
    Component,
    Source,
    TechLock,
    WindowsInfo,
    add_component,
    diff_locks,
    dump_lock,
    load_lock,
    mirror_to_db,
    replace_pinned,
    validate_lock_dict,
    write_lock,
)


@pytest.fixture
def db_factory() -> Iterator[sessionmaker[Session]]:
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


def _make_dummy_component(cid: str, pinned: str = "1.0.0") -> Component:
    return Component(
        id=cid,
        kind="python-package",
        pinned=pinned,
        pinned_released_at="2026-01-01T00:00:00Z",
        latest_stable=pinned,
        latest_released_at="2026-01-01T00:00:00Z",
        status="CURRENT",
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=True, native_build_required=False),
        rejected_newer=[],
        sources=[Source(url="https://pypi.org/test", retrieved_at="2026-01-01T00:00:00Z", sha256="abc")],
        decision="pinned by test",
        adr=None,
    )


def test_real_tech_lock_loads_and_roundtrips() -> None:
    path = Path(__file__).parents[2] / "tech-lock.json"
    assert path.is_file()

    lock = load_lock(path)
    assert lock.schema_ == 1
    assert len(lock.components) > 0

    dumped = dump_lock(lock)
    expected_text = path.read_text(encoding="utf-8")
    assert dumped == expected_text

    expected_bytes = path.read_bytes().replace(b"\r\n", b"\n")
    assert dumped.encode("utf-8") == expected_bytes


def test_validate_lock_dict_rejects_invalid_documents() -> None:
    path = Path(__file__).parents[2] / "tech-lock.json"
    valid_data = json.loads(path.read_text(encoding="utf-8"))

    # 1. Unknown kind
    bad_kind = json.loads(json.dumps(valid_data))
    bad_kind["components"][0]["kind"] = "unsupported-ecosystem"
    with pytest.raises(ValidationFailure) as exc_info1:
        validate_lock_dict(bad_kind)
    assert "/components/0/kind" in str(exc_info1.value)

    # 2. Missing pinned key
    bad_pinned = json.loads(json.dumps(valid_data))
    del bad_pinned["components"][0]["pinned"]
    with pytest.raises(ValidationFailure) as exc_info2:
        validate_lock_dict(bad_pinned)
    assert "/components/0" in str(exc_info2.value)

    # 3. Wrong type for schema
    bad_schema = json.loads(json.dumps(valid_data))
    bad_schema["schema"] = "one"
    with pytest.raises(ValidationFailure) as exc_info3:
        validate_lock_dict(bad_schema)
    assert "/schema" in str(exc_info3.value)


def test_get_and_pinned_version_case_and_underscore_insensitivity() -> None:
    path = Path(__file__).parents[2] / "tech-lock.json"
    lock = load_lock(path)

    # Test lowercase
    c1 = lock.get("fastapi")
    assert c1 is not None
    assert c1.id == "fastapi"

    # Test UPPERCASE
    c2 = lock.get("FASTAPI")
    assert c2 is not None
    assert c2.id == "fastapi"

    # Test underscore vs dash
    c3 = lock.get("windows_toasts")
    assert c3 is not None
    assert c3.id == "windows-toasts"

    c4 = lock.get("WINDOWS-TOASTS")
    assert c4 is not None
    assert c4.id == "windows-toasts"

    assert lock.pinned_version("windows_toasts") == "1.3.1"
    assert lock.pinned_version("nonexistent") is None
    assert lock.get("nonexistent") is None


def test_deterministic_dump_lock() -> None:
    comp = _make_dummy_component("comp-a", "1.0.0")
    lock = TechLock(schema_=1, generated_at="2026-10-01T00:00:00Z", policy_sha256="abc", components=[comp])

    s1 = dump_lock(lock)
    s2 = dump_lock(lock)
    assert s1 == s2
    assert s1.endswith("\n")
    assert '"schema": 1' in s1


def test_atomic_write_leaves_no_temp_file_and_refuses_invalid_content(tmp_path: Path) -> None:
    lock_dir = tmp_path / "lockdir"
    lock_path = lock_dir / "tech-lock.json"
    comp = _make_dummy_component("comp-x", "2.0.0")
    lock = TechLock(schema_=1, generated_at="2026-10-01T00:00:00Z", policy_sha256="abc", components=[comp])

    # 1. Valid write
    write_lock(lock_path, lock)
    assert lock_path.is_file()
    initial_text = lock_path.read_text(encoding="utf-8")
    assert '"comp-x"' in initial_text

    # No leftover .tmp files
    files = list(lock_dir.iterdir())
    assert len(files) == 1
    assert files[0].name == "tech-lock.json"

    # 2. Refuses invalid content (schema violation)
    invalid_comp = comp.model_copy(update={"kind": "invalid-kind"})
    invalid_lock = TechLock(
        schema_=1,
        generated_at="2026-10-01T00:00:00Z",
        policy_sha256="abc",
        components=[invalid_comp],
    )

    with pytest.raises(ValidationFailure):
        write_lock(lock_path, invalid_lock)

    # Old file is untouched
    assert lock_path.read_text(encoding="utf-8") == initial_text
    # Still no temp files
    assert len(list(lock_dir.iterdir())) == 1


def test_diff_locks_added_removed_changed() -> None:
    c_a = _make_dummy_component("comp-a", "1.0.0")
    c_b_old = _make_dummy_component("comp-b", "2.0.0")
    c_b_new = _make_dummy_component("comp-b", "2.1.0")
    c_c = _make_dummy_component("comp-c", "3.0.0")

    old_lock = TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="p1",
        components=[c_a, c_b_old],
    )
    new_lock = TechLock(
        schema_=1,
        generated_at="2026-01-02T00:00:00Z",
        policy_sha256="p2",
        components=[c_b_new, c_c],
    )

    diff = diff_locks(old_lock, new_lock)
    assert diff.added == ("comp-c",)
    assert diff.removed == ("comp-a",)
    assert diff.changed == (("comp-b", "2.0.0", "2.1.0"),)


def test_add_component_and_duplicate_rejected() -> None:
    comp_a = _make_dummy_component("comp-a", "1.0.0")
    lock = TechLock(schema_=1, generated_at="2026-01-01T00:00:00Z", policy_sha256="p1", components=[comp_a])

    comp_b = _make_dummy_component("comp-b", "2.0.0")
    new_lock = add_component(lock, comp_b)
    assert len(new_lock.components) == 2
    assert new_lock.get("comp-b") is not None
    assert new_lock.generated_at == lock.generated_at

    # Duplicate rejected (case/underscore insensitive)
    dup = _make_dummy_component("COMP_A", "1.1.0")
    with pytest.raises(ValidationFailure):
        add_component(lock, dup)


def test_replace_pinned() -> None:
    comp_a = _make_dummy_component("pkg-alpha", "1.0.0")
    lock = TechLock(schema_=1, generated_at="2026-01-01T00:00:00Z", policy_sha256="p1", components=[comp_a])

    new_source = Source(url="https://pypi.org/alpha/new", retrieved_at="2026-02-01T00:00:00Z", sha256="def")
    updated_lock = replace_pinned(
        lock,
        "pkg_alpha",
        pinned="1.2.0",
        released_at="2026-02-01T00:00:00Z",
        decision="bumped for security",
        sources=[new_source],
    )

    c = updated_lock.get("pkg-alpha")
    assert c is not None
    assert c.pinned == "1.2.0"
    assert c.pinned_released_at == "2026-02-01T00:00:00Z"
    assert c.decision == "bumped for security"
    assert len(c.sources) == 1
    assert c.sources[0].url == "https://pypi.org/alpha/new"

    # Nonexistent raises NotFoundError
    with pytest.raises(NotFoundError):
        replace_pinned(lock, "missing", pinned="1.0.0", released_at="...", decision="...", sources=[])


def test_mirror_to_db_lifecycle(db_factory: sessionmaker[Session]) -> None:
    comp_1 = _make_dummy_component("c1", "1.0.0")
    comp_2 = _make_dummy_component("c2", "2.0.0")
    lock1 = TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="p",
        components=[comp_1, comp_2],
    )

    # 1. Insert with NULL project
    count1 = mirror_to_db(db_factory, None, lock1)
    assert count1 == 2

    with db_factory() as s:
        rows = list(s.scalars(select(TechComponent).where(TechComponent.project_id.is_(None))).all())
        assert len(rows) == 2

    # 2. Re-run mirror with NULL project: does not duplicate!
    count2 = mirror_to_db(db_factory, None, lock1)
    assert count2 == 2

    with db_factory() as s:
        rows = list(s.scalars(select(TechComponent).where(TechComponent.project_id.is_(None))).all())
        assert len(rows) == 2

    # 3. Update pinned version
    comp_1_up = comp_1.model_copy(update={"pinned": "1.0.1"})
    lock2 = TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="p",
        components=[comp_1_up, comp_2],
    )
    count3 = mirror_to_db(db_factory, None, lock2)
    assert count3 == 2

    with db_factory() as s:
        stmt = select(TechComponent).where(
            TechComponent.project_id.is_(None),
            TechComponent.component_id == "c1",
        )
        c1_row = s.scalar(stmt)
        assert c1_row is not None
        assert c1_row.pinned == "1.0.1"

    # 4. Remove component (only comp_1 remains)
    lock3 = TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="p",
        components=[comp_1_up],
    )
    count4 = mirror_to_db(db_factory, None, lock3)
    assert count4 == 1

    with db_factory() as s:
        rows = list(s.scalars(select(TechComponent).where(TechComponent.project_id.is_(None))).all())
        assert len(rows) == 1
        assert rows[0].component_id == "c1"

    # 5. Mirror to specific project_id (isolated from NULL project)
    with db_factory() as s:
        p = Project(id="proj_x", name="Test Project", target_repo_path="C:/test/repo")
        s.add(p)
        s.commit()

    count5 = mirror_to_db(db_factory, "proj_x", lock1)
    assert count5 == 2

    with db_factory() as s:
        p_rows = list(s.scalars(select(TechComponent).where(TechComponent.project_id == "proj_x")).all())
        assert len(p_rows) == 2
        null_rows = list(s.scalars(select(TechComponent).where(TechComponent.project_id.is_(None))).all())
        assert len(null_rows) == 1
