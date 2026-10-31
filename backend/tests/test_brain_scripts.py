"""Tests for .gladron_brain standalone maintenance scripts: flush.py and compile.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest

from app.core.config import DataDirs, ensure_data_dirs
from app.db import models_core
from app.db.migrate import run_migrations
from app.db.session import make_engine, make_session_factory, session_scope

PID: Final[str] = "1234567890abcdef1234567890abcdef"
REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
FLUSH_SCRIPT: Final[Path] = REPO_ROOT / ".gladron_brain" / "scripts" / "flush.py"
COMPILE_SCRIPT: Final[Path] = REPO_ROOT / ".gladron_brain" / "scripts" / "compile.py"


def _load_script(module_name: str, script_path: Path) -> ModuleType:
    """Load standalone script module using importlib."""
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        msg = f"Failed to load module spec from {script_path}"
        raise RuntimeError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _setup_migrated_project(data_dir: Path, project_id: str) -> DataDirs:
    """Initialize data directories, run database migrations, and insert project row."""
    dirs = ensure_data_dirs(data_dir)
    run_migrations(dirs.db_path)
    engine = make_engine(dirs.db_path)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        p = models_core.Project(
            id=project_id,
            name="Scripts Test Project",
            target_repo_path=str(data_dir / "repo"),
        )
        s.add(p)
    engine.dispose()
    return dirs


def test_in_process_flush_script(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify flush.py main() executes in-process and writes deterministic audit log."""
    dirs = _setup_migrated_project(tmp_path / "data", PID)
    flush_mod = _load_script("flush_script_test", FLUSH_SCRIPT)

    ret = flush_mod.main(["--project-id", PID, "--data-dir", str(dirs.root)])
    assert ret == 0

    captured = capsys.readouterr()
    stdout_lines = captured.out.strip().splitlines()
    assert len(stdout_lines) == 1
    doc = json.loads(stdout_lines[0])
    assert doc["job"] == "flush"
    assert doc["status"] == "written"
    assert doc["llm_summary"] == "skipped"

    # Check daily file created in brain store
    daily_file = dirs.projects / PID / "brain" / doc["path"]
    assert daily_file.exists()
    assert "## Facts (deterministic)" in daily_file.read_text(encoding="utf-8")


def test_in_process_compile_script_and_force(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify compile.py main() indexes files and respects already-ran and --force semantics."""
    dirs = _setup_migrated_project(tmp_path / "data", PID)
    compile_mod = _load_script("compile_script_test", COMPILE_SCRIPT)

    # First compile run
    ret1 = compile_mod.main(["--project-id", PID, "--data-dir", str(dirs.root)])
    assert ret1 == 0
    captured1 = capsys.readouterr()
    doc1 = json.loads(captured1.out.strip())
    assert doc1["job"] == "compile"
    assert doc1["status"] == "compiled"
    assert doc1["index_path"] == "knowledge/index.md"
    assert doc1["concept_path"] is None
    assert doc1["llm"] == "skipped"

    index_file = dirs.projects / PID / "brain" / "knowledge" / "index.md"
    assert index_file.exists()
    assert "# Knowledge index" in index_file.read_text(encoding="utf-8")

    # Second compile on same day without --force -> skipped_already_ran
    ret2 = compile_mod.main(["--project-id", PID, "--data-dir", str(dirs.root)])
    assert ret2 == 0
    captured2 = capsys.readouterr()
    doc2 = json.loads(captured2.out.strip())
    assert doc2["status"] == "skipped_already_ran"

    # Third compile with --force -> compiled
    ret3 = compile_mod.main(["--project-id", PID, "--data-dir", str(dirs.root), "--force"])
    assert ret3 == 0
    captured3 = capsys.readouterr()
    doc3 = json.loads(captured3.out.strip())
    assert doc3["status"] == "compiled"


def test_script_exit_codes_and_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify exit code 2 on invalid project ID, invalid date, and uncreatable directory."""
    dirs = _setup_migrated_project(tmp_path / "data", PID)
    flush_mod = _load_script("flush_exit_test", FLUSH_SCRIPT)
    compile_mod = _load_script("compile_exit_test", COMPILE_SCRIPT)

    # Invalid project ID (must be 32 hex)
    assert flush_mod.main(["--project-id", "abc", "--data-dir", str(dirs.root)]) == 2
    captured = capsys.readouterr()
    assert "invalid project id" in captured.err.lower()

    assert compile_mod.main(["--project-id", "abc", "--data-dir", str(dirs.root)]) == 2
    captured = capsys.readouterr()
    assert "invalid project id" in captured.err.lower()

    # Invalid --day parsing
    assert flush_mod.main(["--project-id", PID, "--data-dir", str(dirs.root), "--day", "bad-date"]) == 2
    captured = capsys.readouterr()
    assert "invalid date format" in captured.err.lower()

    assert compile_mod.main(["--project-id", PID, "--data-dir", str(dirs.root), "--day", "bad-date"]) == 2
    captured = capsys.readouterr()
    assert "invalid date format" in captured.err.lower()

    # Data directory cannot be created (path under a regular file)
    blocker_file = tmp_path / "blocker.txt"
    blocker_file.write_text("not a directory", encoding="utf-8")
    invalid_data_dir = blocker_file / "uncreatable_dir"

    assert flush_mod.main(["--project-id", PID, "--data-dir", str(invalid_data_dir)]) == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip()) > 0

    assert compile_mod.main(["--project-id", PID, "--data-dir", str(invalid_data_dir)]) == 2
    captured = capsys.readouterr()
    assert len(captured.err.strip()) > 0


def test_subprocess_runs_from_different_cwd(tmp_path: Path) -> None:
    """Verify both scripts run via subprocess from an arbitrary working directory and emit valid JSON."""
    dirs = _setup_migrated_project(tmp_path / "data", PID)
    sub_cwd = tmp_path / "isolated_cwd"
    sub_cwd.mkdir(parents=True)

    # Run flush script
    flush_proc = subprocess.run(
        [
            sys.executable,
            str(FLUSH_SCRIPT),
            "--project-id",
            PID,
            "--data-dir",
            str(dirs.root),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(sub_cwd),
    )
    assert flush_proc.returncode == 0
    flush_doc = json.loads(flush_proc.stdout.strip())
    assert flush_doc["job"] == "flush"
    assert flush_doc["status"] == "written"

    # Run compile script
    compile_proc = subprocess.run(
        [
            sys.executable,
            str(COMPILE_SCRIPT),
            "--project-id",
            PID,
            "--data-dir",
            str(dirs.root),
            "--force",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(sub_cwd),
    )
    assert compile_proc.returncode == 0
    compile_doc = json.loads(compile_proc.stdout.strip())
    assert compile_doc["job"] == "compile"
    assert compile_doc["status"] == "compiled"


def test_source_scan_no_network_libraries() -> None:
    """Verify neither script contains socket, httpx, requests, or urllib imports/usage."""
    forbidden = ["socket", "httpx", "requests", "urllib"]
    for script_path in [FLUSH_SCRIPT, COMPILE_SCRIPT]:
        content = script_path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in content, f"Forbidden networking library '{token}' found in {script_path.name}"
