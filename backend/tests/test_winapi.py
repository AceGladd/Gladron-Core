"""Unit tests for winapi choke point and JobObject management."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.core.config import (
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.errors import ExecError, PathEscapeError
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.winapi import (
    JobObject,
    find_top_window,
    focus_window,
    get_idle_seconds,
    is_windows,
    set_dark_title_bar,
    set_window_icon,
)


def test_is_windows_matches_platform() -> None:
    assert is_windows() == (sys.platform == "win32")


def test_non_windows_raises_exec_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.core.winapi.is_windows", lambda: False)
    with pytest.raises(ExecError, match="Job objects require Windows"):
        JobObject()
    with pytest.raises(ExecError, match="requires Windows"):
        get_idle_seconds()
    with pytest.raises(ExecError, match="requires Windows"):
        find_top_window("Gladron Core", 0.0)
    with pytest.raises(ExecError, match="requires Windows"):
        set_dark_title_bar(1, None)
    with pytest.raises(ExecError, match="requires Windows"):
        set_window_icon(1, Path("gladron.ico"))
    with pytest.raises(ExecError, match="requires Windows"):
        focus_window(1)


class _FakeWindowUser32:
    def __init__(self, titles: dict[int, str], visible: set[int] | None = None) -> None:
        self.titles = titles
        self.visible = visible if visible is not None else set(titles)
        self.enumerated: list[int] = []

    def EnumWindows(self, callback: object, lparam: int) -> int:
        for hwnd in self.titles:
            self.enumerated.append(hwnd)
            if not callback(hwnd, lparam):  # type: ignore[operator]  # test fake callback
                break
        return 1

    def IsWindowVisible(self, hwnd: int) -> int:
        return 1 if hwnd in self.visible else 0

    def GetWindowTextLengthW(self, hwnd: int) -> int:
        return len(self.titles[hwnd])

    def GetWindowTextW(self, hwnd: int, buffer: object, _max_count: int) -> int:
        buffer.value = self.titles[hwnd]  # type: ignore[attr-defined]  # ctypes buffer
        return len(self.titles[hwnd])


def test_find_top_window_matches_exact_visible_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeWindowUser32(
        {1: "Other", 2: "Gladron Core", 3: "Gladron Core"},
        visible={2, 3},
    )
    monkeypatch.setattr("app.core.winapi.is_windows", lambda: True)
    monkeypatch.setattr("app.core.winapi._user32", lambda: fake)

    assert find_top_window("Gladron Core", 0.0) == 2


def test_find_top_window_ignores_invisible_and_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeWindowUser32({1: "Gladron Core"}, visible=set())
    monkeypatch.setattr("app.core.winapi.is_windows", lambda: True)
    monkeypatch.setattr("app.core.winapi._user32", lambda: fake)

    assert find_top_window("Gladron Core", 0.0) is None


class _FakeIconUser32:
    def __init__(self) -> None:
        self.loads: list[tuple[str, int, int]] = []
        self.messages: list[tuple[int, int, int]] = []

    def LoadImageW(
        self,
        _hinst: object,
        name: object,
        _type: int,
        cx: int,
        cy: int,
        _flags: int,
    ) -> int:
        self.loads.append((str(name), cx, cy))
        return 1000 + cx

    def SendMessageW(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        self.messages.append((msg, wparam, lparam))
        return 0


def test_set_window_icon_loads_small_and_big(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake = _FakeIconUser32()
    monkeypatch.setattr("app.core.winapi.is_windows", lambda: True)
    monkeypatch.setattr("app.core.winapi._user32", lambda: fake)
    icon = tmp_path / "gladron.ico"
    icon.write_bytes(b"icon")

    assert set_window_icon(77, icon) is True
    assert [(cx, cy) for _name, cx, cy in fake.loads] == [(16, 16), (32, 32)]
    assert [message[1] for message in fake.messages] == [0, 1]


class _FakeDwm:
    def __init__(self, result: int = 0) -> None:
        self.result = result
        self.calls: list[tuple[int, int]] = []

    def DwmSetWindowAttribute(
        self, hwnd: int, attribute: int, _pv: object, _cb: int
    ) -> int:
        self.calls.append((hwnd, attribute))
        return self.result


def test_set_dark_title_bar_sets_dark_mode_and_caption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeDwm()
    monkeypatch.setattr("app.core.winapi.is_windows", lambda: True)
    monkeypatch.setattr("app.core.winapi._dwmapi", lambda: fake)

    assert set_dark_title_bar(55, (16, 20, 28)) is True
    assert [attribute for _hwnd, attribute in fake.calls] == [20, 35]


def test_set_dark_title_bar_returns_false_on_old_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeDwm(result=-1)
    monkeypatch.setattr("app.core.winapi.is_windows", lambda: True)
    monkeypatch.setattr("app.core.winapi._dwmapi", lambda: fake)

    assert set_dark_title_bar(55, None) is False


@pytest.mark.windows_only
def test_set_dark_title_bar_real_dwm_invalid_handle_returns_false() -> None:
    assert set_dark_title_bar(0, None) is False


@pytest.mark.windows_only
def test_job_object_terminate_closed_raises() -> None:
    job = JobObject()
    job.close()
    with pytest.raises(ExecError, match="closed JobObject"):
        job.terminate()


@pytest.mark.windows_only
def test_job_object_without_kill_on_close() -> None:
    with JobObject(kill_on_close=False) as job:
        assert not job.closed
    assert job.closed


@pytest.mark.windows_only
def test_job_object_spawn_assign_and_terminate() -> None:
    job = JobObject()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    try:
        job.assign_pid(proc.pid)
        job.terminate()
        returncode = proc.wait(timeout=5)
        assert returncode is not None
        assert proc.poll() is not None
    finally:
        job.close()
        if proc.poll() is None:
            proc.kill()


@pytest.mark.windows_only
def test_job_object_tree_kill() -> None:
    child_script = (
        "import subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(gc.pid, flush=True)\n"
        "time.sleep(60)\n"
    )

    job = JobObject()
    proc = subprocess.Popen(
        [sys.executable, "-c", child_script],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    grandchild_pid: int | None = None
    try:
        job.assign_pid(proc.pid)
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        grandchild_pid = int(line)

        # Allow grandchild to settle
        time.sleep(0.5)

        job.terminate()
        proc.wait(timeout=5)
        assert proc.poll() is not None

        # Settle before polling tasklist
        time.sleep(0.5)

        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {grandchild_pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert f'"{grandchild_pid}"' not in res.stdout
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        job.close()
        if proc.poll() is None:
            proc.kill()
        if grandchild_pid is not None:
            with subprocess.Popen(
                ["taskkill", "/F", "/PID", str(grandchild_pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as tk:
                tk.wait()


@pytest.mark.windows_only
def test_job_object_kill_on_close() -> None:
    job = JobObject(kill_on_close=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    try:
        job.assign_pid(proc.pid)
        job.close()
        proc.wait(timeout=5)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()


@pytest.mark.windows_only
def test_job_object_close_twice_idempotent() -> None:
    job = JobObject()
    is_closed_1 = job.closed
    assert not is_closed_1
    job.close()
    is_closed_2 = job.closed
    assert is_closed_2
    job.close()
    is_closed_3 = job.closed
    assert is_closed_3


@pytest.mark.windows_only
def test_job_object_context_manager() -> None:
    with JobObject() as job:
        in_ctx = job.closed
        assert not in_ctx
    after_ctx = job.closed
    assert after_ctx


@pytest.mark.windows_only
def test_job_object_assign_pid_on_closed_raises() -> None:
    job = JobObject()
    job.close()
    with pytest.raises(ExecError, match="closed JobObject"):
        job.assign_pid(12345)


@pytest.mark.windows_only
def test_job_object_assign_invalid_pid_raises_with_winerror() -> None:
    job = JobObject()
    try:
        with pytest.raises(ExecError) as exc_info:
            job.assign_pid(99999999)
        assert "winerror" in exc_info.value.details
        assert isinstance(exc_info.value.details["winerror"], int)
        assert exc_info.value.details["api"] == "OpenProcess"
    finally:
        job.close()


@pytest.mark.windows_only
def test_get_idle_seconds_range() -> None:
    idle = get_idle_seconds()
    assert isinstance(idle, float)
    assert idle >= 0.0
    # Less than 10 years in seconds
    assert idle < 10 * 365 * 86400.0


def test_winapi_integration_with_paths_and_config(tmp_path: Path) -> None:
    dirs = ensure_data_dirs(tmp_path / "winapi_data")
    assert write_default_settings(dirs.settings_path) is True
    assert default_data_dir() is not None
    settings = load_settings(tmp_path / "winapi_data")
    rendered = render_settings_toml(settings)
    assert "api_port" in rendered

    repo_policy = Path(__file__).resolve().parents[2] / "policy.toml"
    policy = load_policy(repo_policy)
    assert policy.research.allowlist

    # Exercise path validation branches
    resolved = resolve_within("gladron.db", [dirs.root])
    assert resolved == dirs.db_path.resolve()
    assert is_reserved_windows_name("NUL")
    assert not is_reserved_windows_name("valid.txt")
    with pytest.raises(PathEscapeError):
        resolve_within(r"\\server\share\x", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("bad:stream", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("sub/file. ", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("../outside", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("x", [])

    # Exercise redactor branches
    redactor = Redactor()
    secret = "secret_token_phrase_777"
    redactor.register(secret)
    assert redactor.redact(f"Token: {secret}") == "Token: [REDACTED]"
    redactor.unregister(secret)

    obj = redactor.redact_obj({"key": secret, "list": [secret], "tup": (secret, 1)})
    assert isinstance(obj, dict)
    assert redactor.find_patterns("AWS AKIA1234567890ABCDEF")
    assert shannon_entropy("test_entropy") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")
