"""Base worker abstractions, protocols, task serialization, and failure classification."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from app.codemap.freshness import ensure_info_exclude
from app.core.enums import FailureClass
from app.core.paths import resolve_within
from app.core.types import ProbeResult


@dataclass(frozen=True, slots=True)
class TaskPackage:
    task_id: str
    project_id: str
    module_id: str
    module_order: int
    attempt: int
    prompt_text: str
    prompt_path: Path
    cwd: Path
    timeout_s: float
    handoff_path: Path
    context_sha256: str
    branch: str
    tool_id: str | None = None
    model: str | None = None


class WorkerState(StrEnum):
    RUNNING = "RUNNING"
    FINISHED = "FINISHED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class WorkerPoll:
    state: WorkerState
    failure_class: FailureClass | None
    detail: str
    exit_code: int | None
    output_tail: str


@dataclass(frozen=True, slots=True)
class DispatchHandle:
    handle_id: str
    adapter: str
    started_at: datetime
    pid: int | None
    extra: Mapping[str, str]


class WorkerAdapter(Protocol):
    name: str

    def probe(self) -> ProbeResult: ...

    async def dispatch(self, task: TaskPackage) -> DispatchHandle: ...

    async def poll(self, handle: DispatchHandle) -> WorkerPoll: ...

    async def cancel(self, handle: DispatchHandle) -> None: ...


def write_task_file(task: TaskPackage) -> Path:
    """Write prompt text to prompt path atomically inside cwd and exclude .gladron/."""
    validated_path = resolve_within(task.prompt_path, [task.cwd], must_exist=False)
    validated_path.parent.mkdir(parents=True, exist_ok=True)

    temp_path = validated_path.parent / f".tmp_{validated_path.name}_{uuid.uuid4().hex}"
    content_lf = task.prompt_text.replace("\r\n", "\n").replace("\r", "\n")
    temp_path.write_text(content_lf, encoding="utf-8", newline="\n")
    temp_path.replace(validated_path)

    gladron_dir = task.cwd / ".gladron"
    gladron_dir.mkdir(parents=True, exist_ok=True)
    if (task.cwd / ".git").exists():
        ensure_info_exclude(task.cwd, [".gladron/"])

    return validated_path


def classify_text(
    text: str,
    *,
    quota_patterns: Sequence[str],
    auth_patterns: Sequence[str],
) -> FailureClass | None:
    """Classify output text into QUOTA or INFRA failure classes based on regex patterns."""
    for pattern in quota_patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return FailureClass.QUOTA

    for pattern in auth_patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return FailureClass.INFRA

    return None


def extract_cli_worker_from_settings(
    settings_json: object,
) -> tuple[str | None, str | None]:
    """Extract configured (active_tool_id, active_model_id) from Project.settings_json."""
    if not isinstance(settings_json, Mapping):
        return None, None
    cli_cfg = settings_json.get("cli_worker")
    if not isinstance(cli_cfg, Mapping):
        return None, None
    raw_tool = cli_cfg.get("active_tool_id")
    raw_model = cli_cfg.get("active_model_id")
    tool_id = raw_tool.strip() if isinstance(raw_tool, str) and raw_tool.strip() else None
    model_id = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
    return tool_id, model_id
