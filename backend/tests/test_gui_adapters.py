"""Tests for UIA and CDP worker GUI adapters, safety guards, and config integrity."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from app.core.errors import ExecError, ValidationFailure
from app.workers.base import TaskPackage, WorkerState
from app.workers.gui_cdp import (
    CdpAdapter,
    CdpFacts,
    CdpSession,
)
from app.workers.gui_uia import (
    Clipboard,
    UiaAdapter,
    UiaSafetyGuard,
    WindowInfo,
    WindowProbe,
)


class FakeWindowProbe(WindowProbe):
    """Test fake for WindowProbe protocol recording focus and text events."""

    def __init__(
        self,
        windows: list[WindowInfo],
        foreground_window: WindowInfo | None = None,
        *,
        focus_result: bool = True,
        raise_on_send: Exception | None = None,
    ) -> None:
        self.windows: list[WindowInfo] = list(windows)
        self.current_foreground: WindowInfo | None = foreground_window
        self.focus_result: bool = focus_result
        self.raise_on_send: Exception | None = raise_on_send
        self.sent_texts: list[tuple[WindowInfo, str, bool]] = []
        self.focus_calls: list[WindowInfo] = []

    def find_windows(self, title_contains: str) -> list[WindowInfo]:
        return [w for w in self.windows if title_contains.lower() in w.title.lower()]

    def foreground(self) -> WindowInfo | None:
        return self.current_foreground

    def focus(self, window: WindowInfo) -> bool:
        self.focus_calls.append(window)
        return self.focus_result

    def send_text(self, window: WindowInfo, text: str, *, press_enter: bool) -> None:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent_texts.append((window, text, press_enter))


class FakeClipboard(Clipboard):
    """Test fake for Clipboard protocol tracking changes and restorations."""

    def __init__(self, initial: str | None = None) -> None:
        self._content: str | None = initial
        self.history: list[str | None] = [initial]

    def get(self) -> str | None:
        return self._content

    def set(self, text: str) -> None:
        self._content = text
        self.history.append(text)


class FakeCdpSession(CdpSession):
    """Test fake for CdpSession tracking connection, submission, and closure."""

    def __init__(self) -> None:
        self.connected: bool = False
        self.closed: bool = False
        self.submissions: list[tuple[str, str, str]] = []

    async def connect(self) -> None:
        self.connected = True

    async def type_and_submit(
        self,
        selector_input: str,
        selector_submit: str,
        text: str,
    ) -> None:
        self.submissions.append((selector_input, selector_submit, text))

    async def close(self) -> None:
        self.closed = True


def _make_task(cwd: Path, *, prompt_text: str = "# Work to perform") -> TaskPackage:
    task_dir = cwd / ".gladron" / "tasks"
    task_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = task_dir / "current_task.md"
    handoff_path = cwd / ".gladron" / "handoff" / "mod-1.json"

    return TaskPackage(
        task_id="t1",
        project_id="p1",
        module_id="m1",
        module_order=1,
        attempt=1,
        prompt_text=prompt_text,
        prompt_path=prompt_path,
        cwd=cwd,
        timeout_s=60.0,
        handoff_path=handoff_path,
        context_sha256="0" * 64,
        branch="main",
    )


# ============================================================================
# UiaSafetyGuard Tests
# ============================================================================


def test_guard_matrix_all_good_and_individual_violations() -> None:
    """Verify UiaSafetyGuard detects each individual violation and passes all-good case."""
    guard = UiaSafetyGuard()
    good_win = WindowInfo(
        handle=1001,
        title="Antigravity - my_app",
        process_name="Antigravity.exe",
        folder_hint="C:/work/my_app",
    )
    good_fg = good_win

    # 1. All-good case
    res_good = guard.check(
        window=good_win,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        expected_folder="my_app",
        foreground=good_fg,
        idle_s=5.0,
        min_idle_s=3.0,
        text="Hello agent!",
    )
    assert res_good == []

    # 2. Title mismatch
    res_title = guard.check(
        window=good_win,
        expected_title="DifferentIDE",
        expected_process="Antigravity.exe",
        expected_folder="my_app",
        foreground=good_fg,
        idle_s=5.0,
        text="Hello",
    )
    assert any("title mismatch" in v for v in res_title)

    # 3. Process mismatch
    res_proc = guard.check(
        window=good_win,
        expected_title="Antigravity",
        expected_process="cmd.exe",
        expected_folder="my_app",
        foreground=good_fg,
        idle_s=5.0,
        text="Hello",
    )
    assert any("process mismatch" in v for v in res_proc)

    # 4. Folder hint mismatch
    res_folder = guard.check(
        window=good_win,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        expected_folder="unrelated_project",
        foreground=good_fg,
        idle_s=5.0,
        text="Hello",
    )
    assert any("folder hint mismatch" in v for v in res_folder)

    # 5. Foreground mismatch (handle differs or None)
    fg_other = WindowInfo(handle=2002, title="Other", process_name="other.exe")
    res_fg = guard.check(
        window=good_win,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        expected_folder="my_app",
        foreground=fg_other,
        idle_s=5.0,
        text="Hello",
    )
    assert any("foreground mismatch" in v for v in res_fg)

    # 6. User active (idle_s < min_idle_s)
    res_idle = guard.check(
        window=good_win,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        expected_folder="my_app",
        foreground=good_fg,
        idle_s=1.5,
        min_idle_s=3.0,
        text="Hello",
    )
    assert any("user active" in v for v in res_idle)

    # 7. Text length > 500
    res_len = guard.check(
        window=good_win,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        expected_folder="my_app",
        foreground=good_fg,
        idle_s=5.0,
        text="x" * 501,
    )
    assert any("text length" in v for v in res_len)

    # 8. Control characters in text
    res_ctrl = guard.check(
        window=good_win,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        expected_folder="my_app",
        foreground=good_fg,
        idle_s=5.0,
        text="Hello\x00World",
    )
    assert any("control characters" in v for v in res_ctrl)


# ============================================================================
# UiaAdapter Tests
# ============================================================================


@pytest.mark.asyncio
async def test_uia_nudge_restores_clipboard_on_send_text_failure(tmp_path: Path) -> None:
    """Verify clipboard is unconditionally restored even when send_text throws an exception."""
    target_win = WindowInfo(
        handle=100,
        title="Antigravity - test_project",
        process_name="Antigravity.exe",
        folder_hint=str(tmp_path),
    )
    probe = FakeWindowProbe(
        [target_win],
        foreground_window=target_win,
        raise_on_send=RuntimeError("Keyboard injection failure"),
    )
    clip = FakeClipboard(initial="ORIGINAL_CLIPBOARD_TEXT")
    guard = UiaSafetyGuard()

    adapter = UiaAdapter(
        probe=probe,
        clipboard=clip,
        guard=guard,
        idle_seconds=lambda: 10.0,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        proven=True,
    )
    task = _make_task(tmp_path)

    with pytest.raises(RuntimeError, match="Keyboard injection failure"):
        await adapter.nudge(task, "test nudge")

    # Verify clipboard was restored to original content
    assert clip.get() == "ORIGINAL_CLIPBOARD_TEXT"


@pytest.mark.asyncio
async def test_uia_refuses_when_multiple_matching_windows_found(tmp_path: Path) -> None:
    """Verify UIA refuses input if more than one window matches expected title."""
    win1 = WindowInfo(handle=101, title="Antigravity - Repo 1", process_name="Antigravity.exe")
    win2 = WindowInfo(handle=102, title="Antigravity - Repo 2", process_name="Antigravity.exe")
    probe = FakeWindowProbe([win1, win2], foreground_window=win1)
    clip = FakeClipboard()

    adapter = UiaAdapter(
        probe=probe,
        clipboard=clip,
        guard=UiaSafetyGuard(),
        idle_seconds=lambda: 10.0,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        proven=True,
    )
    task = _make_task(tmp_path)

    with pytest.raises(ExecError, match="multiple matching windows found"):
        await adapter.nudge(task, "test nudge")

    assert len(probe.sent_texts) == 0


@pytest.mark.asyncio
async def test_uia_refuses_when_foreground_differs_before_typing(tmp_path: Path) -> None:
    """Verify UIA aborts without typing if foreground window does not match target."""
    win = WindowInfo(
        handle=101,
        title="Antigravity - test",
        process_name="Antigravity.exe",
        folder_hint=str(tmp_path),
    )
    other_fg = WindowInfo(handle=999, title="Explorer", process_name="explorer.exe")
    probe = FakeWindowProbe([win], foreground_window=other_fg)
    clip = FakeClipboard()

    adapter = UiaAdapter(
        probe=probe,
        clipboard=clip,
        guard=UiaSafetyGuard(),
        idle_seconds=lambda: 10.0,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        proven=True,
    )
    task = _make_task(tmp_path)

    with pytest.raises(ExecError, match="foreground mismatch"):
        await adapter.nudge(task, "test nudge")

    assert len(probe.sent_texts) == 0


@pytest.mark.asyncio
async def test_uia_refuses_when_user_is_active(tmp_path: Path) -> None:
    """Verify UIA aborts without typing if user idle duration is below 3.0 seconds."""
    win = WindowInfo(
        handle=101,
        title="Antigravity - test",
        process_name="Antigravity.exe",
        folder_hint=str(tmp_path),
    )
    probe = FakeWindowProbe([win], foreground_window=win)
    clip = FakeClipboard()

    adapter = UiaAdapter(
        probe=probe,
        clipboard=clip,
        guard=UiaSafetyGuard(),
        idle_seconds=lambda: 1.0,  # User active!
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        proven=True,
    )
    task = _make_task(tmp_path)

    with pytest.raises(ExecError, match="user active"):
        await adapter.nudge(task, "test nudge")

    assert len(probe.sent_texts) == 0


@pytest.mark.asyncio
async def test_uia_refuses_oversized_text_and_control_chars(tmp_path: Path) -> None:
    """Verify UIA rejects oversized text or control characters before sending."""
    win = WindowInfo(
        handle=101,
        title="Antigravity - test",
        process_name="Antigravity.exe",
        folder_hint=str(tmp_path),
    )
    probe = FakeWindowProbe([win], foreground_window=win)
    clip = FakeClipboard()

    adapter = UiaAdapter(
        probe=probe,
        clipboard=clip,
        guard=UiaSafetyGuard(),
        idle_seconds=lambda: 10.0,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        proven=True,
    )
    task = _make_task(tmp_path)

    # 1. Text > 500 chars
    with pytest.raises(ExecError, match="text length"):
        await adapter.nudge(task, "a" * 501)
    assert len(probe.sent_texts) == 0

    # 2. Control characters
    with pytest.raises(ExecError, match="control characters"):
        await adapter.nudge(task, "Hello\x1bWorld")
    assert len(probe.sent_texts) == 0


def test_uia_probe_unverified_when_not_proven() -> None:
    """Verify probe reports UNVERIFIED when proven flag is False."""
    probe = FakeWindowProbe([])
    clip = FakeClipboard()
    adapter = UiaAdapter(
        probe=probe,
        clipboard=clip,
        guard=UiaSafetyGuard(),
        idle_seconds=lambda: 10.0,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        proven=False,
    )

    res = adapter.probe()
    assert res.ok is False
    assert "UNVERIFIED" in res.detail


@pytest.mark.asyncio
async def test_uia_dispatch_writes_task_and_sends_bounded_nudge(tmp_path: Path) -> None:
    """Verify dispatch writes full prompt to file and only sends bounded nudge to window."""
    win = WindowInfo(
        handle=101,
        title="Antigravity - test",
        process_name="Antigravity.exe",
        folder_hint=str(tmp_path),
    )
    probe = FakeWindowProbe([win], foreground_window=win)
    clip = FakeClipboard()

    adapter = UiaAdapter(
        probe=probe,
        clipboard=clip,
        guard=UiaSafetyGuard(),
        idle_seconds=lambda: 10.0,
        expected_title="Antigravity",
        expected_process="Antigravity.exe",
        proven=True,
    )

    huge_prompt = "# Large Task Specification:\n" + ("Step instruction details.\n" * 200)
    task = _make_task(tmp_path, prompt_text=huge_prompt)

    handle = await adapter.dispatch(task)
    assert handle.adapter == "gui_uia"

    # Task file was written with huge prompt
    assert task.prompt_path.is_file()
    assert task.prompt_path.read_text(encoding="utf-8") == huge_prompt

    # Only bounded nudge went to window
    assert len(probe.sent_texts) == 1
    sent_text = probe.sent_texts[0][1]
    assert len(sent_text) < 500
    assert "current_task.md" in sent_text
    assert "Step instruction details." not in sent_text

    # Poll reporting
    poll1 = await adapter.poll(handle)
    assert poll1.state == WorkerState.RUNNING

    # Create handoff file
    task.handoff_path.parent.mkdir(parents=True, exist_ok=True)
    task.handoff_path.write_text('{"status": "ok"}', encoding="utf-8")
    poll2 = await adapter.poll(handle)
    assert poll2.state == WorkerState.FINISHED


# ============================================================================
# CdpAdapter & Facts Tests
# ============================================================================


def test_cdp_probe_matrix() -> None:
    """Verify CDP probe matrix with fake HTTP fetch and facts."""
    # 1. Endpoint returns 500 -> UNVERIFIED
    facts_full = CdpFacts(
        endpoint="http://127.0.0.1:9222",
        selector_input="#chat-input",
        selector_submit="#chat-submit",
        frame_hint="",
        reviewed=True,
    )
    adapter1 = CdpAdapter(facts=facts_full, fetch=lambda url: (500, "error"))
    res1 = adapter1.probe()
    assert res1.ok is False
    assert "UNVERIFIED: CDP endpoint returned status 500" in res1.detail

    # 2. Endpoint returns 200, but selectors empty in facts -> UNVERIFIED
    facts_no_selectors = CdpFacts(
        endpoint="http://127.0.0.1:9222",
        selector_input="",
        selector_submit="",
        frame_hint="",
        reviewed=True,
    )
    ver_json = '{"Browser": "Chrome/120.0.6099.110"}'
    adapter2 = CdpAdapter(facts=facts_no_selectors, fetch=lambda url: (200, ver_json))
    res2 = adapter2.probe()
    assert res2.ok is False
    assert "selectors not configured" in res2.detail

    # 3. Endpoint returns 200 and selectors configured -> OK
    adapter3 = CdpAdapter(facts=facts_full, fetch=lambda url: (200, ver_json))
    res3 = adapter3.probe()
    assert res3.ok is True
    assert res3.version == "Chrome/120.0.6099.110"


@pytest.mark.asyncio
async def test_cdp_nudge_validation_and_session_call(tmp_path: Path) -> None:
    """Verify CDP nudge input validation and session execution."""
    facts = CdpFacts(
        endpoint="http://127.0.0.1:9222",
        selector_input="#input",
        selector_submit="#submit",
        frame_hint="",
        reviewed=True,
    )
    session = FakeCdpSession()
    adapter = CdpAdapter(facts=facts, session_factory=lambda: session)
    task = _make_task(tmp_path)

    # 1. Text > 500 chars -> ValidationFailure
    with pytest.raises(ValidationFailure, match="text length"):
        await adapter.nudge(task, "x" * 501)

    # 2. Text containing control characters -> ValidationFailure
    with pytest.raises(ValidationFailure, match="control characters"):
        await adapter.nudge(task, "Hello\x07World")

    # 3. Happy path: records exactly one type_and_submit call
    await adapter.nudge(task, "Valid nudge text")
    assert session.connected is True
    assert session.closed is True
    assert len(session.submissions) == 1
    assert session.submissions[0] == ("#input", "#submit", "Valid nudge text")


# ============================================================================
# Pyproject Override & Config Integrity Guard
# ============================================================================


def test_pyproject_override_block_and_config_integrity() -> None:
    """Verify [[tool.mypy.overrides]] block is present in pyproject.toml."""
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    assert pyproject_path.is_file()

    with pyproject_path.open("rb") as f:
        data = tomllib.load(f)

    mypy_section = data.get("tool", {}).get("mypy", {})
    overrides = mypy_section.get("overrides", [])
    assert len(overrides) >= 1

    override = overrides[0]
    expected_modules = ["uiautomation", "winpty", "pystray", "windows_toasts"]
    assert override.get("module") == expected_modules
    assert override.get("ignore_missing_imports") is True
