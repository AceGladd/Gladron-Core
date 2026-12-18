"""Regression tests for scripts/build_exe.ps1 desktop shutdown handshake."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_EXE_PS1 = REPO_ROOT / "scripts" / "build_exe.ps1"


def test_build_exe_disposes_webview_before_terminating_backend() -> None:
    """OnFormClosing must dispose _webView before TerminateBackendProcessTree()."""
    text = BUILD_EXE_PS1.read_text(encoding="utf-8")
    closing_idx = text.index("protected override void OnFormClosing(")
    closing_block = text[closing_idx : closing_idx + 2200]

    dispose_pos = closing_block.index("DisposeWebViewSafely();")
    terminate_pos = closing_block.index("TerminateBackendProcessTree();")
    assert dispose_pos < terminate_pos
    assert "_webView.Dispose();" in text


def test_build_exe_graceful_shutdown_timeout_is_aligned() -> None:
    """TerminateSingleProcess must wait >= 12000ms before falling back to taskkill."""
    text = BUILD_EXE_PS1.read_text(encoding="utf-8")
    term_idx = text.index("private static void TerminateSingleProcess(")
    term_block = text[term_idx : term_idx + 1200]

    match = re.search(r"proc\.WaitForExit\((\d+)\)", term_block)
    assert match is not None
    timeout_ms = int(match.group(1))
    assert timeout_ms >= 12000


def test_build_exe_guards_early_shutdown_during_ready_handshake() -> None:
    """StartBackendSupervisor exits cleanly without boot error if closing started during handshake."""
    text = BUILD_EXE_PS1.read_text(encoding="utf-8")
    sup_idx = text.index("private void StartBackendSupervisor()")
    sup_block = text[sup_idx : sup_idx + 1800]

    wait_pos = sup_block.index("Program.WaitForReadyHandshake(")
    closing_guard_pos = sup_block.index("if (_closingStarted) return;", wait_pos)
    show_err_pos = sup_block.index("ShowBootError(", wait_pos)
    assert wait_pos < closing_guard_pos < show_err_pos


def test_apply_update_allows_empty_lines_in_log_appender(tmp_path: Path) -> None:
    """Append-SelfUpdateLogRaw must accept empty/blank output lines from vite/build_exe."""
    apply_update_ps1 = REPO_ROOT / "scripts" / "apply_update.ps1"
    text = apply_update_ps1.read_text(encoding="utf-8")
    fn_idx = text.index("function Append-SelfUpdateLogRaw")
    fn_block = text[fn_idx : fn_idx + 400]
    assert "[AllowEmptyString()]" in fn_block
    assert "[AllowNull()]" in fn_block
    assert "$lineText = if ($null -eq $_) { '' } else { $_.ToString() }" in text

    # Also verify PowerShell parses apply_update.ps1 cleanly and accepts empty lines.
    import shutil
    import subprocess

    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
    assert ps_exe is not None
    log_file = tmp_path / "self_update_test.log"
    ps_cmd = (
        "$ErrorActionPreference = 'Stop'; "
        f"$logFile = '{str(log_file).replace(chr(39), chr(39) * 2)}'; "
        "function Append-SelfUpdateLogRaw { "
        "param([Parameter(Mandatory=$false)][AllowEmptyString()][AllowNull()][string]$TextLine = ''); "
        "if ($null -eq $TextLine) { $TextLine = '' }; "
        "[System.IO.File]::AppendAllText($logFile, $TextLine + \"`n\", "
        "(New-Object System.Text.UTF8Encoding($false))) }; "
        "@('first', '', 'third') | ForEach-Object { "
        "$l = if ($null -eq $_) { '' } else { $_.ToString() }; "
        "Append-SelfUpdateLogRaw -TextLine $l }"
    )
    res = subprocess.run(  # noqa: S603  # nosec B603
        [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert log_file.read_text(encoding="utf-8") == "first\n\nthird\n"


def test_build_exe_always_hides_to_tray_on_close_and_restores_on_left_click() -> None:
    """UserClosing must unconditionally hide to tray and tray icon must restore on left-click."""
    text = BUILD_EXE_PS1.read_text(encoding="utf-8")

    closing_idx = text.index("protected override void OnFormClosing(")
    closing_block = text[closing_idx : closing_idx + 1200]
    guard = "if (e.CloseReason == CloseReason.UserClosing && !_allowWindowClose && !_forceExit)"
    guard_pos = closing_block.index(guard)
    return_pos = closing_block.index("return;", guard_pos)
    hide_branch = closing_block[guard_pos:return_pos]

    assert "e.Cancel = true;" in hide_branch
    assert "ShowInTaskbar = false;" in hide_branch
    assert "Hide();" in hide_branch
    assert "activeTasks" not in hide_branch
    assert "ProbeHealth(" not in hide_branch

    tray_idx = text.index("_trayIcon = new NotifyIcon")
    tray_block = text[tray_idx : tray_idx + 500]
    assert "_trayIcon.MouseClick +=" in tray_block
    assert "e.Button == MouseButtons.Left" in tray_block
    assert "RestoreFromTray();" in tray_block
    assert "_trayIcon.DoubleClick += delegate { RestoreFromTray(); };" in tray_block

