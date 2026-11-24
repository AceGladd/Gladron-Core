"""Tests for launcher single-instance mutex, browser window, system tray, and shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, cast

import pytest
import uvicorn
from fastapi import FastAPI
from PIL import Image

from app.bootstrap import Runtime, RuntimeOverrides, create_production_app
from app.core.auth import TokenAuth
from app.core.config import DataDirs, Settings, ensure_data_dirs
from app.core.enums import RunState
from app.core.errors import ValidationFailure
from app.core.winapi import NamedMutex
from app.launcher import (
    APP_ICON_NAME,
    ShutdownCoordinator,
    build_panel_url,
    build_window_command,
    ensure_app_icon,
    find_app_browser,
    open_panel,
    run,
    start_window_styling,
)
from app.notify.tray import (
    COLOR_MAP,
    StateWatcher,
    TrayController,
    aggregate_color,
    make_icon_image,
)

# --- 1. find_app_browser tests ---


def test_find_app_browser_order_edge_path() -> None:
    def fake_which(cmd: str) -> str | None:
        return r"C:\Windows\System32\msedge.exe" if cmd == "msedge" else None

    res = find_app_browser(env={}, which=fake_which, exists=lambda _: False)
    assert res == Path(r"C:\Windows\System32\msedge.exe")


def test_find_app_browser_order_edge_program_files(tmp_path: Path) -> None:
    edge_exe = tmp_path / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge_exe.parent.mkdir(parents=True, exist_ok=True)
    edge_exe.write_text("edge", encoding="utf-8")

    env = {"ProgramFiles(x86)": str(tmp_path)}
    res = find_app_browser(env=env, which=lambda _: None, exists=Path.exists)
    assert res == edge_exe


def test_find_app_browser_order_chrome_fallback(tmp_path: Path) -> None:
    def fake_which(cmd: str) -> str | None:
        return r"C:\Apps\chrome.exe" if cmd == "chrome" else None

    res = find_app_browser(env={}, which=fake_which, exists=lambda _: False)
    assert res == Path(r"C:\Apps\chrome.exe")


def test_find_app_browser_none_found() -> None:
    res = find_app_browser(env={}, which=lambda _: None, exists=lambda _: False)
    assert res is None


# --- 2. build_window_command & build_panel_url tests ---


def test_build_window_command_valid(tmp_path: Path) -> None:
    browser = tmp_path / "msedge.exe"
    profile = tmp_path / "profile"
    cmd = build_window_command(browser, "http://127.0.0.1:8000/#token=secret", profile)
    assert cmd == [
        str(browser),
        "--app=http://127.0.0.1:8000/#token=secret",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--window-size=1440,900",
    ]


def test_build_window_command_rejects_non_loopback(tmp_path: Path) -> None:
    browser = tmp_path / "msedge.exe"
    profile = tmp_path / "profile"
    with pytest.raises(ValidationFailure, match=re.escape("URL must start with 'http://127.0.0.1:'")):
        build_window_command(browser, "http://example.com:8000/", profile)


def test_build_panel_url() -> None:
    url = build_panel_url(8080, "test_token_123", "/")
    assert url == "http://127.0.0.1:8080/#token=test_token_123"

    url_mini = build_panel_url(8080, "test_token_123", "/mini")
    assert url_mini == "http://127.0.0.1:8080/mini#token=test_token_123"


def test_ensure_app_icon_generates_all_sizes(tmp_path: Path) -> None:
    icon = ensure_app_icon(tmp_path)
    assert icon.name == APP_ICON_NAME
    assert icon.is_file()
    with Image.open(icon) as image:
        sizes = image.info.get("sizes", set())
    assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= set(sizes)
    # Idempotent: the same file is reused.
    assert ensure_app_icon(tmp_path) == icon


class _SyncThread(threading.Thread):
    def start(self) -> None:
        self.run()


def test_window_styling_thread_calls_native_functions(tmp_path: Path) -> None:
    icon = tmp_path / "gladron.ico"
    icon.write_bytes(b"icon")
    observed: dict[str, Any] = {}

    def fake_find(title: str, timeout_s: float) -> int:
        observed["find"] = (title, timeout_s)
        return 4242

    def fake_dark(hwnd: int, rgb: tuple[int, int, int] | None) -> bool:
        observed["dark"] = (hwnd, rgb)
        return True

    def fake_icon(hwnd: int, path: Path) -> bool:
        observed["icon"] = (hwnd, path)
        return True

    thread = start_window_styling(
        tmp_path,
        icon_path=icon,
        find_window=fake_find,
        apply_dark=fake_dark,
        apply_icon=fake_icon,
        thread_factory=_SyncThread,
    )
    assert thread.name == "GladronWindowStyler"
    assert observed["find"] == ("Gladron Core", 10.0)
    assert observed["dark"] == (4242, (16, 20, 28))
    assert observed["icon"] == (4242, icon)


# --- 3. open_panel tests ---


def test_open_panel_browser_app_window(tmp_path: Path) -> None:
    edge = tmp_path / "edge.exe"
    edge.write_text("bin", encoding="utf-8")
    spawn_cmds: list[list[str]] = []
    defaults: list[str] = []

    def _fake_open(u: str) -> bool:
        defaults.append(u)
        return True

    res = open_panel(
        "http://127.0.0.1:9000/#token=xyz",
        env={},
        profile_dir=tmp_path / "p",
        spawn=lambda c: spawn_cmds.append(list(c)),
        open_default=_fake_open,
    )
    # When no browser is found with empty env, defaults to default browser
    assert res == "default-browser"
    assert len(defaults) == 1

    # Now with browser on path
    from unittest.mock import patch

    with patch("app.launcher.find_app_browser", return_value=edge):
        res3 = open_panel(
            "http://127.0.0.1:9000/#token=xyz",
            env={},
            profile_dir=tmp_path / "p",
            spawn=lambda c: spawn_cmds.append(list(c)),
            open_default=_fake_open,
        )
        assert res3 == "app-window"
        assert len(spawn_cmds) == 1
        assert spawn_cmds[0][0] == str(edge)
        assert "--app=http://127.0.0.1:9000/#token=xyz" in spawn_cmds[0]


# --- 4. ShutdownCoordinator tests ---


def test_shutdown_coordinator_runs_once_and_reports_failures() -> None:
    executed: list[str] = []

    def s1() -> None:
        executed.append("s1")
        raise OSError("s1 failed")

    def s2() -> None:
        executed.append("s2")

    def s3() -> None:
        executed.append("s3")
        raise RuntimeError("s3 failed")

    coord = ShutdownCoordinator([("step1", s1), ("step2", s2), ("step3", s3)])
    failed = coord.run()
    assert failed == ["step1", "step3"]
    assert executed == ["s1", "s2", "s3"]

    # Second call is a no-op
    second_failed = coord.run()
    assert second_failed == []
    assert executed == ["s1", "s2", "s3"]


# --- 5. aggregate_color & make_icon_image tests ---


def test_aggregate_color_table_all_states() -> None:
    assert aggregate_color([]) == "grey"

    for state in RunState:
        color = aggregate_color([state])
        if state in {
            RunState.HALTED_MAX_ATTEMPTS,
            RunState.HALTED_STALLED,
            RunState.HALTED_POLICY,
            RunState.BLOCKED_INFRA,
        }:
            assert color == "red"
        elif state in {
            RunState.VERIFYING,
            RunState.DIAGNOSING,
            RunState.AWAITING_DECISION,
            RunState.AWAITING_APPROVAL,
            RunState.PAUSED,
            RunState.INCEPTION,
        }:
            assert color == "yellow"
        elif state in {
            RunState.PREPARING,
            RunState.DISPATCHED,
            RunState.WORKING,
        }:
            assert color == "green"
        elif state in {
            RunState.IDLE,
            RunState.COMPLETED,
            RunState.ABORTED,
        }:
            assert color == "grey"
        else:
            pytest.fail(f"Uncovered RunState enum value in test table: {state}")

    # Priority check: red > yellow > green > grey
    assert (
        aggregate_color([RunState.IDLE, RunState.WORKING, RunState.PAUSED, RunState.BLOCKED_INFRA])
        == "red"
    )
    assert aggregate_color([RunState.IDLE, RunState.WORKING, RunState.PAUSED]) == "yellow"
    assert aggregate_color([RunState.IDLE, RunState.WORKING]) == "green"


def test_make_icon_image_pixel_colors() -> None:
    for color in ["green", "yellow", "red", "grey"]:
        img = make_icon_image(color, size=64)  # type: ignore[arg-type]  # literal str test
        assert img.size == (64, 64)
        # Transparent corner
        corner = img.getpixel((0, 0))
        assert isinstance(corner, tuple)
        assert corner[3] == 0
        # Center has design-token color
        center = img.getpixel((32, 32))
        assert isinstance(center, tuple)
        assert center == COLOR_MAP[color]  # type: ignore[index]  # literal str test


# --- 6. StateWatcher tests ---


def test_state_watcher_run_once_only_fires_on_change() -> None:
    events: list[str] = []
    current_states = [RunState.IDLE]
    watcher = StateWatcher(lambda: current_states, events.append)

    assert watcher.run_once() == "grey"
    assert events == ["grey"]

    # No change -> no event
    assert watcher.run_once() == "grey"
    assert events == ["grey"]

    # State changes to WORKING -> green
    current_states = [RunState.WORKING]
    assert watcher.run_once() == "green"
    assert events == ["grey", "green"]


# --- 7. TrayController tests ---


def test_tray_controller_interactions() -> None:
    clock_time = 100.0
    opened: list[str] = []
    paused: list[bool] = []
    stopped: list[bool] = []
    quitted: list[bool] = []

    controller = TrayController(
        open_panel=opened.append,
        pause_all=lambda: paused.append(True),
        stop_all=lambda: stopped.append(True),
        quit=lambda: quitted.append(True),
        read_states=lambda: [RunState.IDLE],
        clock=lambda: clock_time,
    )

    # Menu labels
    labels = [item.text for item in controller.items]
    assert labels == ["Open panel", "Pause all", "Emergency stop all", "Quit"]

    # Left click opens /mini
    controller.on_left_click()
    assert opened == ["/mini"]
    controller.items[0](None)
    assert opened == ["/mini", "/mini"]

    # Pause all
    controller.items[1](None)
    assert paused == [True]

    # Emergency stop two-step
    controller.items[2](None)  # 1st click
    assert stopped == []
    assert controller.items[2].text == "Click again within 5 s to STOP ALL"

    clock_time += 2.0  # inside 5s
    controller.items[2](None)  # 2nd click
    assert stopped == [True]
    assert controller.items[2].text == "Emergency stop all"

    # Emergency stop expire
    controller.items[2](None)  # arm
    assert controller.items[2].text == "Click again within 5 s to STOP ALL"
    clock_time += 6.0  # > 5s elapsed
    assert controller.items[2].text == "Emergency stop all"
    # Clicking now disarms expired and re-arms
    controller.items[2](None)
    assert len(stopped) == 1
    assert controller.items[2].text == "Click again within 5 s to STOP ALL"

    # Quit
    controller.items[3](None)
    assert quitted == [True]


def test_tray_controller_raising_callbacks_logged_and_do_not_escape(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock_time = 100.0

    def raise_err() -> None:
        raise RuntimeError("boom")

    controller = TrayController(
        open_panel=lambda _: raise_err(),
        pause_all=raise_err,
        stop_all=raise_err,
        quit=raise_err,
        read_states=lambda: [RunState.IDLE],
        clock=lambda: clock_time,
    )

    with caplog.at_level(logging.WARNING):
        controller.items[0](None)
        controller.items[1](None)
        controller.items[2](None)  # arm
        clock_time += 1.0
        controller.items[2](None)  # confirm stop_all (raises)
        controller.items[3](None)  # quit (raises)

    assert "Tray callback open_panel failed (RuntimeError)" in caplog.text
    assert "Tray callback pause_all failed (RuntimeError)" in caplog.text
    assert "Tray callback stop_all failed (RuntimeError)" in caplog.text
    assert "Tray callback quit failed (RuntimeError)" in caplog.text


# --- 8. NamedMutex tests ---


@pytest.mark.windows_only
def test_named_mutex_single_instance_locking() -> None:
    name = f"Local\\GladronTest_{uuid.uuid4().hex[:8]}"
    m1 = NamedMutex(name)
    m2 = NamedMutex(name)
    try:
        assert m1.acquire() is True
        assert m2.acquire() is False
        m1.release()
        assert m2.acquire() is True
    finally:
        m1.release()
        m2.release()


def test_named_mutex_invalid_name() -> None:
    with pytest.raises(ValueError, match="Invalid mutex name"):
        NamedMutex("invalid_without_prefix")
    with pytest.raises(ValueError, match="Invalid mutex name"):
        NamedMutex("Local/")
    with pytest.raises(ValueError, match="Invalid mutex name"):
        NamedMutex(f"Local\\{'a' * 105}")


@pytest.mark.windows_only
def test_named_mutex_context_manager() -> None:
    name = f"Local\\GladronCtx_{uuid.uuid4().hex[:8]}"
    with NamedMutex(name) as m:
        assert m.acquired
    # After exit, another mutex with same name acquires
    with NamedMutex(name) as m2:
        assert m2.acquired


# --- 9. Launcher run() full flow tests ---


class _FakeMutex(NamedMutex):
    def __init__(self, should_acquire: bool = True, on_release: Any = None) -> None:
        self._name = r"Local\FakeMutex"
        self._handle = 0
        self._acquired = False
        self._should_acquire = should_acquire
        self._on_release = on_release

    def acquire(self) -> bool:
        self._acquired = self._should_acquire
        return self._should_acquire

    def release(self) -> None:
        self._acquired = False
        if self._on_release is not None:
            self._on_release()


class _FakeTray(TrayController):
    def __init__(self, **kwargs: Any) -> None:
        self._quit_cb = kwargs.get("quit")
        self.was_stopped = False
        self.on_stop: Any = kwargs.get("on_stop")

    def run(self) -> None:
        if self._quit_cb is not None:
            self._quit_cb()

    def stop(self) -> None:
        self.was_stopped = True
        if self.on_stop is not None:
            self.on_stop()


def test_launcher_run_second_instance_exits_zero_quietly(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.launcher.find_top_window", lambda *_args, **_kwargs: None)
    fake_mutex = _FakeMutex(should_acquire=False)
    exit_code = run(["--no-window", "--no-tray"], mutex_factory=lambda _: fake_mutex)
    assert exit_code == 0
    assert capsys.readouterr().err == ""


def test_launcher_run_second_instance_focuses_existing_window(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.launcher.find_top_window", lambda *_args, **_kwargs: 4242)
    focused: list[int] = []

    def _focus(hwnd: int) -> bool:
        focused.append(hwnd)
        return True

    monkeypatch.setattr("app.launcher.focus_window", _focus)
    exit_code = run(
        ["--no-window", "--no-tray"],
        mutex_factory=lambda _: _FakeMutex(should_acquire=False),
    )
    assert exit_code == 0
    assert focused == [4242]
    assert capsys.readouterr().err == ""


def test_launcher_pythonw_without_stderr_does_not_crash(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("app.launcher.find_top_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sys, "stderr", None)
    with caplog.at_level(logging.INFO):
        exit_code = run(
            ["--no-window", "--no-tray"],
            mutex_factory=lambda _: _FakeMutex(should_acquire=False),
        )
    assert exit_code == 0
    assert "Gladron is already running" in caplog.text


def test_uvicorn_config_accepts_none_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    config = uvicorn.Config(
        app=FastAPI(),
        host="127.0.0.1",
        port=0,
        log_level="warning",
        log_config=None,
    )
    assert config.log_config is None


def test_launcher_crash_writes_redacted_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "crash-data"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))

    def exploding_factory(_settings: Settings, _dirs: DataDirs) -> tuple[Runtime, FastAPI]:
        raise RuntimeError("boom during runtime build")

    exit_code = run(
        ["--no-window", "--no-tray"],
        runtime_factory=exploding_factory,
        mutex_factory=lambda _: _FakeMutex(True),
    )
    assert exit_code == 5
    crash_file = data_dir / "logs" / "launcher-crash.txt"
    assert crash_file.is_file()
    crash_text = crash_file.read_text(encoding="utf-8")
    assert "RuntimeError: boom during runtime build" in crash_text


def test_launcher_configures_logging_without_console_for_pythonw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "pythonw-data"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))
    calls: list[bool] = []

    def fake_configure(logs_dir: Path, *, console: bool = True) -> None:
        assert logs_dir == data_dir / "logs"
        calls.append(console)

    def exploding_factory(_settings: Settings, _dirs: DataDirs) -> tuple[Runtime, FastAPI]:
        raise RuntimeError("expected failure")

    monkeypatch.setattr("app.launcher.configure_logging", fake_configure)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "stdout", None)

    exit_code = run(
        ["--no-window", "--no-tray"],
        runtime_factory=exploding_factory,
        mutex_factory=lambda _: _FakeMutex(True),
    )

    assert exit_code == 5
    assert calls == [False]


def test_launcher_run_happy_path_shutdown_order_and_no_token_leak(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    recording: list[str] = []
    token_secret = "DISTINCTIVE_SECRET_TOKEN_4242_1234567890_ABCD"

    # Fake FastAPI app with health endpoint
    fake_app = FastAPI()

    @fake_app.get("/api/health")
    def _health() -> dict[str, bool]:
        return {"ok": True}

    fake_auth = TokenAuth(token_secret)

    def _on_server_exit() -> None:
        recording.append("server exit")

    class _TrackingServer(uvicorn.Server):
        def __setattr__(self, name: str, value: Any) -> None:
            if name == "should_exit" and value is True:
                _on_server_exit()
            super().__setattr__(name, value)

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = fake_auth
            self.dirs = ensure_data_dirs(tmp_path)

        def shutdown(self) -> None:
            recording.append("runtime shutdown")

    fake_rt = _FakeRuntime()

    def fake_runtime_factory(
        settings: Settings, dirs: DataDirs
    ) -> tuple[Runtime, FastAPI]:
        return cast(tuple[Runtime, FastAPI], (fake_rt, fake_app))

    fake_mutex = _FakeMutex(
        should_acquire=True,
        on_release=lambda: recording.append("mutex release"),
    )

    from unittest.mock import patch

    with patch("app.launcher.uvicorn.Server", _TrackingServer):
        exit_code = run(
            ["--port", "0"],
            runtime_factory=fake_runtime_factory,
            mutex_factory=lambda _: fake_mutex,
            tray_factory=lambda **kw: _FakeTray(on_stop=lambda: recording.append("tray stop"), **kw),
            spawn=lambda _: None,
            window_styler=lambda _dir: None,
        )

    assert exit_code == 0
    # Verify exact shutdown order: tray stop -> server exit -> runtime shutdown -> mutex release
    assert recording == [
        "tray stop",
        "server exit",
        "runtime shutdown",
        "mutex release",
    ]

    # Verify token never leaked in capsys or caplog
    captured = capsys.readouterr()
    assert token_secret not in captured.out
    assert token_secret not in captured.err
    assert token_secret not in caplog.text


def test_launcher_run_no_window_skips_open_panel(tmp_path: Path) -> None:
    fake_app = FastAPI()

    @fake_app.get("/api/health")
    def _health() -> dict[str, bool]:
        return {"ok": True}

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth("valid_length_token_1234567890_abcdefghij")
            self.dirs = ensure_data_dirs(tmp_path)
            self.was_shutdown = False

        def shutdown(self) -> None:
            self.was_shutdown = True

    spawn_calls: list[list[str]] = []

    exit_code = run(
        ["--port", "0", "--no-window"],
        runtime_factory=lambda s, d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
        tray_factory=lambda **kw: _FakeTray(**kw),
        spawn=lambda c: spawn_calls.append(list(c)),
    )

    assert exit_code == 0
    assert len(spawn_calls) == 0


def test_launcher_run_no_tray_waits_on_event(tmp_path: Path) -> None:
    fake_app = FastAPI()

    @fake_app.get("/api/health")
    def _health() -> dict[str, bool]:
        return {"ok": True}

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth("valid_length_token_1234567890_abcdefghij")
            self.dirs = ensure_data_dirs(tmp_path)
            self.was_shutdown = False

        def shutdown(self) -> None:
            self.was_shutdown = True

    exit_event = threading.Event()
    # Timer sets event shortly after health starts
    timer = threading.Timer(0.2, exit_event.set)
    timer.start()

    exit_code = run(
        ["--port", "0", "--no-window", "--no-tray"],
        runtime_factory=lambda s, d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
        exit_event=exit_event,
    )

    assert exit_code == 0


def test_launcher_run_health_timeout_exit_4(tmp_path: Path) -> None:
    # App has no /api/health endpoint -> poll times out
    fake_app = FastAPI()

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth("valid_length_token_1234567890_abcdefghij")
            self.dirs = ensure_data_dirs(tmp_path)
            self.was_shutdown = False

        def shutdown(self) -> None:
            self.was_shutdown = True

    time_box = [0.0]

    def fast_sleep(s: float) -> None:
        time_box[0] += 5.0

    from unittest.mock import patch

    with patch("time.monotonic", side_effect=lambda: time_box[0]):
        exit_code = run(
            ["--port", "0", "--no-window", "--no-tray"],
            runtime_factory=lambda s, d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
            mutex_factory=lambda _: _FakeMutex(True),
            sleep=fast_sleep,
        )

    assert exit_code == 4


def test_launcher_run_no_browser_skips_open_panel_and_default_browser(tmp_path: Path) -> None:
    fake_app = FastAPI()

    @fake_app.get("/api/health")
    def _health() -> dict[str, bool]:
        return {"ok": True}

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth("valid_length_token_1234567890_abcdefghij")
            self.dirs = ensure_data_dirs(tmp_path)

        def shutdown(self) -> None:
            return None

    spawn_calls: list[list[str]] = []
    default_calls: list[str] = []

    def _fake_open_default(url: str) -> bool:
        default_calls.append(url)
        return True

    exit_code = run(
        ["--port", "0", "--no-browser"],
        runtime_factory=lambda s, d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
        tray_factory=lambda **kw: _FakeTray(**kw),
        spawn=lambda c: spawn_calls.append(list(c)),
        open_default=_fake_open_default,
    )

    assert exit_code == 0
    assert spawn_calls == []
    assert default_calls == []


def test_launcher_run_emit_ready_json_and_flushes_flight_recorder(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    token_secret = "ready_json_test_token_1234567890_abcdefgh"
    fake_app = FastAPI()

    @fake_app.get("/api/health")
    def _health() -> dict[str, bool]:
        return {"ok": True}

    shutdown_reasons: list[str] = []

    class _FakeFlightRecorder:
        def write_shutdown_report(self, *, reason: str) -> None:
            shutdown_reasons.append(reason)

    fake_app.state.flight_recorder = _FakeFlightRecorder()

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth(token_secret)
            self.dirs = ensure_data_dirs(tmp_path)

        def shutdown(self) -> None:
            return None

    exit_code = run(
        ["--port", "0", "--no-browser", "--emit-ready-json"],
        runtime_factory=lambda s, d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
        tray_factory=lambda **kw: _FakeTray(**kw),
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    ready_lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(ready_lines) == 1
    payload = json.loads(ready_lines[0])
    assert payload["event"] == "gladron.ready"
    assert isinstance(payload["port"], int)
    assert payload["port"] > 0
    assert payload["health_url"] == f"http://127.0.0.1:{payload['port']}/api/health"
    assert payload["panel_url"] == f"http://127.0.0.1:{payload['port']}/#token={token_secret}"
    assert shutdown_reasons == ["launcher_shutdown"]


def test_launcher_exit_on_stdin_eof_runs_lifespan_without_cross_loop_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Closing stdin with --exit-on-stdin-eof triggers clean lifespan teardown & report."""
    data_dir = tmp_path / "graceful-data"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")

    # Simulate parent process holding stdin open briefly, then sending "shutdown\n" and closing
    class _PipeReader:
        def __init__(self) -> None:
            self._calls = 0

        def readline(self) -> str:
            self._calls += 1
            if self._calls == 1:
                threading.Event().wait(0.2)
                return "shutdown\n"
            return ""

    monkeypatch.setattr(sys, "stdin", _PipeReader())
    orig_stop_loops: list[asyncio.AbstractEventLoop] = []

    def _prod_factory(settings: Settings, dirs: DataDirs) -> tuple[Runtime, FastAPI]:
        rt, prod_app = create_production_app(
            settings,
            dirs,
            overrides=RuntimeOverrides(frontend_dist=dist_dir),
        )
        orig_stop_all = rt.orchestrator.stop_all

        async def _checked_stop_all() -> None:
            orig_stop_loops.append(asyncio.get_running_loop())
            await orig_stop_all()

        monkeypatch.setattr(rt.orchestrator, "stop_all", _checked_stop_all)
        return rt, prod_app

    with caplog.at_level(logging.WARNING):
        exit_code = run(
            ["--port", "0", "--no-browser", "--no-tray", "--exit-on-stdin-eof"],
            runtime_factory=_prod_factory,
            mutex_factory=lambda _: _FakeMutex(True),
        )

    assert exit_code == 0
    assert len(orig_stop_loops) == 1
    assert "attached to a different loop" not in caplog.text
    report_md = data_dir / "logs" / "last-session-report.md"
    assert report_md.is_file()
    assert "lifespan_shutdown" in report_md.read_text(encoding="utf-8")


def test_launcher_stdin_control_survives_eof_until_explicit_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With --stdin-control, bare EOF leaves backend alive while explicit shutdown exits."""
    import io
    import time

    data_dir = tmp_path / "data_stdin_ctrl"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))
    dirs = ensure_data_dirs(data_dir)
    fake_app = FastAPI()

    @fake_app.get("/api/health")
    def _health() -> dict[str, str]:
        return {"status": "ok"}

    class _Rt:
        def __init__(self) -> None:
            self.dirs = dirs
            self.token_auth = TokenAuth("t" * 32)

        def shutdown(self) -> None:
            return None

    class _FakeServer:
        def __init__(self, _cfg: object) -> None:
            self.should_exit = False
            self.servers: list[object] = []

        def run(self) -> None:
            while not self.should_exit:
                time.sleep(0.01)

    monkeypatch.setattr("app.launcher.uvicorn.Server", _FakeServer)
    monkeypatch.setattr("app.launcher._check_health", lambda _p: True)

    # 1. Bare EOF under --stdin-control must NOT set exit_event
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    exit_event = threading.Event()
    eof_survived = {"ok": False}

    def _check_and_stop() -> None:
        time.sleep(0.1)
        eof_survived["ok"] = not exit_event.is_set()
        exit_event.set()

    watchdog = threading.Thread(target=_check_and_stop, daemon=True)
    watchdog.start()
    code_eof = run(
        ["--port", "0", "--no-browser", "--no-tray", "--stdin-control"],
        runtime_factory=lambda _s, _d: cast(tuple[Runtime, FastAPI], (_Rt(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
        exit_event=exit_event,
    )
    watchdog.join(timeout=2.0)
    assert code_eof == 0
    assert eof_survived["ok"] is True

    # 2. Explicit "shutdown\n" command DOES trigger exit cleanly
    monkeypatch.setattr(sys, "stdin", io.StringIO("shutdown\n"))
    code_cmd = run(
        ["--port", "0", "--no-browser", "--no-tray", "--stdin-control"],
        runtime_factory=lambda _s, _d: cast(tuple[Runtime, FastAPI], (_Rt(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
    )
    assert code_cmd == 0


def test_static_logo_ico_routes_and_zed_stage_skip(tmp_path: Path) -> None:
    """Static router serves gladron_core_logo.png + .ico, and stage_assets skips missing assets_zed."""
    import importlib.util

    from PIL import Image
    from starlette.testclient import TestClient

    from app.api.static import build_static_router
    from app.main import create_app

    repo_scripts = Path(__file__).resolve().parents[2] / "scripts"
    ico_spec = importlib.util.spec_from_file_location("generate_ico", repo_scripts / "generate_ico.py")
    stage_spec = importlib.util.spec_from_file_location(
        "stage_zed_assets",
        repo_scripts / "stage_zed_assets.py",
    )
    assert ico_spec is not None and ico_spec.loader is not None
    assert stage_spec is not None and stage_spec.loader is not None
    ico_mod = importlib.util.module_from_spec(ico_spec)
    stage_mod = importlib.util.module_from_spec(stage_spec)
    ico_spec.loader.exec_module(ico_mod)
    stage_spec.loader.exec_module(stage_mod)
    generate_icon = ico_mod.generate_icon
    stage_assets = stage_mod.stage_assets

    dist = tmp_path / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")

    # Generate valid PNG and ICO assets inside dist
    logo_png = dist / "gladron_core_logo.png"
    img = Image.new("RGBA", (64, 64), (239, 68, 68, 255))
    img.save(logo_png, format="PNG")
    ico_path = tmp_path / "gladron.ico"
    generate_icon(ico_path, logo_path=logo_png)
    assert ico_path.is_file()
    (dist / "favicon.ico").write_bytes(ico_path.read_bytes())

    app = create_app(
        settings=Settings(),
        token_auth=TokenAuth("s" * 32),
        routers=[build_static_router(dist)],
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        png_res = client.get("/gladron_core_logo.png")
        assert png_res.status_code == 200
        assert "image/png" in png_res.headers["content-type"]

        fav_res = client.get("/favicon.ico")
        assert fav_res.status_code == 200
        assert "icon" in fav_res.headers["content-type"].lower()

        gladron_ico_res = client.get("/gladron.ico")
        assert gladron_ico_res.status_code == 200

    # stage_assets succeeds when assets_zed/ is removed if manifest.json is already staged
    staged_zed = tmp_path / "staged_zed"
    staged_zed.mkdir(parents=True)
    (staged_zed / "manifest.json").write_text('{"themes": [], "icons": []}', encoding="utf-8")
    manifest = stage_assets(
        source_dir=tmp_path / "nonexistent_assets_zed",
        dest_dir=staged_zed,
    )
    assert manifest == {"themes": [], "icons": []}
    assert (staged_zed / "manifest.json").is_file()

    vendor_assets = tmp_path / "vendor_assets"
    for _category, source_path, _destination in stage_mod.ASSET_SPECS:
        source = vendor_assets / source_path
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"font fixture")

    for category, filename in (("icons", "ai.svg"), ("sounds", "agent_done.wav")):
        vendor_file = vendor_assets / category / filename
        vendor_file.parent.mkdir(parents=True, exist_ok=True)
        vendor_file.write_bytes(b"upstream fixture")
        replacement = staged_zed / category / filename
        replacement.parent.mkdir(parents=True, exist_ok=True)
        replacement.write_bytes(b"release fixture")

    manifest = stage_assets(source_dir=vendor_assets, dest_dir=staged_zed)
    for category, filename in (("icons", "ai.svg"), ("sounds", "agent_done.wav")):
        assert (staged_zed / category / filename).read_bytes() == b"release fixture"
        assert manifest[category][f"{category}/{filename}"]["size_bytes"] == len(b"release fixture")


def test_launcher_runtime_shutdown_handles_closed_loop_orchestrator_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_runtime_shutdown cancels orchestrator tasks across loops without cross-loop RuntimeError."""
    import contextlib
    from types import SimpleNamespace

    from fastapi import FastAPI

    from app.core.orchestrator import Orchestrator
    from app.launcher import resolve_mutex_name

    # Isolated GLADRON_DATA_DIR & explicit GLADRON_SINGLE_INSTANCE_MUTEX override
    assert resolve_mutex_name({"GLADRON_SINGLE_INSTANCE_MUTEX": r"Local\Custom_1"}) == r"Local\Custom_1"
    data_mutex = resolve_mutex_name({"GLADRON_DATA_DIR": str(tmp_path / "isolated_data")})
    assert data_mutex.startswith(r"Local\GladronCoreSingleInstance_")

    other_loop = asyncio.new_event_loop()

    async def _sleep_forever() -> None:
        await asyncio.sleep(60.0)

    async def _spawn_task() -> asyncio.Task[None]:
        return asyncio.create_task(_sleep_forever())

    created_task = other_loop.run_until_complete(_spawn_task())
    try:
        fake_services = cast(Any, SimpleNamespace())
        fake_halt = cast(Any, SimpleNamespace())
        orch = Orchestrator(fake_services, fake_halt)
        runner = orch.runner("p1")
        runner._task = created_task

        class _FakeServer:
            def __init__(self, _config: object) -> None:
                self.should_exit = False
                self.servers: list[object] = []

            def run(self) -> None:
                return None

        fake_app = FastAPI()
        fake_app.state._lifespan_shutdown_done = False
        fake_rt = SimpleNamespace(orchestrator=orch, token_auth=TokenAuth("t" * 32))

        done_evt = threading.Event()
        done_evt.set()
        data_dir = tmp_path / "launcher_data"
        monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))
        monkeypatch.setattr("app.launcher.uvicorn.Server", _FakeServer)
        monkeypatch.setattr("app.launcher._check_health", lambda _p: True)

        code = run(
            ["--port", "0", "--no-browser", "--no-tray"],
            runtime_factory=lambda _s, _d: cast(tuple[Runtime, FastAPI], (fake_rt, fake_app)),
            mutex_factory=lambda _: _FakeMutex(True),
            exit_event=done_evt,
        )
        assert code == 0
        assert runner._task is None
    finally:
        if not created_task.done():
            created_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            other_loop.run_until_complete(created_task)
        other_loop.close()


def test_launcher_early_stdin_shutdown_aborts_health_wait_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An early 'shutdown\\n' on stdin during health-check startup exits 0 promptly."""
    import io
    import time

    data_dir = tmp_path / "early_shutdown_data"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))
    monkeypatch.setattr(sys, "stdin", io.StringIO("shutdown\n"))

    # Health check never becomes ready; without early watcher this would wait 15s and exit 4.
    monkeypatch.setattr("app.launcher._check_health", lambda _p: False)

    shutdown_called = False

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth("early_shutdown_token_1234567890_ab")

        def shutdown(self) -> None:
            nonlocal shutdown_called
            shutdown_called = True

    class _FakeServer:
        def __init__(self, _config: object) -> None:
            self.should_exit = False
            self.servers: list[object] = []

        def run(self) -> None:
            return None

    monkeypatch.setattr("app.launcher.uvicorn.Server", _FakeServer)
    fake_app = FastAPI()

    t0 = time.monotonic()
    exit_code = run(
        ["--port", "0", "--no-browser", "--no-tray", "--stdin-control"],
        runtime_factory=lambda _s, _d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
    )
    elapsed = time.monotonic() - t0

    assert exit_code == 0
    assert shutdown_called is True
    assert elapsed < 3.0


def test_launcher_server_exit_triggers_ws_shutdown_before_uvicorn_should_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_server_exit must trigger app.state.ws_shutdown before setting server.should_exit = True."""
    data_dir = tmp_path / "ws_order_data"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))
    monkeypatch.setattr("app.launcher._check_health", lambda _p: True)

    order: list[str] = []

    class _FakeWsShutdown:
        def trigger(self) -> None:
            order.append("ws_shutdown")

    class _FakeServer:
        def __init__(self, _config: object) -> None:
            self._should_exit = False
            self.servers: list[object] = []

        @property
        def should_exit(self) -> bool:
            return self._should_exit

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self._should_exit = value
            if value:
                order.append("server_should_exit")

        def run(self) -> None:
            return None

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth("ws_order_token_1234567890_abcdefgh")

        def shutdown(self) -> None:
            return None

    fake_app = FastAPI()
    fake_app.state.ws_shutdown = _FakeWsShutdown()

    done_evt = threading.Event()
    done_evt.set()

    monkeypatch.setattr("app.launcher.uvicorn.Server", _FakeServer)
    exit_code = run(
        ["--port", "0", "--no-browser", "--no-tray"],
        runtime_factory=lambda _s, _d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
        exit_event=done_evt,
    )

    assert exit_code == 0
    assert order == ["ws_shutdown", "server_should_exit"]


def test_launcher_server_exit_cancels_tech_radar_before_should_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_server_exit must cancel app.state.tech_radar before setting server.should_exit = True."""
    data_dir = tmp_path / "radar_order_data"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(data_dir))
    monkeypatch.setattr("app.launcher._check_health", lambda _p: True)

    order: list[str] = []

    class _FakeRadar:
        def request_cancel(self) -> None:
            order.append("tech_radar_cancel")

    class _FakeServer:
        def __init__(self, _config: object) -> None:
            self._should_exit = False
            self.servers: list[object] = []

        @property
        def should_exit(self) -> bool:
            return self._should_exit

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self._should_exit = value
            if value:
                order.append("server_should_exit")

        def run(self) -> None:
            return None

    class _FakeRuntime:
        def __init__(self) -> None:
            self.token_auth = TokenAuth("radar_order_token_1234567890_abcde")

        def shutdown(self) -> None:
            return None

    fake_app = FastAPI()
    fake_app.state.tech_radar = _FakeRadar()

    done_evt = threading.Event()
    done_evt.set()

    monkeypatch.setattr("app.launcher.uvicorn.Server", _FakeServer)
    exit_code = run(
        ["--port", "0", "--no-browser", "--no-tray"],
        runtime_factory=lambda _s, _d: cast(tuple[Runtime, FastAPI], (_FakeRuntime(), fake_app)),
        mutex_factory=lambda _: _FakeMutex(True),
        exit_event=done_evt,
    )

    assert exit_code == 0
    assert order == ["tech_radar_cancel", "server_should_exit"]
