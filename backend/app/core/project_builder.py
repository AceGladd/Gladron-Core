"""Disposable Zero-to-Done Autonomous Project Builder & 5h/Weekly Quota Guard."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.codemap.freshness import MapManager
from app.codemap.registry import ProviderRegistry
from app.core.config import DataDirs
from app.core.deep_analyzer import DeepAnalysisReport, DeepAnalyzer, SynthesisLLMRouter
from app.core.enums import RunState
from app.core.errors import GladronError, NotFoundError, ValidationFailure
from app.core.ids import new_id, to_iso_z
from app.core.preflight import PreflightBlockedError, run_preflight_check
from app.core.task_loop import AutonomousTaskLoop, GateCheckSummary
from app.core.types import FrozenModel
from app.core.workspace import FolderInspection, WorkspaceRoots, inspect_folder
from app.db import models_core
from app.db.models_chat import ChatSession
from app.db.session import session_scope
from app.llm.model_sync import load_global_model_tiers
from app.memory.brain_store import BrainStore
from app.memory.context_builder import BatchCompactionPolicy
from app.memory.global_rules import (
    global_rules_path,
    merge_global_and_project_rules,
    read_rules_file,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BuilderPromptItem",
    "BuilderSessionState",
    "ProjectBuilderService",
    "QuotaGuardStatus",
    "QuotaTracker",
    "load_prompts_from_path",
    "parse_prompts_text",
]

PromptStatus = Literal[
    "PENDING",
    "RUNNING",
    "PASSED",
    "PAUSED_APPROVAL",
    "PAUSED_QUOTA",
    "FAILED",
]
PacingMode = Literal["pause_each", "auto_quota_guard"]

DEFAULT_FIVE_HOUR_BUDGET_PROMPTS: Final[int] = 40
DEFAULT_WEEKLY_BUDGET_PROMPTS: Final[int] = 250
FIVE_HOUR_MIN_REMAINING_PCT: Final[float] = 10.0
WEEKLY_MIN_REMAINING_PCT: Final[float] = 20.0

_PROMPT_HEADING_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^##\s+Prompt\b[^\n]*$",
    re.IGNORECASE,
)
_HR_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"(?m)^\s*---\s*$")
_NATURAL_NUM_RE: Final[re.Pattern[str]] = re.compile(r"(\d+)")
_NON_PROMPT_GUIDE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:readme|index|00_.*(?:guide|index|readme|overview))\.md$",
    re.IGNORECASE,
)
_RATE_LIMIT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:rate[_\s-]?limit|quota[_\s-]?exhausted|429|too many requests|limit reached)",
    re.IGNORECASE,
)


def _natural_sort_key(path: Path) -> list[int | str]:
    parts = _NATURAL_NUM_RE.split(path.name.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _prompt_title_from_body(body: str, index: int) -> str:
    for line in body.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:80]
    return f"Prompt #{index}"


class BuilderPromptItem(FrozenModel):
    """Single ordered prompt in the Project Builder queue."""

    index: int = Field(ge=1)
    title: str
    content: str
    source_file: str | None = None
    status: PromptStatus = "PENDING"
    attempts: int = 0
    worker_tool: str | None = None
    provider: str | None = None
    model: str | None = None
    used_fallback: bool = False
    files_changed: list[str] = Field(default_factory=list)
    gate_results: list[GateCheckSummary] = Field(default_factory=list)
    summary: str | None = None
    error: str | None = None
    completed_at: str | None = None


class QuotaEventRecord(FrozenModel):
    """Timestamped local prompt execution record for rolling 5h/weekly quota tracking."""

    ts: str
    tokens_in: int = 0
    tokens_out: int = 0
    provider: str = "antigravity_cli"
    model: str = "unknown"


class QuotaGuardStatus(FrozenModel):
    """Combined live CLI + rolling 5-hour & 7-day weekly quota guard state."""

    five_hour_remaining_pct: float = 100.0
    weekly_remaining_pct: float = 100.0
    five_hour_used: int = 0
    five_hour_limit: int = DEFAULT_FIVE_HOUR_BUDGET_PROMPTS
    weekly_used: int = 0
    weekly_limit: int = DEFAULT_WEEKLY_BUDGET_PROMPTS
    five_hour_threshold_pct: float = FIVE_HOUR_MIN_REMAINING_PCT
    weekly_threshold_pct: float = WEEKLY_MIN_REMAINING_PCT
    rate_limit_detected: bool = False
    should_pause: bool = False
    pause_reason: str | None = None
    live_cli_telemetry: dict[str, object] = Field(default_factory=dict)


class BuilderSessionState(FrozenModel):
    """Persistent disposable Zero-to-Done Project Builder state."""

    session_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    step: int = Field(default=1, ge=1, le=5)
    project_id: str | None = None
    project_name: str = ""
    description: str = ""
    folder_path: str = ""
    rules_confirmed: bool = False
    pacing_mode: PacingMode = "pause_each"
    status: Literal[
        "idle",
        "ready",
        "running",
        "paused_approval",
        "paused_quota",
        "failed",
        "completed",
    ] = "idle"
    active_prompt_index: int | None = None
    last_completed_index: int = 0
    prompts: list[BuilderPromptItem] = Field(default_factory=list)
    inspection: dict[str, object] | None = None
    deep_analysis: dict[str, object] | None = None
    quota: QuotaGuardStatus = Field(default_factory=QuotaGuardStatus)
    active_provider: str | None = None
    active_model: str | None = None
    active_tool_id: str | None = None
    pause_message: str | None = None
    updated_at: str = Field(default_factory=lambda: to_iso_z(datetime.now(UTC)))


def parse_prompts_text(text: str) -> list[BuilderPromptItem]:
    """Parse raw text or markdown into numbered prompts split by `---` or `## Prompt` headings."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []

    raw_chunks: list[tuple[str | None, str]] = []

    if _PROMPT_HEADING_RE.search(normalized):
        matches = list(_PROMPT_HEADING_RE.finditer(normalized))
        for idx, match in enumerate(matches):
            heading = match.group(0).lstrip("#").strip()
            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(normalized)
            body = normalized[start:end].strip()
            if body:
                raw_chunks.append((heading, body))
    elif _HR_SPLIT_RE.search(normalized):
        for chunk in _HR_SPLIT_RE.split(normalized):
            body = chunk.strip()
            if body:
                raw_chunks.append((None, body))
    else:
        raw_chunks.append((None, normalized))

    items: list[BuilderPromptItem] = []
    for idx, (explicit_title, body) in enumerate(raw_chunks, start=1):
        title = explicit_title or _prompt_title_from_body(body, idx)
        items.append(BuilderPromptItem(index=idx, title=title, content=body))
    return items


def load_prompts_from_path(path: Path) -> list[BuilderPromptItem]:
    """Load ordered prompts from either a single `.md`/`.txt` file or a directory of prompt files."""
    if not path.exists():
        raise ValidationFailure(f"Prompt source path does not exist: {path}")

    if path.is_file():
        text = path.read_text(encoding="utf-8", errors="replace")
        items = parse_prompts_text(text)
        return [item.model_copy(update={"source_file": path.name}) for item in items]

    if path.is_dir():
        all_files = sorted(
            [
                f
                for f in path.iterdir()
                if f.is_file() and f.suffix.lower() in {".md", ".txt"}
            ],
            key=_natural_sort_key,
        )
        filtered = [f for f in all_files if not _NON_PROMPT_GUIDE_RE.match(f.name)]
        files = filtered if filtered else all_files
        items = []
        for fp in files:
            body = fp.read_text(encoding="utf-8", errors="replace").strip()
            if not body:
                continue
            items.append(
                BuilderPromptItem(
                    index=len(items) + 1,
                    title=fp.stem,
                    content=body,
                    source_file=fp.name,
                )
            )
        return items

    raise ValidationFailure(f"Unsupported prompt source path: {path}")


class QuotaTracker:
    """Tracks rolling 5-hour and 7-day weekly quota plus live CLI quota telemetry."""

    def __init__(
        self,
        state_path: Path,
        *,
        five_hour_limit: int = DEFAULT_FIVE_HOUR_BUDGET_PROMPTS,
        weekly_limit: int = DEFAULT_WEEKLY_BUDGET_PROMPTS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._path = state_path
        self._five_hour_limit = max(1, five_hour_limit)
        self._weekly_limit = max(1, weekly_limit)
        self._clock = clock
        self._live_five_hour_pct: float | None = None
        self._live_weekly_pct: float | None = None
        self._live_meta: dict[str, object] = {}

    def _load_events(self) -> list[QuotaEventRecord]:
        if not self._path.is_file():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return []
            events_raw = raw.get("events", [])
            if not isinstance(events_raw, list):
                return []
            return [QuotaEventRecord.model_validate(item) for item in events_raw]
        except Exception:
            return []

    def _save_events(self, events: Sequence[QuotaEventRecord]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "events": [ev.model_dump(mode="json") for ev in events],
            "updated_at": to_iso_z(self._clock()),
        }
        tmp = self._path.parent / f"{self._path.name}.tmp.{uuid.uuid4().hex[:8]}"
        tmp.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(self._path)

    def update_live_telemetry(
        self,
        *,
        five_hour_remaining_pct: float | None = None,
        weekly_remaining_pct: float | None = None,
        extra: dict[str, object] | None = None,
    ) -> None:
        """Record live CLI/provider quota telemetry when reported."""
        if five_hour_remaining_pct is not None:
            self._live_five_hour_pct = max(0.0, min(100.0, float(five_hour_remaining_pct)))
        if weekly_remaining_pct is not None:
            self._live_weekly_pct = max(0.0, min(100.0, float(weekly_remaining_pct)))
        if extra:
            self._live_meta.update(extra)

    def record_execution(
        self,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        provider: str = "antigravity_cli",
        model: str = "unknown",
    ) -> QuotaGuardStatus:
        """Append one completed prompt execution and prune records older than 7 days."""
        now = self._clock()
        cutoff_7d = now - timedelta(days=7)
        events = [
            ev
            for ev in self._load_events()
            if self._parse_ts(ev.ts) >= cutoff_7d
        ]
        events.append(
            QuotaEventRecord(
                ts=to_iso_z(now),
                tokens_in=max(0, tokens_in),
                tokens_out=max(0, tokens_out),
                provider=provider,
                model=model,
            )
        )
        self._save_events(events)
        return self.evaluate()

    @staticmethod
    def _parse_ts(raw: str) -> datetime:
        try:
            cleaned = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(cleaned)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            return datetime.min.replace(tzinfo=UTC)

    def evaluate(self, *, rate_limit_detected: bool = False) -> QuotaGuardStatus:
        """Compute rolling 5h & 7d remaining percentages and whether quota guard must pause."""
        now = self._clock()
        cutoff_5h = now - timedelta(hours=5)
        cutoff_7d = now - timedelta(days=7)
        events = self._load_events()
        used_5h = sum(1 for ev in events if self._parse_ts(ev.ts) >= cutoff_5h)
        used_7d = sum(1 for ev in events if self._parse_ts(ev.ts) >= cutoff_7d)

        local_5h_pct = max(0.0, round(100.0 * (1.0 - used_5h / self._five_hour_limit), 1))
        local_7d_pct = max(0.0, round(100.0 * (1.0 - used_7d / self._weekly_limit), 1))

        eff_5h_pct = (
            min(local_5h_pct, self._live_five_hour_pct)
            if self._live_five_hour_pct is not None
            else local_5h_pct
        )
        eff_7d_pct = (
            min(local_7d_pct, self._live_weekly_pct)
            if self._live_weekly_pct is not None
            else local_7d_pct
        )

        reasons: list[str] = []
        if rate_limit_detected:
            reasons.append("Provider rate-limit / quota signal detected")
        if eff_5h_pct < FIVE_HOUR_MIN_REMAINING_PCT:
            reasons.append(
                f"5-hour quota dropped to {eff_5h_pct:.1f}% (< {FIVE_HOUR_MIN_REMAINING_PCT:.0f}%)"
            )
        if eff_7d_pct < WEEKLY_MIN_REMAINING_PCT:
            reasons.append(
                f"Weekly quota dropped to {eff_7d_pct:.1f}% (< {WEEKLY_MIN_REMAINING_PCT:.0f}%)"
            )

        return QuotaGuardStatus(
            five_hour_remaining_pct=eff_5h_pct,
            weekly_remaining_pct=eff_7d_pct,
            five_hour_used=used_5h,
            five_hour_limit=self._five_hour_limit,
            weekly_used=used_7d,
            weekly_limit=self._weekly_limit,
            rate_limit_detected=rate_limit_detected,
            should_pause=bool(reasons),
            pause_reason="; ".join(reasons) if reasons else None,
            live_cli_telemetry=dict(self._live_meta),
        )


class ProjectBuilderService:
    """Manages disposable Zero-to-Done project construction, queue execution, and handoff."""

    def __init__(
        self,
        *,
        dirs: DataDirs,
        session_factory: sessionmaker[Session],
        brain_for: Callable[[str], BrainStore],
        task_loop: AutonomousTaskLoop,
        map_manager: MapManager,
        codemap_registry: ProviderRegistry,
        workspace_roots: WorkspaceRoots | None = None,
        llm_router: SynthesisLLMRouter | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dirs = dirs
        self._session_factory = session_factory
        self._brain_for = brain_for
        self._task_loop = task_loop
        self._map_manager = map_manager
        self._codemap_registry = codemap_registry
        self._workspace_roots = workspace_roots
        self._llm_router = llm_router
        self._clock = clock
        self._builder_dir = dirs.root / "builder"
        self._session_path = self._builder_dir / "session.json"
        self._quota = QuotaTracker(self._builder_dir / "quota_state.json", clock=clock)
        self._active_task: asyncio.Task[None] | None = None
        self._running: bool = False
        self._stop_requested: bool = False

    @property
    def quota_tracker(self) -> QuotaTracker:
        return self._quota

    def _save_state(self, state: BuilderSessionState) -> BuilderSessionState:
        stamped = state.model_copy(
            update={
                "quota": self._quota.evaluate(
                    rate_limit_detected=state.quota.rate_limit_detected
                ),
                "updated_at": to_iso_z(self._clock()),
            }
        )
        self._builder_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._builder_dir / f"session.json.tmp.{uuid.uuid4().hex[:8]}"
        tmp.write_text(
            json.dumps(stamped.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tmp.replace(self._session_path)
        return stamped

    def load_state(self) -> BuilderSessionState:
        """Load persisted builder state from disk or return a clean idle session."""
        if not self._session_path.is_file():
            return BuilderSessionState(quota=self._quota.evaluate())
        try:
            raw = json.loads(self._session_path.read_text(encoding="utf-8"))
            state = BuilderSessionState.model_validate(raw)
            return state.model_copy(
                update={
                    "quota": self._quota.evaluate(
                        rate_limit_detected=state.quota.rate_limit_detected
                    )
                }
            )
        except Exception as exc:
            logger.debug("Resetting unreadable builder session state: %s", exc)
            return BuilderSessionState(quota=self._quota.evaluate())

    def is_running(self) -> bool:
        return self._running or (self._active_task is not None and not self._active_task.done())

    def request_stop(self) -> BuilderSessionState:
        """Request a clean stop immediately after the currently running prompt finishes."""
        self._stop_requested = True
        state = self.load_state()
        if not self.is_running():
            return state
        return self._save_state(
            state.model_copy(
                update={
                    "pause_message": (
                        "Stop requested — finishing the current prompt cleanly before pausing."
                    )
                }
            )
        )

    async def init_project(
        self,
        *,
        name: str,
        description: str,
        folder_path: str,
    ) -> BuilderSessionState:
        """Step 1: Register folder, inspect workspace, and run Deep Analysis immediately."""
        clean_name = name.strip()
        if not clean_name:
            raise ValidationFailure("Project name is required")
        raw_folder = folder_path.strip()
        if not raw_folder:
            raise ValidationFailure("Target folder path is required")

        def _prepare_target_dir(raw: str) -> Path:
            resolved = Path(raw).expanduser().resolve(strict=False)
            resolved.mkdir(parents=True, exist_ok=True)
            (resolved / ".gladron_brain").mkdir(parents=True, exist_ok=True)
            return resolved

        target = await asyncio.to_thread(_prepare_target_dir, raw_folder)

        if self._workspace_roots is not None:
            try:
                self._workspace_roots.add(target)
            except Exception as exc:
                logger.debug("Workspace root already allowed or skipped: %s", exc)

        inspection: FolderInspection = await asyncio.to_thread(inspect_folder, target)

        with session_scope(self._session_factory) as session:
            existing = session.scalar(
                select(models_core.Project).where(
                    models_core.Project.target_repo_path == str(target)
                )
            )
            if existing is not None:
                project_id = existing.id
                existing.name = clean_name
                s_json = dict(existing.settings_json) if isinstance(existing.settings_json, dict) else {}
                s_json["builder_description"] = description.strip()
                existing.settings_json = s_json
            else:
                project_id = new_id()
                proj = models_core.Project(
                    id=project_id,
                    name=clean_name,
                    target_repo_path=str(target),
                    base_branch="main",
                    run_state=RunState.IDLE,
                    run_version=1,
                    auto_pilot=False,
                    settings_json={
                        "builder_staging": True,
                        "builder_description": description.strip(),
                        "use_global_models": True,
                        "onboarding": {
                            "status": "ready",
                            "is_existing_codebase": not inspection.is_empty,
                        },
                        "prepared": False,
                    },
                )
                session.add(proj)
            session.flush()

        brain = self._brain_for(project_id)
        brain.scaffold()
        if description.strip():
            brain.write_text(
                "Concept.md",
                f"# {clean_name}\n\n{description.strip()}\n",
            )

        analyzer = DeepAnalyzer(
            map_manager=self._map_manager,
            brain_for=self._brain_for,
            codemap_registry=self._codemap_registry,
            llm_router=self._llm_router,
        )
        analysis_report: DeepAnalysisReport | None = None
        try:
            analysis_report, _map_res, _graph, _top = await analyzer.analyze(
                project_id=project_id,
                repo=target,
                commit_sha=None,
                entry_points=(),
                frameworks=(),
                base_rules_bullets=(),
            )
        except Exception as exc:
            logger.warning("Builder DeepAnalyzer partial fallback for %s: %s", project_id, exc)

        with session_scope(self._session_factory) as session:
            proj_row = session.get(models_core.Project, project_id)
            if proj_row is not None:
                s_json = dict(proj_row.settings_json) if isinstance(proj_row.settings_json, dict) else {}
                s_json["prepared"] = True
                proj_row.settings_json = s_json

        global_tiers = load_global_model_tiers(self._dirs.root)
        default_provider = global_tiers.tier2_coder.provider if global_tiers is not None else None
        default_model = global_tiers.tier2_coder.model if global_tiers is not None else None
        default_tool = global_tiers.tier2_coder.tool_id if global_tiers is not None else None

        current = self.load_state()
        next_state = current.model_copy(
            update={
                "step": 2,
                "project_id": project_id,
                "project_name": clean_name,
                "description": description.strip(),
                "folder_path": str(target),
                "rules_confirmed": False,
                "status": "ready",
                "active_provider": default_provider or current.active_provider,
                "active_model": default_model or current.active_model,
                "active_tool_id": default_tool or current.active_tool_id,
                "inspection": {
                    "exists": inspection.exists,
                    "is_empty": inspection.is_empty,
                    "file_count": inspection.file_count,
                    "has_git": inspection.has_git,
                    "languages": dict(inspection.languages),
                    "manifests": list(inspection.manifests),
                },
                "deep_analysis": (
                    analysis_report.model_dump(mode="json")
                    if analysis_report is not None
                    else None
                ),
            }
        )
        return self._save_state(next_state)

    def confirm_rules(self) -> BuilderSessionState:
        """Step 2: Confirm active Global + Project rules and advance to prompt queue setup."""
        state = self.load_state()
        if not state.project_id:
            raise ValidationFailure("Complete Step 1 (Project & Folder) before confirming rules")
        return self._save_state(
            state.model_copy(
                update={
                    "rules_confirmed": True,
                    "step": max(state.step, 3),
                }
            )
        )

    def set_prompts_from_text(self, text: str) -> BuilderSessionState:
        """Step 3a: Parse direct text / markdown into ordered numbered prompts."""
        items = parse_prompts_text(text)
        if not items:
            raise ValidationFailure("No prompts detected in input text")
        state = self.load_state()
        return self._save_state(
            state.model_copy(
                update={
                    "prompts": items,
                    "step": 4 if state.project_id else state.step,
                    "status": "ready",
                    "last_completed_index": 0,
                    "active_prompt_index": None,
                    "pause_message": None,
                }
            )
        )

    def set_prompts_from_path(self, source_path: str) -> BuilderSessionState:
        """Step 3b: Load ordered prompts from a `.md`/`.txt` file or directory of prompt files."""
        target = Path(source_path.strip()).expanduser().resolve(strict=False)
        items = load_prompts_from_path(target)
        if not items:
            raise ValidationFailure(f"No readable prompts found at {target}")
        state = self.load_state()
        return self._save_state(
            state.model_copy(
                update={
                    "prompts": items,
                    "step": 4 if state.project_id else state.step,
                    "status": "ready",
                    "last_completed_index": 0,
                    "active_prompt_index": None,
                    "pause_message": None,
                }
            )
        )

    def set_pacing_mode(self, pacing_mode: PacingMode) -> BuilderSessionState:
        """Switch pacing mode between pause_each and auto_quota_guard."""
        state = self.load_state()
        return self._save_state(state.model_copy(update={"pacing_mode": pacing_mode}))

    def _find_next_prompt_index(self, prompts: Sequence[BuilderPromptItem]) -> int | None:
        for item in prompts:
            if item.status in ("PENDING", "PAUSED_APPROVAL", "PAUSED_QUOTA", "FAILED"):
                return item.index
        return None

    async def execute_batch(
        self,
        *,
        action: Literal["next", "next_5", "all_until_quota", "retry_current"],
        pacing_mode: PacingMode | None = None,
    ) -> BuilderSessionState:
        """Step 4: Execute 1, 5, or all prompts atomically with step-approval and quota guard.

        NEVER interrupts an in-flight prompt mid-execution. Pauses occur strictly between prompts.
        """
        state = self.load_state()
        if not state.project_id or not state.folder_path:
            raise ValidationFailure("Initialize project in Step 1 first")
        if not state.prompts:
            raise ValidationFailure("Add at least one prompt in Step 3 first")
        if self.is_running():
            return state

        effective_pacing = pacing_mode or state.pacing_mode
        if action == "next":
            batch_limit = 1
        elif action == "next_5":
            batch_limit = 5
            effective_pacing = "auto_quota_guard"
        elif action == "retry_current":
            batch_limit = 1
        else:
            batch_limit = len(state.prompts)
            effective_pacing = "auto_quota_guard"

        project_id = state.project_id
        repo_root = Path(state.folder_path)
        prompts = list(state.prompts)
        executed = 0

        self._running = True
        self._stop_requested = False
        try:
            while executed < batch_limit:
                next_idx = self._find_next_prompt_index(prompts)
                if next_idx is None:
                    return self._save_state(
                        state.model_copy(
                            update={
                                "prompts": prompts,
                                "pacing_mode": effective_pacing,
                                "status": "completed",
                                "step": 5,
                                "active_prompt_index": None,
                                "pause_message": "All prompts completed! Ready to hand off to Projects.",
                            }
                        )
                    )

                pos = next_idx - 1
                current_item = prompts[pos]
                prompts[pos] = current_item.model_copy(update={"status": "RUNNING", "error": None})
                state = self._save_state(
                    state.model_copy(
                        update={
                            "prompts": prompts,
                            "pacing_mode": effective_pacing,
                            "status": "running",
                            "step": 4,
                            "active_prompt_index": next_idx,
                            "pause_message": None,
                        }
                    )
                )

                rate_limited = False
                try:
                    with session_scope(self._session_factory) as session:
                        proj_row = session.get(models_core.Project, project_id)
                        proj_settings: dict[str, object] = (
                            dict(proj_row.settings_json)
                            if proj_row and isinstance(proj_row.settings_json, dict)
                            else {}
                        )
                    pf = await asyncio.to_thread(
                        run_preflight_check,
                        repo_root=repo_root,
                        project_id=project_id,
                        project_settings=proj_settings,
                        brain=self._brain_for(project_id),
                        global_rules_path=global_rules_path(self._dirs.root),
                        router=self._llm_router,
                        require_repo_writable=True,
                        session_factory=self._session_factory,
                        task_loop=self._task_loop,
                    )
                    if not pf.ok:
                        raise PreflightBlockedError(pf)
                    loop_res = await self._task_loop.execute(
                        project_id=project_id,
                        repo_root=repo_root,
                        user_prompt=current_item.content,
                        history=[],
                        compaction_state=None,
                        compaction_policy=BatchCompactionPolicy(),
                        require_retry_approval=False,
                    )
                    quota_after = self._quota.record_execution(
                        tokens_in=loop_res.total_tokens_in,
                        tokens_out=loop_res.total_tokens_out,
                        provider=loop_res.provider,
                        model=loop_res.worker_model,
                    )
                    passed = loop_res.status == "verified_passed"
                    if loop_res.halt_reason and _RATE_LIMIT_RE.search(loop_res.halt_reason):
                        rate_limited = True
                    prompts[pos] = current_item.model_copy(
                        update={
                            "status": "PASSED" if passed else "FAILED",
                            "attempts": loop_res.attempts,
                            "worker_tool": loop_res.worker_tool,
                            "provider": loop_res.provider,
                            "model": loop_res.worker_model,
                            "used_fallback": loop_res.used_fallback,
                            "files_changed": list(loop_res.files_changed),
                            "gate_results": list(loop_res.gate_results),
                            "summary": loop_res.assistant_summary[:600],
                            "error": loop_res.halt_reason,
                            "completed_at": to_iso_z(self._clock()),
                        }
                    )
                    state = state.model_copy(
                        update={
                            "active_provider": loop_res.provider,
                            "active_model": loop_res.worker_model,
                            "active_tool_id": loop_res.worker_tool,
                            "quota": quota_after,
                        }
                    )
                    if not passed:
                        return self._save_state(
                            state.model_copy(
                                update={
                                    "prompts": prompts,
                                    "status": "failed",
                                    "active_prompt_index": None,
                                    "pause_message": (
                                        f"Prompt #{next_idx} failed ({loop_res.status}). "
                                        "Retry or switch model to continue."
                                    ),
                                }
                            )
                        )
                except GladronError as exc:
                    if exc.code in ("LLM_QUOTA_EXHAUSTED", "LLM_RATE_LIMITED") or _RATE_LIMIT_RE.search(
                        exc.message
                    ):
                        rate_limited = True
                    prompts[pos] = current_item.model_copy(
                        update={
                            "status": "PAUSED_QUOTA" if rate_limited else "FAILED",
                            "error": exc.message,
                            "completed_at": to_iso_z(self._clock()),
                        }
                    )
                    quota_eval = self._quota.evaluate(rate_limit_detected=rate_limited)
                    return self._save_state(
                        state.model_copy(
                            update={
                                "prompts": prompts,
                                "status": "paused_quota" if rate_limited else "failed",
                                "active_prompt_index": None,
                                "quota": quota_eval,
                                "pause_message": (
                                    f"Quota/rate-limit detected on Prompt #{next_idx}: {exc.message}"
                                    if rate_limited
                                    else f"Prompt #{next_idx} halted: {exc.message}"
                                ),
                            }
                        )
                    )
                except Exception as exc:
                    prompts[pos] = current_item.model_copy(
                        update={
                            "status": "FAILED",
                            "error": f"{type(exc).__name__}: {exc}",
                            "completed_at": to_iso_z(self._clock()),
                        }
                    )
                    return self._save_state(
                        state.model_copy(
                            update={
                                "prompts": prompts,
                                "status": "failed",
                                "active_prompt_index": None,
                                "pause_message": f"Prompt #{next_idx} failed: {type(exc).__name__}",
                            }
                        )
                    )

                executed += 1
                state = state.model_copy(update={"last_completed_index": next_idx})

                # Check whether all prompts are now passed
                remaining_idx = self._find_next_prompt_index(prompts)
                if remaining_idx is None:
                    return self._save_state(
                        state.model_copy(
                            update={
                                "prompts": prompts,
                                "status": "completed",
                                "step": 5,
                                "active_prompt_index": None,
                                "pause_message": "All prompts passed! Ready for handoff.",
                            }
                        )
                    )

                # Clean user-requested stop strictly between prompts
                if self._stop_requested:
                    prompts[remaining_idx - 1] = prompts[remaining_idx - 1].model_copy(
                        update={"status": "PAUSED_APPROVAL"}
                    )
                    return self._save_state(
                        state.model_copy(
                            update={
                                "prompts": prompts,
                                "status": "paused_approval",
                                "active_prompt_index": None,
                                "pause_message": (
                                    f"Stopped cleanly after Prompt #{next_idx}. "
                                    f"Ready to resume at Prompt #{remaining_idx}."
                                ),
                            }
                        )
                    )

                # Between-prompt quota guard check (NEVER interrupts an in-flight prompt)
                quota_eval = self._quota.evaluate(rate_limit_detected=rate_limited)
                if quota_eval.should_pause:
                    prompts[remaining_idx - 1] = prompts[remaining_idx - 1].model_copy(
                        update={"status": "PAUSED_QUOTA"}
                    )
                    return self._save_state(
                        state.model_copy(
                            update={
                                "prompts": prompts,
                                "status": "paused_quota",
                                "active_prompt_index": None,
                                "quota": quota_eval,
                                "pause_message": (
                                    f"Prompt #{next_idx} completed. Paused before Prompt #{remaining_idx}: "
                                    f"{quota_eval.pause_reason}"
                                ),
                            }
                        )
                    )

                if executed >= batch_limit or effective_pacing == "pause_each":
                    prompts[remaining_idx - 1] = prompts[remaining_idx - 1].model_copy(
                        update={"status": "PAUSED_APPROVAL"}
                    )
                    return self._save_state(
                        state.model_copy(
                            update={
                                "prompts": prompts,
                                "status": "paused_approval",
                                "active_prompt_index": None,
                                "pause_message": (
                                    f"Prompt #{next_idx} Completed ✓ — Continue to Prompt #{remaining_idx}"
                                ),
                            }
                        )
                    )

            return self._save_state(state.model_copy(update={"prompts": prompts}))
        finally:
            self._running = False
            self._stop_requested = False

    async def handoff_and_reset(self) -> dict[str, object]:
        """Step 5: Finalize Deep Analysis, CodeMap, REPO_MAP, Brain, create Chat 1, and reset."""
        state = self.load_state()
        if not state.project_id or not state.folder_path:
            raise ValidationFailure("No active builder project to hand off")

        project_id = state.project_id
        repo_root = Path(state.folder_path)
        brain = self._brain_for(project_id)
        brain.scaffold()

        analyzer = DeepAnalyzer(
            map_manager=self._map_manager,
            brain_for=self._brain_for,
            codemap_registry=self._codemap_registry,
            llm_router=self._llm_router,
        )
        try:
            await analyzer.analyze(
                project_id=project_id,
                repo=repo_root,
                commit_sha=None,
                entry_points=(),
                frameworks=(),
                base_rules_bullets=(),
            )
        except Exception as exc:
            logger.debug("Final handoff DeepAnalysis warning for %s: %s", project_id, exc)

        # Ensure clean Chat 1 and promote project out of staging
        with session_scope(self._session_factory) as session:
            proj = session.get(models_core.Project, project_id)
            if proj is None:
                raise NotFoundError(f"project '{project_id}' not found")
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            s_json.pop("builder_staging", None)
            s_json["prepared"] = True
            proj.settings_json = s_json

            existing_chat = session.scalars(
                select(ChatSession)
                .where(ChatSession.project_id == project_id)
                .order_by(ChatSession.created_at.asc())
                .limit(1)
            ).first()
            if existing_chat is None:
                chat = ChatSession(project_id=project_id, title="Chat 1")
                session.add(chat)
                session.flush()
                chat_id = chat.id
            else:
                chat_id = existing_chat.id

        # Reset builder session for next new project
        fresh = self._save_state(BuilderSessionState(quota=self._quota.evaluate()))
        return {
            "handoff_complete": True,
            "project_id": project_id,
            "chat_id": chat_id,
            "builder_state": fresh.model_dump(mode="json"),
        }

    def reset(self) -> BuilderSessionState:
        """Reset disposable builder state to clean idle."""
        return self._save_state(BuilderSessionState(quota=self._quota.evaluate()))

    def get_rules_preview(self, project_id: str | None = None) -> dict[str, str | None]:
        """Return live Global Rules, Project Rules, and non-conflicting Merged Rules."""
        g_path = global_rules_path(self._dirs.root)
        g_md = read_rules_file(g_path)
        p_md = ""
        if project_id:
            brain = self._brain_for(project_id)
            internal = brain.read_text("Rules.md") if brain.exists("Rules.md") else ""
            repo_md = ""
            with session_scope(self._session_factory) as session:
                proj = session.get(models_core.Project, project_id)
                if proj is not None and proj.target_repo_path:
                    repo_md = read_rules_file(
                        Path(proj.target_repo_path) / ".gladron_brain" / "Rules.md"
                    )
            p_md = merge_global_and_project_rules(internal, repo_md)
        merged = merge_global_and_project_rules(g_md, p_md)
        return {
            "global_path": str(g_path),
            "project_id": project_id,
            "global_markdown": g_md,
            "project_markdown": p_md,
            "merged_markdown": merged,
        }
