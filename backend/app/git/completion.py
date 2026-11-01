"""Completion detection: watchdog worktree monitoring, handoff parsing, and spool draining."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from app.core.errors import ValidationFailure
from app.core.types import Handoff
from app.git.webhook import GitEvent, ReplayCache, verify_webhook

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CompletionSignal:
    project_id: str
    module_order: int
    attempt: int
    kind: Literal["commit", "handoff", "adapter"]
    commit_sha: str | None
    detected_at: datetime
    dedupe_key: str


def handoff_path(worktree: Path, module_order: int) -> Path:
    """Return the expected filesystem path of the module handoff file."""
    return worktree / ".gladron" / "handoff" / f"mod-{module_order}.json"


def parse_handoff(path: Path) -> Handoff:
    """Parse and validate a task completion handoff file up to 64 KB."""
    if not path.is_file():
        raise ValidationFailure(f"Handoff file not found: {path}")

    try:
        size = path.stat().st_size
    except OSError as err:
        raise ValidationFailure(f"Failed to stat handoff file: {err}") from err

    if size > 64 * 1024:
        raise ValidationFailure(f"Handoff file size {size} exceeds 64 KB limit")

    try:
        raw_text = path.read_text(encoding="utf-8")
    except Exception as err:
        raise ValidationFailure(f"Failed to read handoff file: {err}") from err

    try:
        data = json.loads(raw_text)
    except Exception as err:
        raise ValidationFailure(f"Invalid JSON in handoff file: {err}") from err

    if not isinstance(data, dict):
        raise ValidationFailure("Handoff JSON must be an object")

    try:
        return Handoff.model_validate(data)
    except Exception as err:
        raise ValidationFailure(f"Invalid handoff data: {err}") from err


def drain_spool(
    git_dir: Path,
    *,
    secret: str,
    project_id: str,
    now: float,
    replay: ReplayCache,
    max_age_s: float = 604800.0,
) -> list[GitEvent]:
    """Drain, verify, and clean spooled webhook commits from gladron-spool/."""
    spool_dir = git_dir / "gladron-spool"
    if not spool_dir.is_dir():
        return []

    rejected_dir = spool_dir / "rejected"
    events: list[GitEvent] = []

    for file_path in sorted(spool_dir.glob("*.json")):
        if not file_path.is_file():
            continue

        try:
            text = file_path.read_text(encoding="utf-8")
            lines = text.splitlines()
            if len(lines) < 2:
                raise ValidationFailure("Spool file must contain body and signature lines")

            body_text = lines[0]
            signature = lines[1].strip()
            body_bytes = body_text.encode("utf-8")

            event = verify_webhook(
                secret=secret,
                body=body_bytes,
                signature=signature,
                project_header=project_id,
                now=now,
                replay=replay,
                max_age_s=max_age_s,
            )
            events.append(event)
            file_path.unlink()
        except Exception as err:
            logger.warning("Spool file %s invalid: %s; moving to rejected/", file_path.name, err)
            rejected_dir.mkdir(parents=True, exist_ok=True)
            target = rejected_dir / file_path.name
            try:
                file_path.replace(target)
            except OSError as err:
                logger.warning("Failed to move rejected spool file %s: %s", file_path.name, err)

    events.sort(key=lambda ev: ev.ts)
    return events


class _HandoffEventHandler(FileSystemEventHandler):
    """Watchdog event handler routing file modifications to CompletionDetector."""

    def __init__(self, detector: CompletionDetector, project_id: str) -> None:
        super().__init__()
        self._detector: CompletionDetector = detector
        self._project_id: str = project_id

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            src = event.src_path
            path_str = src.decode("utf-8") if isinstance(src, bytes) else str(src)
            self._detector.notify_fs_activity(self._project_id, Path(path_str))

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            src = event.src_path
            path_str = src.decode("utf-8") if isinstance(src, bytes) else str(src)
            self._detector.notify_fs_activity(self._project_id, Path(path_str))

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            dest = getattr(event, "dest_path", None)
            if dest:
                path_str = dest.decode("utf-8") if isinstance(dest, bytes) else str(dest)
                self._detector.notify_fs_activity(self._project_id, Path(path_str))


@dataclass
class _WatchRecord:
    project_id: str
    worktree: Path
    module_order: int
    attempt: int
    branch: str
    baseline_sha: str
    started_at: float
    last_activity: float
    observer: BaseObserver
    probe_sent_for_activity: float | None = None
    stall_sent: bool = False
    has_signaled_completion: bool = False
    last_signal_time: float | None = None


class CompletionDetector:
    """Coordinates filesystem observers and Git events to detect task completion."""

    def __init__(
        self,
        *,
        on_signal: Callable[[CompletionSignal], None],
        on_probe: Callable[[str, int], None],
        on_stall: Callable[[str, int, int], None],
        clock: Callable[[], float] = time.monotonic,
        quiescence_s: float = 20.0,
        stall_timeout_s: float = 2700.0,
    ) -> None:
        self._on_signal: Final[Callable[[CompletionSignal], None]] = on_signal
        self._on_probe: Final[Callable[[str, int], None]] = on_probe
        self._on_stall: Final[Callable[[str, int, int], None]] = on_stall
        self._clock: Final[Callable[[], float]] = clock
        self._quiescence_s: Final[float] = quiescence_s
        self._stall_timeout_s: Final[float] = stall_timeout_s

        self._lock: threading.Lock = threading.Lock()
        self._watches: dict[str, _WatchRecord] = {}
        self._dedupe_keys: dict[str, bool] = {}

    def watch(
        self,
        *,
        project_id: str,
        worktree: Path,
        module_order: int,
        attempt: int,
        branch: str,
        baseline_sha: str,
    ) -> None:
        """Start monitoring worktree filesystem and Git events for a module task."""
        self.unwatch(project_id)

        now = self._clock()
        worktree.mkdir(parents=True, exist_ok=True)
        handoff_dir = worktree / ".gladron" / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)

        observer = Observer()
        handler = _HandoffEventHandler(self, project_id)
        observer.schedule(handler, str(handoff_dir), recursive=False)
        observer.schedule(handler, str(worktree), recursive=False)
        observer.start()

        record = _WatchRecord(
            project_id=project_id,
            worktree=worktree.resolve(),
            module_order=module_order,
            attempt=attempt,
            branch=branch,
            baseline_sha=baseline_sha,
            started_at=now,
            last_activity=now,
            observer=observer,
        )

        with self._lock:
            self._watches[project_id] = record

    def unwatch(self, project_id: str) -> None:
        """Stop observers and clean up watch state for project_id idempotently."""
        record: _WatchRecord | None = None
        with self._lock:
            record = self._watches.pop(project_id, None)

        if record is not None:
            record.observer.stop()
            record.observer.join(timeout=5.0)

    def feed_git_event(self, event: GitEvent) -> None:
        """Process incoming Git post-commit webhook event."""
        with self._lock:
            record = self._watches.get(event.project_id)
            if record is None:
                return
            if event.branch != record.branch:
                return
            if event.sha == record.baseline_sha:
                return

            dedupe_key = (
                f"{record.project_id}:{record.module_order}:{record.attempt}:{event.sha}"
            )
            signal = CompletionSignal(
                project_id=record.project_id,
                module_order=record.module_order,
                attempt=record.attempt,
                kind="commit",
                commit_sha=event.sha,
                detected_at=datetime.now(UTC),
                dedupe_key=dedupe_key,
            )

        self._emit_signal(record, signal)

    def feed_adapter_finished(self, project_id: str, *, commit_sha: str | None) -> None:
        """Emit completion signal when worker adapter finishes its execution."""
        with self._lock:
            record = self._watches.get(project_id)
            if record is None:
                return

            sha_part = commit_sha or "none"
            dedupe_key = (
                f"{project_id}:{record.module_order}:{record.attempt}:adapter:{sha_part}"
            )
            signal = CompletionSignal(
                project_id=project_id,
                module_order=record.module_order,
                attempt=record.attempt,
                kind="adapter",
                commit_sha=commit_sha,
                detected_at=datetime.now(UTC),
                dedupe_key=dedupe_key,
            )

        self._emit_signal(record, signal)

    def notify_fs_activity(self, project_id: str, path: Path) -> None:
        """Record filesystem modification and emit handoff signal if handoff file is ready."""
        now = self._clock()
        signal: CompletionSignal | None = None
        record: _WatchRecord | None = None

        with self._lock:
            record = self._watches.get(project_id)
            if record is None:
                return
            record.last_activity = now

        expected_handoff = handoff_path(record.worktree, record.module_order)
        is_handoff_match = False
        try:
            is_handoff_match = path.resolve() == expected_handoff.resolve()
        except OSError:
            is_handoff_match = path.name == f"mod-{record.module_order}.json"

        if is_handoff_match:
            try:
                parse_handoff(path)
                content_bytes = path.read_bytes()
                content_sha = hashlib.sha256(content_bytes).hexdigest()
                dedupe_key = (
                    f"{project_id}:{record.module_order}:{record.attempt}:handoff:{content_sha}"
                )
                signal = CompletionSignal(
                    project_id=project_id,
                    module_order=record.module_order,
                    attempt=record.attempt,
                    kind="handoff",
                    commit_sha=None,
                    detected_at=datetime.now(UTC),
                    dedupe_key=dedupe_key,
                )
            except (ValidationFailure, OSError) as err:
                logger.info("Ignoring incomplete or invalid handoff file %s: %s", path, err)

        if signal is not None and record is not None:
            self._emit_signal(record, signal)

    def tick(self) -> None:
        """Periodic evaluation checking for quiet period probes and task stalls."""
        now = self._clock()
        probes_to_call: list[tuple[str, int]] = []
        stalls_to_call: list[tuple[str, int, int]] = []

        with self._lock:
            for record in self._watches.values():
                has_signal_since_activity = (
                    record.last_signal_time is not None
                    and record.last_signal_time >= record.last_activity
                )
                if (
                    now - record.last_activity >= self._quiescence_s
                    and not has_signal_since_activity
                    and record.probe_sent_for_activity != record.last_activity
                ):
                    record.probe_sent_for_activity = record.last_activity
                    probes_to_call.append((record.project_id, record.attempt))

                if (
                    now - record.started_at >= self._stall_timeout_s
                    and not record.has_signaled_completion
                    and not record.stall_sent
                ):
                    record.stall_sent = True
                    stalls_to_call.append(
                        (record.project_id, record.module_order, record.attempt)
                    )

        # Callbacks invoked outside lock to prevent deadlocks
        for pid, attempt in probes_to_call:
            self._on_probe(pid, attempt)

        for pid, module_order, attempt in stalls_to_call:
            self._on_stall(pid, module_order, attempt)

    def _emit_signal(self, record: _WatchRecord, signal: CompletionSignal) -> None:
        """Deduplicate and deliver a completion signal outside the state lock."""
        should_emit = False
        with self._lock:
            if self._watches.get(record.project_id) is not record:
                return
            if signal.dedupe_key not in self._dedupe_keys:
                self._dedupe_keys[signal.dedupe_key] = True
                if len(self._dedupe_keys) > 1000:
                    oldest_key = next(iter(self._dedupe_keys))
                    del self._dedupe_keys[oldest_key]

                record.has_signaled_completion = True
                record.last_signal_time = self._clock()
                should_emit = True

        if should_emit:
            self._on_signal(signal)
