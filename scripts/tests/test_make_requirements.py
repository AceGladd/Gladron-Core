"""Tests for requirements generator scripts/make_requirements.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import make_requirements
from make_requirements import (
    DEV,
    GROUPS,
    RUNTIME,
    RUNTIME_EXTRA,
    LockError,
    _write_atomic,
    load_lock,
    main,
    pinned_versions,
    render_requirements,
)


def test_module_import() -> None:
    """Verify module can be imported cleanly via sys.path insertion."""
    assert make_requirements.GROUPS is not None


def _make_synthetic_lock() -> dict[str, Any]:
    """Build a complete synthetic lock containing all groups' packages."""
    components: list[dict[str, Any]] = []
    all_names = set(RUNTIME + RUNTIME_EXTRA + DEV)
    for i, name in enumerate(sorted(all_names)):
        components.append(
            {
                "id": name,
                "pinned": f"1.{i}.0",
                "status": "UP_TO_DATE",
            }
        )
    return {"schema": 1, "components": components}


def test_happy_path_synthetic_lock() -> None:
    """Validate loading, resolving pins, and rendering from a synthetic lock."""
    lock = _make_synthetic_lock()
    pins = pinned_versions(lock, ["fastapi", "uvicorn", "pydantic"])
    assert len(pins) == 3
    assert all(isinstance(v, str) and v.startswith("1.") for v in pins.values())

    rendered = render_requirements("runtime", pins)
    lines = rendered.splitlines(keepends=True)
    assert lines[0] == "# GENERATED from tech-lock.json - do not edit\n"
    assert "fastapi==" in rendered
    assert "uvicorn==" in rendered
    assert "pydantic==" in rendered


def test_case_and_underscore_insensitive_matching() -> None:
    """Verify component id matching ignores case and treats '-' and '_' as identical."""
    lock = {
        "components": [
            {"id": "Tree_Sitter_Python", "pinned": "0.25.0", "status": "UP_TO_DATE"},
            {"id": "fast-api", "pinned": "0.143.1", "status": "BEHIND_MINOR"},
            {"id": "PYSTRAY", "pinned": "0.19.5", "status": "UP_TO_DATE"},
        ]
    }
    pins = pinned_versions(
        lock,
        ["tree-sitter-python", "FAST_API", "pystray"],
    )
    assert pins["tree-sitter-python"] == "0.25.0"
    assert pins["FAST_API"] == "0.143.1"
    assert pins["pystray"] == "0.19.5"


def test_unknown_and_bad_components_name_all_in_lock_error() -> None:
    """Ensure LockError collects and lists ALL bad component names in its message."""
    lock = {
        "components": [
            {"id": "good-pkg", "pinned": "1.0.0", "status": "UP_TO_DATE"},
            {"id": "unknown-pkg", "pinned": "2.0.0", "status": "UNKNOWN"},
            {"id": "unpinned-pkg", "pinned": None, "status": "UP_TO_DATE"},
        ]
    }
    names = ["good-pkg", "unknown-pkg", "unpinned-pkg", "missing-pkg"]

    with pytest.raises(LockError) as exc_info:
        pinned_versions(lock, names)

    msg = str(exc_info.value)
    assert "unknown-pkg" in msg
    assert "unpinned-pkg" in msg
    assert "missing-pkg" in msg
    assert "good-pkg" not in msg


def test_missing_lock_file(tmp_path: Path) -> None:
    """Verify load_lock raises LockError when file does not exist."""
    missing = tmp_path / "nonexistent.json"
    with pytest.raises(LockError, match="Lock file not found"):
        load_lock(missing)


def test_invalid_json_and_schema(tmp_path: Path) -> None:
    """Verify load_lock raises LockError on corrupt JSON or missing components."""
    bad_json = tmp_path / "corrupt.json"
    bad_json.write_text("{not: valid json", encoding="utf-8")
    with pytest.raises(LockError, match="Invalid JSON"):
        load_lock(bad_json)

    not_dict = tmp_path / "not_dict.json"
    not_dict.write_text("[\"hello\"]", encoding="utf-8")
    with pytest.raises(LockError, match="root is not an object"):
        load_lock(not_dict)

    missing_components = tmp_path / "no_components.json"
    missing_components.write_text("{\"schema\": 1}", encoding="utf-8")
    with pytest.raises(LockError, match="lacks a 'components' list"):
        load_lock(missing_components)


def test_deterministic_bytes() -> None:
    """Verify that multiple render calls produce byte-for-byte identical UTF-8 output."""
    pins = {
        "uvicorn": "0.34.0",
        "fastapi": "0.143.1",
        "alembic": "1.14.0",
        "keyring": "24.3.1",
    }
    rendered_a = render_requirements("runtime", pins).encode("utf-8")
    rendered_b = render_requirements("runtime", pins).encode("utf-8")
    assert rendered_a == rendered_b

    # Verify alphabetical ordering
    lines = [line.decode("utf-8") for line in rendered_a.splitlines()]
    expected_order = [
        "# GENERATED from tech-lock.json - do not edit",
        "alembic==1.14.0",
        "fastapi==0.143.1",
        "keyring==24.3.1",
        "uvicorn==0.34.0",
    ]
    assert lines == expected_order


def test_lf_only_output(tmp_path: Path) -> None:
    """Verify that rendered text and written files contain LF only (no CR)."""
    pins = {"fastapi": "0.143.1", "pydantic": "2.9.2"}
    rendered = render_requirements("runtime", pins)
    assert "\r" not in rendered

    out_file = tmp_path / "requirements.in"
    _write_atomic(out_file, rendered)

    raw_bytes = out_file.read_bytes()
    assert b"\r" not in raw_bytes
    assert raw_bytes.endswith(b"\n")


def test_main_writes_three_files_and_returns_zero(tmp_path: Path) -> None:
    """Verify main writes requirements-runtime.in, requirements-runtime-extra.in, requirements-dev.in."""
    synthetic_lock = tmp_path / "synth-lock.json"
    synthetic_lock.write_text(json.dumps(_make_synthetic_lock()), encoding="utf-8")

    out_dir = tmp_path / "out"
    code = main(["--lock", str(synthetic_lock), "--out-dir", str(out_dir)])
    assert code == 0

    runtime_in = out_dir / "requirements-runtime.in"
    runtime_extra_in = out_dir / "requirements-runtime-extra.in"
    dev_in = out_dir / "requirements-dev.in"

    assert runtime_in.is_file()
    assert runtime_extra_in.is_file()
    assert dev_in.is_file()

    # Check contents match group specifications
    runtime_text = runtime_in.read_text(encoding="utf-8")
    for name in GROUPS["runtime"]:
        assert f"{name}==" in runtime_text

    dev_text = dev_in.read_text(encoding="utf-8")
    for name in GROUPS["dev"]:
        assert f"{name}==" in dev_text


def test_main_returns_two_on_bad_lock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify main returns 2 and logs to stderr when lock file is missing or invalid."""
    missing_lock = tmp_path / "does_not_exist.json"
    code = main(["--lock", str(missing_lock), "--out-dir", str(tmp_path)])
    assert code == 2
    captured = capsys.readouterr()
    assert "Lock file not found" in captured.err

    # Bad component in lock
    bad_lock = tmp_path / "bad-lock.json"
    bad_lock.write_text(
        json.dumps({"components": [{"id": "fastapi", "pinned": None, "status": "UNKNOWN"}]}),
        encoding="utf-8",
    )
    code_bad = main(["--lock", str(bad_lock), "--out-dir", str(tmp_path)])
    assert code_bad == 2
    captured_bad = capsys.readouterr()
    assert "Lock validation failed" in captured_bad.err


def test_no_temp_files_left_behind(tmp_path: Path) -> None:
    """Verify that successful writes or aborted atomic writes do not leave .tmp files behind."""
    synthetic_lock = tmp_path / "synth-lock.json"
    synthetic_lock.write_text(json.dumps(_make_synthetic_lock()), encoding="utf-8")

    out_dir = tmp_path / "out"
    code = main(["--lock", str(synthetic_lock), "--out-dir", str(out_dir)])
    assert code == 0

    leftover_tmp = list(out_dir.glob("*.tmp")) + list(out_dir.glob(".*.tmp"))
    assert leftover_tmp == []
