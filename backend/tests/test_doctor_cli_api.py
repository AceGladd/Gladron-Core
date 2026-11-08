"""Unit tests for Doctor CLI and REST API (M12.3)."""

from __future__ import annotations

import importlib.util
import json
import time
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest
from starlette.testclient import TestClient

from app.api.doctor import build_doctor_router
from app.core.auth import TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.errors import ValidationFailure
from app.db.base import Base
from app.db.models_core import Project
from app.db.models_ext import Event
from app.db.session import make_engine, make_session_factory
from app.doctor.engine import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorReport,
    FixAction,
)
from app.main import create_app

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
DOCTOR_SCRIPT_PATH: Final[Path] = REPO_ROOT / ".gladron_brain" / "scripts" / "doctor.py"


def _load_doctor_module() -> ModuleType:
    """Load standalone doctor CLI script module via importlib."""
    spec = importlib.util.spec_from_file_location("gladron_doctor_script", DOCTOR_SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load module spec from {DOCTOR_SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


doctor_mod = _load_doctor_module()


class _FakeDoctorEngine:
    """Fake doctor engine returning preconfigured reports."""

    def __init__(
        self,
        overall: CheckStatus,
        results: Sequence[CheckResult] = (),
        *,
        fail_on_unknown: bool = True,
    ) -> None:
        self.overall = overall
        self.results = tuple(results)
        self.fail_on_unknown = fail_on_unknown
        self.last_quick: bool | None = None
        self.last_only: Collection[str] | None = None

    def run(
        self,
        ctx: DoctorContext,
        *,
        quick: bool = False,
        only: Collection[str] | None = None,
        timeout_s_per_check: float = 30.0,
    ) -> DoctorReport:
        self.last_quick = quick
        self.last_only = only
        if only is not None and self.fail_on_unknown:
            for item in only:
                if item == "unknown.check":
                    raise ValidationFailure("Unknown check ids in 'only': ['unknown.check']")

        return DoctorReport(
            results=self.results,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )


def test_cli_exit_codes_and_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Exit code 0 on all OK
    ok_res = CheckResult(id="test.ok", title="Test OK", group="test", status=CheckStatus.OK, cause="")
    engine_ok = _FakeDoctorEngine(CheckStatus.OK, [ok_res])
    monkeypatch.setattr(doctor_mod, "build_engine", lambda ctx: engine_ok)

    exit_0 = doctor_mod.main([])
    assert exit_0 == 0
    table_out = capsys.readouterr().out
    assert "Overall: OK (1 ok, 0 warn, 0 fail)" in table_out

    # JSON output equals DoctorReport.to_json()
    exit_json = doctor_mod.main(["--json"])
    assert exit_json == 0
    json_out = capsys.readouterr().out
    parsed = json.loads(json_out)
    assert parsed["overall"] == "OK"
    assert parsed["counts"] == {"ok": 1, "warn": 0, "fail": 0}
    assert parsed["results"][0]["id"] == "test.ok"

    # 2. Exit code 1 on WARN
    warn_res = CheckResult(
        id="test.warn",
        title="Test WARN",
        group="test",
        status=CheckStatus.WARN,
        cause="minor warning",
    )
    engine_warn = _FakeDoctorEngine(CheckStatus.WARN, [ok_res, warn_res])
    monkeypatch.setattr(doctor_mod, "build_engine", lambda ctx: engine_warn)

    exit_1 = doctor_mod.main([])
    assert exit_1 == 1

    # 3. Exit code 2 on FAIL
    fail_res = CheckResult(
        id="test.fail",
        title="Test FAIL",
        group="test",
        status=CheckStatus.FAIL,
        cause="critical failure",
    )
    engine_fail = _FakeDoctorEngine(CheckStatus.FAIL, [ok_res, fail_res])
    monkeypatch.setattr(doctor_mod, "build_engine", lambda ctx: engine_fail)

    exit_2 = doctor_mod.main([])
    assert exit_2 == 2

    # 4. Exit code 3 on usage or unknown --only check id
    exit_3_only = doctor_mod.main(["--only", "unknown.check"])
    assert exit_3_only == 3

    exit_3_usage = doctor_mod.main(["--invalid-unrecognized-flag"])
    assert exit_3_usage == 3


def test_cli_filtering_and_quick(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _FakeDoctorEngine(CheckStatus.OK)
    monkeypatch.setattr(doctor_mod, "build_engine", lambda ctx: engine)

    # --quick flag passed to engine
    doctor_mod.main(["--quick"])
    assert engine.last_quick is True

    # --only flag passed to engine
    doctor_mod.main(["--only", "runtime.git", "--only", "runtime.node"])
    assert engine.last_only == ["runtime.git", "runtime.node"]


def test_cli_fix_interactive_and_non_interactive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    applied_fixes: list[str] = []

    def _apply_fix() -> str:
        applied_fixes.append("fixed successfully")
        return "fixed successfully"

    fix = FixAction(
        description="Fix the problem",
        command="fix-command.exe",
        reversible=True,
        apply=_apply_fix,
    )
    res_fixable = CheckResult(
        id="test.fixable",
        title="Fixable problem",
        group="test",
        status=CheckStatus.WARN,
        cause="needs fix",
        fix=fix,
    )
    engine = _FakeDoctorEngine(CheckStatus.WARN, [res_fixable])
    monkeypatch.setattr(doctor_mod, "build_engine", lambda ctx: engine)

    # 1. Non-interactive stdin -> declines fix
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    exit_non_interactive = doctor_mod.main(["--fix"])
    assert exit_non_interactive == 1
    assert len(applied_fixes) == 0
    out_non_interactive = capsys.readouterr().out
    assert "Apply? [y/N]: N (non-interactive)" in out_non_interactive

    # 2. Interactive with 'n' -> declines fix
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    exit_n = doctor_mod.main(["--fix"])
    assert exit_n == 1
    assert len(applied_fixes) == 0
    out_n = capsys.readouterr().out
    assert "SKIPPED: declined" in out_n

    # 3. Interactive with 'y' -> applies fix
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    exit_y = doctor_mod.main(["--fix"])
    assert exit_y == 1
    assert len(applied_fixes) == 1
    out_y = capsys.readouterr().out
    assert "APPLIED: fixed successfully" in out_y


def test_build_default_context(tmp_path: Path) -> None:
    data_dir = tmp_path / "custom_data"
    ctx = doctor_mod.build_default_context(data_dir=data_dir)

    assert ctx.dirs.root == data_dir
    assert ctx.settings is not None
    assert ctx.tech_lock_path.name == "tech-lock.json"
    assert callable(ctx.project_ids)
    assert ctx.project_ids() == ()


def test_induced_fail_and_fix(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    dirs = ensure_data_dirs(data_dir)
    engine = make_engine(dirs.db_path)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)

    # 1. Insert Project row
    with factory() as session:
        proj = Project(
            id="proj_induced_fail",
            name="Induced Fail Project",
            target_repo_path=str(tmp_path / "repo"),
        )
        session.add(proj)
        session.commit()

    # 2. Corrupt event log row in database
    with factory() as session:
        corrupted_event = Event(
            id=1,
            project_id="proj_induced_fail",
            seq=1,
            type="pipeline.started",
            payload_json={"step": "init"},
            prev_hash="0" * 64,
            hash="corrupted_invalid_hash",
            created_at=datetime.now(UTC),
        )
        session.add(corrupted_event)
        session.commit()

    # Run 1: Induced FAIL should exit with code 2
    exit_code_1 = doctor_mod.main(["--data-dir", str(data_dir), "--only", "events.chain"])
    assert exit_code_1 == 2

    # 3. Fix / clean up the corrupted row
    with factory() as session:
        ev = session.query(Event).filter(Event.id == 1).first()
        if ev is not None:
            session.delete(ev)
            session.commit()

    # Run 2: After cleanup the check passes and main exits with 0
    exit_code_2 = doctor_mod.main(["--data-dir", str(data_dir), "--only", "events.chain"])
    assert exit_code_2 == 0


def test_api_doctor_endpoints() -> None:
    token_auth = TokenAuth()
    headers = {"Authorization": f"Bearer {token_auth.token}"}

    res_ok = CheckResult(
        id="os.version",
        title="Windows 11 build",
        group="os",
        status=CheckStatus.OK,
        cause="",
        fix=FixAction(description="upgrade", command="winget upgrade", reversible=True, apply=None),
        data={"internal_key": "secret_data"},
    )
    report = DoctorReport(
        results=(res_ok,),
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
    )

    runner_called_with_quick: bool | None = None

    def fake_runner(quick: bool, only: Sequence[str] | None) -> DoctorReport:
        nonlocal runner_called_with_quick
        runner_called_with_quick = quick
        return report

    router = build_doctor_router(token_auth=token_auth, run_doctor=fake_runner)
    app = create_app(settings=Settings(), token_auth=token_auth, routers=[router])
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # 1. 401 without token
    res_401 = client.get("/api/doctor")
    assert res_401.status_code == 401

    # 2. Happy path JSON shape without apply/data
    res_200 = client.get("/api/doctor", headers=headers)
    assert res_200.status_code == 200
    data = res_200.json()
    assert data["overall"] == "OK"
    assert data["counts"] == {"ok": 1, "warn": 0, "fail": 0}
    assert len(data["results"]) == 1

    r0 = data["results"][0]
    assert r0["id"] == "os.version"
    assert r0["title"] == "Windows 11 build"
    assert r0["group"] == "os"
    assert r0["status"] == "OK"
    assert r0["cause"] == ""
    assert r0["fix_command"] == "winget upgrade"
    assert "apply" not in r0
    assert "data" not in r0

    # 3. Quick filter query parameter
    client.get("/api/doctor?quick=true", headers=headers)
    assert runner_called_with_quick is True

    # 4. Table text endpoint
    res_table = client.get("/api/doctor/table", headers=headers)
    assert res_table.status_code == 200
    assert "text/plain" in res_table.headers["content-type"]
    assert "STATUS" in res_table.text
    assert "os.version" in res_table.text
    assert "Overall: OK" in res_table.text

    # 5. Slow fake runner returning after timeout -> 504 with uniform error body
    def slow_runner(quick: bool, only: Sequence[str] | None) -> DoctorReport:
        time.sleep(0.4)
        return report

    timeout_router = build_doctor_router(
        token_auth=token_auth,
        run_doctor=slow_runner,
        timeout_s=0.2,
    )
    timeout_app = create_app(settings=Settings(), token_auth=token_auth, routers=[timeout_router])
    timeout_client = TestClient(timeout_app, base_url="http://127.0.0.1:8420")

    res_timeout = timeout_client.get("/api/doctor", headers=headers)
    assert res_timeout.status_code == 504
    err = res_timeout.json()
    assert err["error"]["code"] == "DOCTOR_TIMEOUT"
    assert "timed out" in err["error"]["message"]
