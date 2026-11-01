"""UI Automation (UIA) worker adapter and safety guard for desktop window interaction."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from app.core.errors import ExecError
from app.core.types import ProbeResult
from app.llm.prompts import build_gui_nudge
from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerAdapter,
    WorkerPoll,
    WorkerState,
    write_task_file,
)
from app.workers.mcp_file import NudgeChannel


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """Desktop window metadata captured during window enumeration."""

    handle: int
    title: str
    process_name: str
    folder_hint: str | None = None


class WindowProbe(Protocol):
    """Protocol for desktop window discovery, foreground inspection, and interaction."""

    def find_windows(self, title_contains: str) -> list[WindowInfo]: ...

    def foreground(self) -> WindowInfo | None: ...

    def focus(self, window: WindowInfo) -> bool: ...

    def send_text(self, window: WindowInfo, text: str, *, press_enter: bool) -> None: ...


class Clipboard(Protocol):
    """Protocol for system clipboard access and restoration."""

    def get(self) -> str | None: ...

    def set(self, text: str) -> None: ...


class UiaSafetyGuard:
    """Safety guard verifying desktop window context before injecting keystrokes."""

    def check(
        self,
        *,
        window: WindowInfo,
        expected_title: str,
        expected_process: str,
        expected_folder: str,
        foreground: WindowInfo | None,
        idle_s: float,
        min_idle_s: float = 3.0,
        text: str,
    ) -> list[str]:
        """Verify window, process, folder hint, foreground state, and user idle duration."""
        violations: list[str] = []

        # 1. Title mismatch (case-insensitive substring)
        if expected_title.lower() not in window.title.lower():
            violations.append(
                f"title mismatch: {window.title!r} does not contain {expected_title!r}"
            )

        # 2. Process mismatch (case-insensitive)
        if expected_process.lower() != window.process_name.lower():
            violations.append(
                f"process mismatch: {window.process_name!r} != {expected_process!r}"
            )

        # 3. Folder hint not containing the project folder name
        if expected_folder and (
            not window.folder_hint or expected_folder.lower() not in window.folder_hint.lower()
        ):
            violations.append(
                f"folder hint mismatch: {window.folder_hint!r} does not contain {expected_folder!r}"
            )

        # 4. Foreground window handle differs from target
        if foreground is None or foreground.handle != window.handle:
            fg_handle = foreground.handle if foreground is not None else None
            violations.append(
                f"foreground mismatch: target handle {window.handle} != foreground {fg_handle}"
            )

        # 5. User activity: idle_s < min_idle_s
        if idle_s < min_idle_s:
            violations.append(
                f"user active: idle {idle_s:.2f}s is below required {min_idle_s:.2f}s"
            )

        # 6. Text length > 500
        if len(text) > 500:
            violations.append(f"text length {len(text)} exceeds 500 characters")

        # 7. Control characters in text
        has_ctrl = any(
            (ord(c) < 32 and c not in ("\n", "\t")) or ord(c) == 127
            for c in text
        )
        if has_ctrl:
            violations.append("text contains control characters")

        return violations


class UiaAdapter(WorkerAdapter, NudgeChannel):
    """Worker adapter leveraging UI Automation desktop input with strict safety guardrails."""

    name: Final[str] = "gui_uia"

    def __init__(
        self,
        *,
        probe: WindowProbe,
        clipboard: Clipboard,
        guard: UiaSafetyGuard,
        idle_seconds: Callable[[], float],
        expected_title: str,
        expected_process: str,
        shortcut_focus_chat: str | None = None,
        proven: bool = False,
    ) -> None:
        self._probe: Final[WindowProbe] = probe
        self._clipboard: Final[Clipboard] = clipboard
        self._guard: Final[UiaSafetyGuard] = guard
        self._idle_seconds: Final[Callable[[], float]] = idle_seconds
        self._expected_title: Final[str] = expected_title
        self._expected_process: Final[str] = expected_process
        self._shortcut_focus_chat: Final[str | None] = shortcut_focus_chat
        self._proven: Final[bool] = proven

    def available(self) -> bool:
        """Report availability based on whether UIA input was proven."""
        return self._proven

    def probe(self) -> ProbeResult:
        """Probe UIA desktop readiness, requiring proven configuration."""
        if not self._proven:
            return ProbeResult(
                name=self.name,
                ok=False,
                detail="UNVERIFIED: UI Automation input path was not proven by the spike",
            )
        return ProbeResult(
            name=self.name,
            ok=True,
            detail="UI Automation input path proven",
        )

    async def nudge(self, task: TaskPackage, text: str) -> None:
        """Deliver nudge text via clipboard and UIA input under safety guard validation."""
        windows = self._probe.find_windows(self._expected_title)
        if not windows:
            raise ExecError(
                f"UIA safety guard refused: no matching window for {self._expected_title!r}"
            )
        if len(windows) > 1:
            raise ExecError(
                f"UIA safety guard refused: multiple matching windows found ({len(windows)})"
            )

        target_window = windows[0]
        original_clipboard = self._clipboard.get()

        try:
            focused = self._probe.focus(target_window)
            if not focused:
                raise ExecError("UIA safety guard refused: failed to focus target window")

            current_fg = self._probe.foreground()
            idle_s = self._idle_seconds()
            folder_name = task.cwd.name

            violations = self._guard.check(
                window=target_window,
                expected_title=self._expected_title,
                expected_process=self._expected_process,
                expected_folder=folder_name,
                foreground=current_fg,
                idle_s=idle_s,
                text=text,
            )
            if violations:
                raise ExecError(f"UIA safety guard refused: {'; '.join(violations)}")

            self._clipboard.set(text)
            self._probe.send_text(target_window, text, press_enter=True)
        finally:
            if original_clipboard is not None:
                self._clipboard.set(original_clipboard)

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        """Write task prompt file and deliver GUI notification nudge."""
        await asyncio.to_thread(write_task_file, task)

        try:
            rel_prompt = task.prompt_path.relative_to(task.cwd).as_posix()
        except ValueError:
            rel_prompt = str(task.prompt_path)

        nudge_text = build_gui_nudge(rel_prompt)
        await self.nudge(task, nudge_text)

        handle_id = f"uia_{uuid.uuid4().hex[:12]}"
        return DispatchHandle(
            handle_id=handle_id,
            adapter=self.name,
            started_at=datetime.now(UTC),
            pid=None,
            extra={
                "mode": "file+uia",
                "cwd": str(task.cwd),
                "handoff": str(task.handoff_path),
            },
        )

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        """Poll for handoff file presence indicating task completion."""
        handoff_str = handle.extra.get("handoff")
        if not handoff_str:
            return WorkerPoll(
                state=WorkerState.UNKNOWN,
                failure_class=None,
                detail="missing handoff path in handle",
                exit_code=None,
                output_tail="",
            )

        handoff_path = Path(handoff_str)
        is_file = await asyncio.to_thread(handoff_path.is_file)
        if is_file:
            return WorkerPoll(
                state=WorkerState.FINISHED,
                failure_class=None,
                detail="handoff file detected",
                exit_code=0,
                output_tail="",
            )

        return WorkerPoll(
            state=WorkerState.RUNNING,
            failure_class=None,
            detail="waiting for handoff file or commit signal",
            exit_code=None,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        """Write CANCEL marker file into .gladron/ for task abort."""
        cwd_str = handle.extra.get("cwd")
        if cwd_str:
            def _write_cancel() -> None:
                cancel_file = Path(cwd_str) / ".gladron" / "CANCEL"
                cancel_file.parent.mkdir(parents=True, exist_ok=True)
                cancel_file.write_text("CANCELLED\n", encoding="utf-8")

            await asyncio.to_thread(_write_cancel)
