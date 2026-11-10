"""Unit tests for doctor diagnostic engine, reports, and core checks (M12.1)."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, ensure_data_dirs
from app.core.errors import ConfigError, ValidationFailure
from app.core.event_log import EventLog
from app.core.redactor import get_redactor
from app.db.base import Base
from app.doctor.checks_core import (
    check_api_bind,
    check_db_integrity,
    check_db_migration,
    check_disk_space,
    check_events_chain,
    check_git_identity,
    check_os_long_paths,
    check_os_version,
    check_runtime_git,
    check_runtime_node,
    check_runtime_python,
    check_venv_packages,
    core_checks,
)
from app.doctor.engine import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorEngine,
    DoctorReport,
    FixAction,
    FixOutcome,
    FunctionCheck,
    ToolOutput,
    apply_fixes,
    default_tool_runner,
)


def _make_dummy_ctx(
    tmp_path: Path,
    *,
    platform_version: str = "10.0.22631",
    run_tool: object = None,
    session_factory: sessionmaker[Session] | None = None,
    project_ids: Sequence[str] = (),
    api_port: int = 49152,
) -> DoctorContext:
    dirs = ensure_data_dirs(tmp_path / "data")

    settings = Settings(
        human_resume_attempts=3,
        module_timeout_minutes=45,
        verify_timeout_seconds=180,
        auto_pilot_max_modules=3,
        graph_blast_depth=3,
        techintel_refresh_hours=24,
        api_port=api_port,
    )

    lock_path = tmp_path / "tech-lock.json"
    if not lock_path.is_file():
        real_lock_path = Path(__file__).resolve().parents[2] / "tech-lock.json"
        if real_lock_path.is_file():
            lock_data = json.loads(real_lock_path.read_text(encoding="utf-8"))
            for comp in lock_data.get("components", []):
                if comp.get("id") == "python":
                    comp["pinned"] = f"{sys.version_info.major}.{sys.version_info.minor}.0"
                elif comp.get("id") == "node":
                    comp["pinned"] = "20.18.0"
                elif comp.get("id") in ("git", "git-for-windows"):
                    comp["pinned"] = "2.47.0"
            lock_path.write_text(json.dumps(lock_data), encoding="utf-8")

    def _default_tool_runner(args: Sequence[str], timeout_s: float) -> ToolOutput:
        return ToolOutput(0, "mock stdout", "", False)

    runner = run_tool if run_tool is not None else _default_tool_runner

    return DoctorContext(
        settings=settings,
        dirs=dirs,
        repo_root=tmp_path,
        tech_lock_path=lock_path,
        session_factory=session_factory,
        project_ids=lambda: project_ids,
        run_tool=runner,  # type: ignore[arg-type]  # type check workaround
        platform_version=lambda: platform_version,
    )


# ==============================================================================
# Engine and Data Structure Tests
# ==============================================================================


def test_check_result_cause_collapsing_and_redaction() -> None:
    redactor = get_redactor()
    secret = "sk-ant-api03-verysecretstring123456789"
    redactor.register(secret)
    try:
        cause = f"Error occurred:\n  Line 1   with   {secret}\n\nLine 2   more text " + ("x" * 250)
        res = CheckResult(
            id="test.check",
            title="Test Check",
            group="test",
            status=CheckStatus.FAIL,
            cause=cause,
            data={"api_key": secret, "count": 42},
        )
        assert secret not in res.cause
        assert "\n" not in res.cause
        assert len(res.cause) <= 200
        assert res.data["api_key"] == "[REDACTED]"
        assert res.data["count"] == 42
    finally:
        redactor.unregister(secret)


def test_default_tool_runner_execution_and_missing() -> None:
    # Missing binary
    res = default_tool_runner(["nonexistent_executable_12345_xyz"], 5.0)
    assert res.returncode == 127
    assert res.stderr == "not found"
    assert not res.timed_out

    # Existing binary (Python interpreter)
    res_py = default_tool_runner([sys.executable, "-c", "print('hello_gladron')"], 10.0)
    assert res_py.returncode == 0
    assert "hello_gladron" in res_py.stdout


def test_doctor_report_properties_and_serialization() -> None:
    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)

    fix = FixAction(
        description="Fix the thing",
        command="do-the-fix",
        reversible=True,
        apply=lambda: "fixed!",
    )

    r_ok = CheckResult("c1", "Check 1", "g1", CheckStatus.OK, "all good")
    r_warn = CheckResult("c2", "Check 2", "g1", CheckStatus.WARN, "watch out", fix=fix)
    r_fail = CheckResult("c3", "Check 3", "g2", CheckStatus.FAIL, "broken")

    report1 = DoctorReport(results=(r_ok, r_warn), started_at=t0, finished_at=t1)
    assert report1.overall == CheckStatus.WARN
    assert report1.counts == {"ok": 1, "warn": 1, "fail": 0}

    report2 = DoctorReport(results=(r_ok, r_warn, r_fail), started_at=t0, finished_at=t1)
    assert report2.overall == CheckStatus.FAIL
    assert report2.counts == {"ok": 1, "warn": 1, "fail": 1}

    # JSON output
    json_str = report2.to_json()
    assert json_str.endswith("\n")
    parsed = json.loads(json_str)
    assert parsed["overall"] == "FAIL"
    assert parsed["counts"] == {"ok": 1, "warn": 1, "fail": 1}
    # Check fix serialization (apply omitted, command kept)
    c2_json = next(r for r in parsed["results"] if r["id"] == "c2")
    assert c2_json["fix"]["command"] == "do-the-fix"
    assert "apply" not in c2_json["fix"]

    # Table output
    table_str = report2.to_table()
    assert "STATUS" in table_str
    assert "CHECK" in table_str
    assert "CAUSE" in table_str
    assert "FIX" in table_str
    lines = [line.strip() for line in table_str.strip().split("\n")]
    assert lines[-1] == "Overall: FAIL (1 ok, 1 warn, 1 fail)"


def test_doctor_engine_duplicate_check_error() -> None:
    c1 = FunctionCheck(
        id="duplicate.id",
        title="Check A",
        group="test",
        quick=True,
        fn=lambda ctx: CheckResult("duplicate.id", "A", "test", CheckStatus.OK, ""),
    )
    c2 = FunctionCheck(
        id="duplicate.id",
        title="Check B",
        group="test",
        quick=True,
        fn=lambda ctx: CheckResult("duplicate.id", "B", "test", CheckStatus.OK, ""),
    )
    with pytest.raises(ConfigError, match="Duplicate check id"):
        DoctorEngine([c1, c2])


def test_doctor_engine_filters_and_exceptions(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)

    c1 = FunctionCheck(
        id="c1",
        title="Check 1",
        group="g1",
        quick=True,
        fn=lambda c: CheckResult("c1", "C1", "g1", CheckStatus.OK, ""),
    )
    c2 = FunctionCheck(
        id="c2",
        title="Check 2",
        group="g1",
        quick=False,
        fn=lambda c: CheckResult("c2", "C2", "g1", CheckStatus.OK, ""),
    )

    def _crash_check(c: DoctorContext) -> CheckResult:
        raise RuntimeError("Something blew up inside check")

    c3 = FunctionCheck(id="c3", title="Check 3", group="g2", quick=True, fn=_crash_check)

    engine = DoctorEngine([c1, c2, c3])

    # Unknown ID in only raises ValidationFailure
    with pytest.raises(ValidationFailure, match="Unknown check ids in 'only'"):
        engine.run(ctx, only=["nonexistent"])

    # Quick filter
    rep_quick = engine.run(ctx, quick=True, only=["c1", "c2"])
    assert len(rep_quick.results) == 1
    assert rep_quick.results[0].id == "c1"

    # Crash handling
    rep_crash = engine.run(ctx, only=["c3"])
    assert len(rep_crash.results) == 1
    assert rep_crash.results[0].status == CheckStatus.FAIL
    assert "check crashed: RuntimeError" in rep_crash.results[0].cause


def test_doctor_engine_timeout(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)

    def _slow_check(c: DoctorContext) -> CheckResult:
        time.sleep(1.0)
        return CheckResult("slow", "Slow Check", "test", CheckStatus.OK, "")

    c_slow = FunctionCheck(id="slow", title="Slow Check", group="test", quick=True, fn=_slow_check)
    engine = DoctorEngine([c_slow])
    rep = engine.run(ctx, timeout_s_per_check=0.1)
    assert len(rep.results) == 1
    assert rep.results[0].status == CheckStatus.FAIL
    assert "check timed out after 0.1s" in rep.results[0].cause


def test_apply_fixes_workflow() -> None:
    fix_applied = False

    def _apply() -> str:
        nonlocal fix_applied
        fix_applied = True
        return "success"

    def _failing_apply() -> str:
        raise ValueError("failed to fix")

    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)

    fix_rev = FixAction("Fix rev", "cmd", reversible=True, apply=_apply)
    fix_non_rev = FixAction("Fix non-rev", "cmd", reversible=False, apply=_apply)
    fix_fail = FixAction("Fix crash", "cmd", reversible=True, apply=_failing_apply)

    r_ok = CheckResult("r_ok", "OK", "g", CheckStatus.OK, "", fix=fix_rev)
    r_non_rev = CheckResult("r_non_rev", "Warn 1", "g", CheckStatus.WARN, "", fix=fix_non_rev)
    r_warn = CheckResult("r_warn", "Warn 2", "g", CheckStatus.WARN, "", fix=fix_rev)
    r_crash = CheckResult("r_crash", "Fail 1", "g", CheckStatus.FAIL, "", fix=fix_fail)

    report = DoctorReport((r_ok, r_non_rev, r_warn, r_crash), started_at=t0, finished_at=t1)

    # When user declines
    outcomes_declined = apply_fixes(report, confirm=lambda r: False)
    assert len(outcomes_declined) == 2  # Only r_warn and r_crash qualify for prompt
    assert outcomes_declined[0] == FixOutcome("r_warn", False, "declined")
    assert outcomes_declined[1] == FixOutcome("r_crash", False, "declined")
    assert not fix_applied

    # When user confirms
    outcomes_confirmed = apply_fixes(report, confirm=lambda r: True)
    assert len(outcomes_confirmed) == 2
    assert outcomes_confirmed[0] == FixOutcome("r_warn", True, "success")
    assert outcomes_confirmed[1] == FixOutcome("r_crash", False, "ValueError")
    assert fix_applied


# ==============================================================================
# Core Checks Tests
# ==============================================================================


def test_core_checks_unique_ids() -> None:
    checks = core_checks()
    assert len(checks) >= 12
    ids = [c.id for c in checks]
    assert len(ids) == len(set(ids))


def test_check_os_version(tmp_path: Path) -> None:
    # Win 11 (build >= 22000)
    ctx_w11 = _make_dummy_ctx(tmp_path, platform_version="10.0.22631")
    assert check_os_version(ctx_w11).status == CheckStatus.OK

    # Win 10 (19041 - 21999)
    ctx_w10 = _make_dummy_ctx(tmp_path, platform_version="10.0.19045")
    res_w10 = check_os_version(ctx_w10)
    assert res_w10.status == CheckStatus.WARN
    assert "Windows 10 is not a target platform" in res_w10.cause

    # Unsupported build (< 19041)
    ctx_old = _make_dummy_ctx(tmp_path, platform_version="10.0.18362")
    assert check_os_version(ctx_old).status == CheckStatus.FAIL

    # Unparsable
    ctx_bad = _make_dummy_ctx(tmp_path, platform_version="Linux 5.15")
    assert check_os_version(ctx_bad).status == CheckStatus.FAIL


def test_check_os_long_paths(tmp_path: Path) -> None:
    # 0x1 -> OK
    ctx_ok = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "LongPathsEnabled REG_DWORD 0x1\n", "", False),
    )
    assert check_os_long_paths(ctx_ok).status == CheckStatus.OK

    # 0x0 -> WARN with fix
    ctx_warn = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "LongPathsEnabled REG_DWORD 0x0\n", "", False),
    )
    res_warn = check_os_long_paths(ctx_warn)
    assert res_warn.status == CheckStatus.WARN
    assert res_warn.fix is not None
    assert "LongPathsEnabled" in res_warn.fix.command

    # Error / failure -> WARN cannot read registry
    ctx_err = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(1, "", "ERROR: The system was unable...", False),
    )
    assert check_os_long_paths(ctx_err).status == CheckStatus.WARN
    assert "cannot read registry" in check_os_long_paths(ctx_err).cause


def test_check_runtime_python(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    res = check_runtime_python(ctx)
    assert res.status == CheckStatus.OK

    # Test lock missing
    nonexistent_lock = tmp_path / "nonexistent.json"
    dirs = ctx.dirs
    ctx_missing_lock = DoctorContext(
        settings=ctx.settings,
        dirs=dirs,
        repo_root=tmp_path,
        tech_lock_path=nonexistent_lock,
        session_factory=None,
        project_ids=lambda: (),
    )
    assert check_runtime_python(ctx_missing_lock).status == CheckStatus.WARN


def test_check_runtime_node_and_git(tmp_path: Path) -> None:
    # Node matches
    ctx_node_ok = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "v20.18.0\n", "", False),
    )
    assert check_runtime_node(ctx_node_ok).status == CheckStatus.OK

    # Node mismatch
    ctx_node_mismatch = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "v18.0.0\n", "", False),
    )
    assert check_runtime_node(ctx_node_mismatch).status == CheckStatus.WARN

    # Node not found
    ctx_node_missing = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(127, "", "not found", False),
    )
    assert check_runtime_node(ctx_node_missing).status == CheckStatus.WARN

    # Git matches
    ctx_git_ok = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "git version 2.47.0.windows.1\n", "", False),
    )
    assert check_runtime_git(ctx_git_ok).status == CheckStatus.OK

    # Git mismatch
    ctx_git_mismatch = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "git version 2.30.0.windows.1\n", "", False),
    )
    assert check_runtime_git(ctx_git_mismatch).status == CheckStatus.WARN

    # Git not found -> FAIL
    ctx_git_missing = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(127, "", "not found", False),
    )
    assert check_runtime_git(ctx_git_missing).status == CheckStatus.FAIL


def test_check_git_identity(tmp_path: Path) -> None:
    # Both set
    def _run_ok(args: Sequence[str], to: float) -> ToolOutput:
        if "user.name" in args:
            return ToolOutput(0, "Alice\n", "", False)
        return ToolOutput(0, "alice@example.com\n", "", False)

    ctx_ok = _make_dummy_ctx(tmp_path, run_tool=_run_ok)
    assert check_git_identity(ctx_ok).status == CheckStatus.OK

    # Name missing
    def _run_missing(args: Sequence[str], to: float) -> ToolOutput:
        if "user.name" in args:
            return ToolOutput(1, "", "", False)
        return ToolOutput(0, "alice@example.com\n", "", False)

    ctx_warn = _make_dummy_ctx(tmp_path, run_tool=_run_missing)
    res_warn = check_git_identity(ctx_warn)
    assert res_warn.status == CheckStatus.WARN
    assert res_warn.fix is not None
    assert "git config --global user.name" in res_warn.fix.command


def test_check_venv_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Real environment check using repo_root = Path.cwd() to test reading make_requirements.py
    ctx = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(0, "", "", False),
    )
    # Point repo_root to real repo root where scripts/make_requirements.py is
    object.__setattr__(ctx, "repo_root", Path.cwd())
    res = check_venv_packages(ctx)
    assert res.status in (CheckStatus.OK, CheckStatus.WARN)

    # Test pip check failure
    ctx_pip_fail = _make_dummy_ctx(
        tmp_path,
        run_tool=lambda args, to: ToolOutput(1, "conflicts found", "", False),
    )
    res_pip_fail = check_venv_packages(ctx_pip_fail)
    assert res_pip_fail.status == CheckStatus.WARN

    # Test missing package -> FAIL
    import app.doctor.checks_core as cc
    monkeypatch.setattr(cc, "DECLARED_PACKAGES", ("nonexistent_pkg_xyz_12345",))
    # use tmp_path with no scripts/make_requirements.py to trigger DECLARED_PACKAGES fallback
    ctx_missing = _make_dummy_ctx(tmp_path)
    res_missing = check_venv_packages(ctx_missing)
    assert res_missing.status == CheckStatus.FAIL
    assert "missing packages" in res_missing.cause


def test_check_db_integrity(tmp_path: Path) -> None:
    ctx = _make_dummy_ctx(tmp_path)
    # Database missing
    assert check_db_integrity(ctx).status == CheckStatus.WARN

    # Valid database
    db_path = ctx.dirs.db_path
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE test (id INT);")
    assert check_db_integrity(ctx).status == CheckStatus.OK

    # Corrupt database
    db_path.write_bytes(b"corrupt garbage sqlite file content 1234567890")
    assert check_db_integrity(ctx).status == CheckStatus.FAIL


def test_check_db_migration(tmp_path: Path) -> None:
    from app.db.migrate import run_migrations

    ctx = _make_dummy_ctx(tmp_path)
    # Missing database
    assert check_db_migration(ctx).status == CheckStatus.WARN

    # Apply all migrations to head -> OK
    run_migrations(ctx.dirs.db_path)
    res_ok = check_db_migration(ctx)
    assert res_ok.status == CheckStatus.OK

    # Database with unrecognized revision -> FAIL
    db_path = ctx.dirs.db_path
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE alembic_version SET version_num = 'unknown_fake_rev';")

    res_unknown = check_db_migration(ctx)
    assert res_unknown.status == CheckStatus.FAIL
    assert "unknown alembic revision" in res_unknown.cause

    # Test fix command when --migrate flag is present in app/__main__.py
    main_py = tmp_path / "backend" / "app" / "__main__.py"
    main_py.parent.mkdir(parents=True, exist_ok=True)
    main_py.write_text('parser.add_argument("--migrate", action="store_true")\n', encoding="utf-8")

    # Put an empty revision or None to simulate behind head
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM alembic_version;")

    res_behind = check_db_migration(ctx)
    assert res_behind.status == CheckStatus.WARN
    assert res_behind.fix is not None
    assert res_behind.fix.command == "python -m app --migrate"


def test_check_events_chain(tmp_path: Path) -> None:
    from app.db import models_core, models_ext

    engine = create_engine(f"sqlite:///{tmp_path}/events_test.db")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    with session_factory() as session:
        proj = models_core.Project(
            id="proj1",
            name="Project 1",
            target_repo_path=str(tmp_path),
            base_branch="main",
        )
        session.add(proj)
        session.commit()

    ctx = _make_dummy_ctx(tmp_path, session_factory=session_factory, project_ids=["proj1"])

    # Empty chain is OK
    assert check_events_chain(ctx).status == CheckStatus.OK

    # Append valid event
    redactor = get_redactor()
    event_log = EventLog(ctx.dirs.root / "events", redactor)
    with session_factory() as session:
        event_log.append(session, project_id="proj1", type="module.created", payload={"name": "m1"})
        session.commit()

    assert check_events_chain(ctx).status == CheckStatus.OK

    # Corrupt chain in proj1
    with session_factory() as session:
        ev = session.query(models_ext.Event).filter_by(project_id="proj1").first()
        assert ev is not None
        ev.hash = "0" * 64
        session.commit()

    res_fail = check_events_chain(ctx)
    assert res_fail.status == CheckStatus.FAIL
    assert "chain broken in project proj1" in res_fail.cause


def test_check_api_bind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Port not open
    ctx_free = _make_dummy_ctx(tmp_path, api_port=59999)
    res_free = check_api_bind(ctx_free)
    assert res_free.status == CheckStatus.OK
    assert res_free.cause == "port is free"

    # api_host not 127.0.0.1
    class _MockBadSettings:
        api_host: str = "0.0.0.0"  # noqa: S104
        api_port: int = 59999

    ctx_bad_host = DoctorContext(
        settings=cast(Settings, _MockBadSettings()),
        dirs=ctx_free.dirs,
        repo_root=tmp_path,
        tech_lock_path=ctx_free.tech_lock_path,
        session_factory=None,
        project_ids=lambda: (),
    )
    assert check_api_bind(ctx_bad_host).status == CheckStatus.FAIL

    # Port open and /api/health answers {"status": "ok"}
    import socket
    monkeypatch.setattr(socket.socket, "connect", lambda self, addr: None)

    class _MockHttpxResponse:
        def __init__(self, code: int, body: object) -> None:
            self.status_code = code
            self._body = body

        def json(self) -> object:
            return self._body

    import httpx
    monkeypatch.setattr(httpx, "get", lambda url, timeout: _MockHttpxResponse(200, {"status": "ok"}))
    res_running = check_api_bind(ctx_free)
    assert res_running.status == CheckStatus.OK
    assert res_running.cause == "gladron is running"

    # Port open and /api/health answers something else
    monkeypatch.setattr(httpx, "get", lambda url, timeout: _MockHttpxResponse(404, {"error": "not found"}))
    res_other = check_api_bind(ctx_free)
    assert res_other.status == CheckStatus.FAIL
    assert res_other.cause == "port in use by another program"


def test_check_disk_space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from collections import namedtuple

    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])

    ctx = _make_dummy_ctx(tmp_path)

    # >= 5 GB -> OK
    monkeypatch.setattr(shutil, "disk_usage", lambda p: DiskUsage(100 * 1024**3, 10 * 1024**3, 6 * 1024**3))
    assert check_disk_space(ctx).status == CheckStatus.OK

    # 1 - 5 GB -> WARN
    monkeypatch.setattr(shutil, "disk_usage", lambda p: DiskUsage(100 * 1024**3, 10 * 1024**3, 2 * 1024**3))
    res_warn = check_disk_space(ctx)
    assert res_warn.status == CheckStatus.WARN
    assert "low disk space" in res_warn.cause

    # < 1 GB -> FAIL
    monkeypatch.setattr(shutil, "disk_usage", lambda p: DiskUsage(100 * 1024**3, 10 * 1024**3, 500 * 1024**2))
    res_fail = check_disk_space(ctx)
    assert res_fail.status == CheckStatus.FAIL
    assert "critical disk space" in res_fail.cause
