"""Offline tests for /api/system/self-update and detached self-update spawning."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.api.system as system_api
from app.bootstrap import RuntimeOverrides, create_production_app
from app.core.auth import TokenAuth
from app.core.config import Settings, ensure_data_dirs
from app.core.flight_log import FlightRecorder
from app.core.winapi import is_windows
from app.main import create_app


def _make_client(
    tmp_path: Path,
    *,
    with_script: bool = True,
    spawner: system_api.SelfUpdateSpawner | None = None,
    pid_checker: Callable[[int], bool] | None = None,
) -> tuple[TestClient, Path, FlightRecorder, str]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    if with_script:
        scripts_dir = repo_root / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (scripts_dir / "apply_update.ps1").write_text("# test stub script\n", encoding="utf-8")
        (scripts_dir / "build_exe.ps1").write_text("# test stub script\n", encoding="utf-8")

    logs_dir = tmp_path / "app_logs"
    recorder = FlightRecorder(logs_dir, session_id="sess-sys")
    auth = TokenAuth()
    router = system_api.build_system_router(
        token_auth=auth,
        repo_root=repo_root,
        flight_recorder=recorder,
        spawner=spawner,
        pid_checker=pid_checker,
    )
    fastapi_app = create_app(settings=Settings(), token_auth=auth, routers=[router])
    return (
        TestClient(fastapi_app, base_url="http://127.0.0.1"),
        repo_root,
        recorder,
        auth.token,
    )


def test_self_update_requires_auth_and_spawns_detached_powershell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    class _FakeProc:
        pid = 98765

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        captured.append({"cmd": cmd, "kwargs": kwargs})
        return _FakeProc()

    monkeypatch.setattr(system_api, "is_windows", lambda: True)
    monkeypatch.setattr(system_api, "is_named_mutex_held", lambda _name: False)
    monkeypatch.setattr(system_api, "is_process_running", lambda _pid: False)
    monkeypatch.setattr(shutil, "which", lambda name: "powershell.exe")
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    client, repo_root, recorder, token = _make_client(tmp_path)
    try:
        unauth = client.post("/api/system/self-update")
        assert unauth.status_code == 401

        resp = client.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 202
        payload = resp.json()
        assert payload["accepted"] is True
        assert payload["pid"] == 98765
        assert Path(payload["script"]) == (repo_root / "scripts" / "apply_update.ps1").resolve()
        assert Path(payload["log_path"]) == (repo_root / "logs" / "self_update.log").resolve()

        assert len(captured) == 1
        cmd = captured[0]["cmd"]
        kwargs = captured[0]["kwargs"]
        assert cmd == [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str((repo_root / "scripts" / "apply_update.ps1").resolve()),
            "-Foreground",
            "-AutoRestart",
        ]
        expected_flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) | int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        assert kwargs["creationflags"] == expected_flags
        assert (kwargs["creationflags"] & int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))) == 0
        assert kwargs["cwd"] == str(repo_root.resolve())
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.STDOUT
        assert kwargs["close_fds"] is True

        log_text = (repo_root / "logs" / "self_update.log").read_text(encoding="utf-8")
        assert "Spawning detached self-update:" in log_text
        assert "-AutoRestart" in log_text

        entries = recorder.list_entries(category="system.self_update")
        assert len(entries) == 1
        assert entries[0].detail["pid"] == 98765
    finally:
        recorder.close()


def test_self_update_optional_no_lock_wait_and_missing_script(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def _custom_spawner(
        cmd: list[str],
        *,
        cwd: Path,
        log_path: Path,
        creationflags: int,
    ) -> int:
        calls.append(cmd)
        return 4242

    monkeypatch.setattr(system_api, "is_windows", lambda: False)
    monkeypatch.setattr(system_api, "is_named_mutex_held", lambda _name: False)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pwsh")

    client, _repo, recorder, token = _make_client(
        tmp_path,
        spawner=_custom_spawner,
        pid_checker=lambda _pid: False,
    )
    try:
        ok = client.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {token}"},
            json={"auto_restart": True, "no_lock_wait": True},
        )
        assert ok.status_code == 202
        assert ok.json()["pid"] == 4242
        assert calls[0][-3:] == ["-Foreground", "-AutoRestart", "-NoLockWait"]
    finally:
        recorder.close()

    missing_client, _missing_repo, missing_rec, missing_token = _make_client(
        tmp_path / "empty", with_script=False
    )
    try:
        missing = missing_client.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {missing_token}"},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"
    finally:
        missing_rec.close()


def test_self_update_rejects_overlapping_run_and_clears_stale_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alive_pids: set[int] = {4242}
    spawns: list[int] = []

    def _spawner(cmd: list[str], *, cwd: Path, log_path: Path, creationflags: int) -> int:
        _ = (cmd, cwd, log_path, creationflags)
        pid = 5000 + len(spawns)
        spawns.append(pid)
        return pid

    monkeypatch.setattr(system_api, "is_named_mutex_held", lambda _name: False)
    monkeypatch.setattr(shutil, "which", lambda _name: "powershell.exe")

    client, repo_root, recorder, token = _make_client(
        tmp_path,
        spawner=_spawner,
        pid_checker=lambda pid: pid in alive_pids,
    )
    try:
        # Active lockfile with live PID -> 409 conflict
        lock_file = repo_root / "logs" / "self_update.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text('{"pid": 4242}\n', encoding="utf-8")

        conflict = client.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "STALE_STATE"
        assert spawns == []

        # Once PID exits, stale lockfile is replaced automatically and update proceeds
        alive_pids.clear()
        resumed = client.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {token}"},
            json={"auto_restart": False},
        )
        assert resumed.status_code == 202
        assert resumed.json()["pid"] == 5000

        # Active OS mutex also triggers 409 even without lockfile
        lock_file.unlink(missing_ok=True)
        monkeypatch.setattr(system_api, "is_named_mutex_held", lambda _name: True)
        mutex_busy = client.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert mutex_busy.status_code == 409
        assert mutex_busy.json()["error"]["code"] == "STALE_STATE"
    finally:
        recorder.close()


def test_self_update_popen_oserror_maps_to_exec_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _failing_popen(*_args: object, **_kwargs: object) -> object:
        raise OSError("Access is denied")

    monkeypatch.setattr(shutil, "which", lambda name: "powershell.exe")
    monkeypatch.setattr(subprocess, "Popen", _failing_popen)

    client, _repo, recorder, token = _make_client(tmp_path)
    try:
        resp = client.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 500
        assert resp.json()["error"]["code"] == "EXEC_ERROR"
    finally:
        recorder.close()


def test_production_app_registers_system_self_update_route(tmp_path: Path) -> None:
    dirs = ensure_data_dirs(tmp_path / "data")
    runtime, prod_app = create_production_app(
        Settings(),
        dirs,
        overrides=RuntimeOverrides(token=TokenAuth().token),
    )
    try:
        paths = prod_app.openapi().get("paths", {})
        assert "/api/system/self-update" in paths
        with TestClient(prod_app, base_url="http://127.0.0.1") as prod_client:
            unauth = prod_client.post("/api/system/self-update")
            assert unauth.status_code == 401
    finally:
        fl = getattr(prod_app.state, "flight_recorder", None)
        if fl is not None:
            fl.close()
        _ = runtime


def test_self_update_lock_race_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(system_api, "is_named_mutex_held", lambda _name: False)
    monkeypatch.setattr(shutil, "which", lambda _name: "powershell.exe")

    # 1. Spawned process exits immediately -> spawning lock is cleaned up (no stale lock)
    def _immediate_exit_spawner(
        cmd: list[str], *, cwd: Path, log_path: Path, creationflags: int
    ) -> int:
        _ = (cmd, cwd, log_path, creationflags)
        return 7101

    client1, repo1, rec1, tok1 = _make_client(
        tmp_path / "case_exit",
        spawner=_immediate_exit_spawner,
        pid_checker=lambda _pid: False,
    )
    try:
        resp = client1.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {tok1}"},
        )
        assert resp.status_code == 202
        assert not (repo1 / "logs" / "self_update.lock").exists()
    finally:
        rec1.close()

    # 2. apply_update.ps1 already updated lock -> backend does not overwrite it
    worker_lock_payload = '{"pid":7202,"state":"running","owner":"apply_update"}\n'

    def _worker_updated_spawner(
        cmd: list[str], *, cwd: Path, log_path: Path, creationflags: int
    ) -> int:
        _ = (cmd, log_path, creationflags)
        (cwd / "logs" / "self_update.lock").write_text(worker_lock_payload, encoding="utf-8")
        return 7202

    client2, repo2, rec2, tok2 = _make_client(
        tmp_path / "case_updated",
        spawner=_worker_updated_spawner,
        pid_checker=lambda pid: pid == 7202,
    )
    try:
        resp = client2.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {tok2}"},
        )
        assert resp.status_code == 202
        assert (repo2 / "logs" / "self_update.lock").read_text(encoding="utf-8") == worker_lock_payload
    finally:
        rec2.close()

    # 3. apply_update.ps1 already finished and removed lock -> backend does not recreate it
    def _worker_removed_spawner(
        cmd: list[str], *, cwd: Path, log_path: Path, creationflags: int
    ) -> int:
        _ = (cmd, log_path, creationflags)
        (cwd / "logs" / "self_update.lock").unlink(missing_ok=True)
        return 7303

    client3, repo3, rec3, tok3 = _make_client(
        tmp_path / "case_removed",
        spawner=_worker_removed_spawner,
        pid_checker=lambda pid: pid == 7303,
    )
    try:
        resp = client3.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {tok3}"},
        )
        assert resp.status_code == 202
        assert not (repo3 / "logs" / "self_update.lock").exists()
    finally:
        rec3.close()

    # 4. Process is still alive and lock untouched -> backend records pid and running state
    def _still_starting_spawner(
        cmd: list[str], *, cwd: Path, log_path: Path, creationflags: int
    ) -> int:
        _ = (cmd, cwd, log_path, creationflags)
        return 7404

    client4, repo4, rec4, tok4 = _make_client(
        tmp_path / "case_running",
        spawner=_still_starting_spawner,
        pid_checker=lambda pid: pid == 7404,
    )
    try:
        resp = client4.post(
            "/api/system/self-update",
            headers={"Authorization": f"Bearer {tok4}"},
        )
        assert resp.status_code == 202
        lock_data = json.loads((repo4 / "logs" / "self_update.lock").read_text(encoding="utf-8"))
        assert lock_data["pid"] == 7404
        assert lock_data["state"] == "running"
    finally:
        rec4.close()


def test_default_spawn_detached_executes_windows_powershell(tmp_path: Path) -> None:
    if not is_windows():
        return
    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
    assert ps_exe is not None

    log_path = tmp_path / "logs" / "self_update.log"
    sentinel = "GLADRON_DETACHED_PS_OK_7B07"
    cmd = [
        ps_exe,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        f"Write-Output '{sentinel}'",
    ]
    pid = system_api._default_spawn_detached(
        cmd,
        cwd=tmp_path,
        log_path=log_path,
        creationflags=system_api.detached_creation_flags(),
    )
    assert pid > 0

    deadline = time.monotonic() + 15.0
    log_text = ""
    while time.monotonic() < deadline:
        if log_path.is_file():
            log_text = log_path.read_text(encoding="utf-8")
            if sentinel in log_text:
                break
        time.sleep(0.05)

    assert sentinel in log_text
