"""MCP file worker adapter: pull-channel task serialization, GUI nudge notification, and polling."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from app.core.types import ProbeResult
from app.llm.prompts import build_gui_nudge
from app.notify.base import Notifier, build_notification
from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerAdapter,
    WorkerPoll,
    WorkerState,
    write_task_file,
)


def _write_cancel_marker(cwd: Path) -> None:
    cancel_file = cwd / ".gladron" / "CANCEL"
    cancel_file.parent.mkdir(parents=True, exist_ok=True)
    cancel_file.write_text("CANCELLED\n", encoding="utf-8")


class NudgeChannel(Protocol):
    """Protocol for delivering user notifications prompting worker attention."""

    async def nudge(self, task: TaskPackage, text: str) -> None: ...

    def available(self) -> bool: ...


class McpFileAdapter(WorkerAdapter):
    """Worker adapter leveraging filesystem MCP task pull channel and GUI notification nudges."""

    name: Final[str] = "mcp_file"

    def __init__(
        self,
        *,
        nudge: NudgeChannel,
        mcp_registered: Callable[[], bool],
        completion_hint_s: float = 5.0,
    ) -> None:
        self._nudge: Final[NudgeChannel] = nudge
        self._mcp_registered: Final[Callable[[], bool]] = mcp_registered
        self._completion_hint_s: Final[float] = completion_hint_s

    def probe(self) -> ProbeResult:
        """Probe MCP registration or nudge channel availability."""
        mcp_ok = bool(self._mcp_registered())
        nudge_ok = bool(self._nudge.available())

        if mcp_ok and nudge_ok:
            return ProbeResult(name=self.name, ok=True, detail="mcp registered and nudge available")
        if mcp_ok:
            return ProbeResult(name=self.name, ok=True, detail="mcp registered")
        if nudge_ok:
            return ProbeResult(name=self.name, ok=True, detail="nudge channel available")

        return ProbeResult(
            name=self.name,
            ok=False,
            detail="neither mcp registered nor nudge channel available",
        )

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        """Write task markdown file and deliver GUI nudge notification."""
        await asyncio.to_thread(write_task_file, task)

        try:
            rel_prompt = task.prompt_path.relative_to(task.cwd).as_posix()
        except ValueError:
            rel_prompt = str(task.prompt_path)

        nudge_text = build_gui_nudge(rel_prompt)
        await self._nudge.nudge(task, nudge_text)

        handle_id = f"mcp_{uuid.uuid4().hex[:12]}"
        return DispatchHandle(
            handle_id=handle_id,
            adapter=self.name,
            started_at=datetime.now(UTC),
            pid=None,
            extra={
                "mode": "file+nudge",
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
        """Write CANCEL marker file into .gladron/ for MCP get_task consumption."""
        cwd_str = handle.extra.get("cwd")
        if cwd_str:
            await asyncio.to_thread(_write_cancel_marker, Path(cwd_str))


class LocalNudgeChannel:
    """NudgeChannel writing .gladron/MCP_NUDGE.md and dispatching UI notifications."""

    def __init__(self, *, notifier_fn: Callable[[], Notifier]) -> None:
        self._notifier_fn = notifier_fn

    def available(self) -> bool:
        """Return True because local pull-channel file + notifier dispatch is always ready."""
        return True

    async def nudge(self, task: TaskPackage, text: str) -> None:
        """Persist MCP nudge instructions in cwd and notify the active UI notifier."""
        nudge_file = task.cwd / ".gladron" / "MCP_NUDGE.md"
        await asyncio.to_thread(self._write_nudge_file, nudge_file, text)
        notification = build_notification(
            "decision_needed",
            task.project_id,
            what=f"Module {task.module_order} ready via MCP pull-channel",
            module_order=task.module_order,
        )
        await asyncio.to_thread(self._notifier_fn().notify, notification)

    @staticmethod
    def _write_nudge_file(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        path.write_text(normalized + "\n", encoding="utf-8", newline="\n")


def has_local_mcp_config() -> bool:
    """Return True if an Antigravity or local workspace MCP config file exists."""
    user_profile = os.environ.get("USERPROFILE")
    if user_profile and user_profile.strip():
        agy_mcp = Path(user_profile.strip()) / ".gemini" / "antigravity" / "mcp_config.json"
        if agy_mcp.is_file():
            return True
    return False
