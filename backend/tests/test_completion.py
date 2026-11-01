"""Tests for completion detection, watchdog worktree monitoring, handoff parsing, and spool draining."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path

import pytest

from app.core.errors import ValidationFailure
from app.core.types import Handoff
from app.git.completion import (
    CompletionDetector,
    CompletionSignal,
    drain_spool,
    handoff_path,
    parse_handoff,
)
from app.git.webhook import GitEvent, ReplayCache


def test_handoff_path() -> None:
    wt = Path("/workspaces/my-project")
    hp = handoff_path(wt, 3)
    assert hp == wt / ".gladron" / "handoff" / "mod-3.json"


def test_parse_handoff_valid(tmp_path: Path) -> None:
    file_path = tmp_path / "mod-1.json"
    data = {
        "module": 1,
        "attempt": 1,
        "status": "done",
        "summary": "Completed feature successfully with clean verification",
        "files_changed": ["backend/app/main.py"],
        "commands_run": ["pytest tests/test_main.py"],
        "open_questions": [],
        "dependencies_added": [],
    }
    file_path.write_text(json.dumps(data), encoding="utf-8")

    handoff = parse_handoff(file_path)
    assert isinstance(handoff, Handoff)
    assert handoff.module == 1
    assert handoff.attempt == 1
    assert handoff.status == "done"
    assert "Completed feature" in handoff.summary
    assert handoff.files_changed == ["backend/app/main.py"]


def test_parse_handoff_errors(tmp_path: Path) -> None:
    # 1. Non-existent file
    missing = tmp_path / "missing.json"
    with pytest.raises(ValidationFailure, match="Handoff file not found"):
        parse_handoff(missing)

    # 2. Oversized file (> 64 KB)
    oversized = tmp_path / "oversized.json"
    oversized.write_text("x" * (65 * 1024), encoding="utf-8")
    with pytest.raises(ValidationFailure, match="exceeds 64 KB limit"):
        parse_handoff(oversized)

    # 3. Invalid JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json}", encoding="utf-8")
    with pytest.raises(ValidationFailure, match="Invalid JSON"):
        parse_handoff(bad_json)

    # 4. JSON not an object
    not_dict = tmp_path / "array.json"
    not_dict.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValidationFailure, match="must be an object"):
        parse_handoff(not_dict)

    # 5. Schema validation failure
    invalid_schema = tmp_path / "invalid_schema.json"
    invalid_schema.write_text(json.dumps({"module": -5, "attempt": 0}), encoding="utf-8")
    with pytest.raises(ValidationFailure, match="Invalid handoff data"):
        parse_handoff(invalid_schema)


def test_drain_spool_missing_or_empty(tmp_path: Path) -> None:
    replay = ReplayCache()
    # Missing directory
    events = drain_spool(
        tmp_path,
        secret="secret-key",
        project_id="p1",
        now=time.time(),
        replay=replay,
    )
    assert events == []

    # Empty directory
    spool_dir = tmp_path / "gladron-spool"
    spool_dir.mkdir()
    events = drain_spool(
        tmp_path,
        secret="secret-key",
        project_id="p1",
        now=time.time(),
        replay=replay,
    )
    assert events == []


def _create_spool_file(
    directory: Path,
    filename: str,
    *,
    sha: str,
    branch: str,
    ts: int,
    secret: str,
) -> Path:
    body_dict = {"sha": sha, "branch": branch, "ts": ts}
    body_text = json.dumps(body_dict, separators=(",", ":"))
    sig = hmac.new(secret.encode("utf-8"), body_text.encode("utf-8"), hashlib.sha256).hexdigest()
    content = f"{body_text}\n{sig}\n"
    file_path = directory / filename
    file_path.write_text(content, encoding="utf-8")
    return file_path


def test_drain_spool_valid_and_sorted(tmp_path: Path) -> None:
    spool_dir = tmp_path / "gladron-spool"
    spool_dir.mkdir()
    secret = "test-secret-12345"
    pid = "a" * 32
    replay = ReplayCache()
    t_now = 5000.0

    f2 = _create_spool_file(
        spool_dir,
        "commit-2.json",
        sha="2" * 40,
        branch="gladron/mod-2",
        ts=4900,
        secret=secret,
    )
    f1 = _create_spool_file(
        spool_dir,
        "commit-1.json",
        sha="1" * 40,
        branch="gladron/mod-1",
        ts=4800,
        secret=secret,
    )

    events = drain_spool(
        tmp_path,
        secret=secret,
        project_id=pid,
        now=t_now,
        replay=replay,
    )

    assert len(events) == 2
    assert events[0].sha == "1" * 40
    assert events[0].ts == 4800
    assert events[1].sha == "2" * 40
    assert events[1].ts == 4900

    # Spool files must be deleted after drain
    assert not f1.exists()
    assert not f2.exists()


def test_drain_spool_quarantines_invalid_files(tmp_path: Path) -> None:
    spool_dir = tmp_path / "gladron-spool"
    spool_dir.mkdir()
    secret = "test-secret"
    pid = "b" * 32
    replay = ReplayCache()
    t_now = 1000.0

    # 1. Valid file
    valid_file = _create_spool_file(
        spool_dir,
        "valid.json",
        sha="a" * 40,
        branch="gladron/mod-1",
        ts=990,
        secret=secret,
    )

    # 2. Corrupt file with bad signature
    bad_sig_file = spool_dir / "bad_sig.json"
    bad_content = '{"sha":"' + ("a" * 40) + '","branch":"gladron/mod-1","ts":990}\ninvalidsig\n'
    bad_sig_file.write_text(bad_content, encoding="utf-8")

    # 3. Malformed file with only 1 line
    malformed_file = spool_dir / "malformed.json"
    malformed_file.write_text('{"only_one_line": true}\n', encoding="utf-8")

    events = drain_spool(
        tmp_path,
        secret=secret,
        project_id=pid,
        now=t_now,
        replay=replay,
    )

    # Valid event drained and deleted
    assert len(events) == 1
    assert events[0].sha == "a" * 40
    assert not valid_file.exists()

    # Corrupted files moved to rejected/
    rejected_dir = spool_dir / "rejected"
    assert (rejected_dir / "bad_sig.json").is_file()
    assert (rejected_dir / "malformed.json").is_file()
    assert not bad_sig_file.exists()
    assert not malformed_file.exists()


def test_completion_detector_feed_git_events(tmp_path: Path) -> None:
    signals: list[CompletionSignal] = []
    probes: list[tuple[str, int]] = []
    stalls: list[tuple[str, int, int]] = []

    detector = CompletionDetector(
        on_signal=signals.append,
        on_probe=lambda p, a: probes.append((p, a)),
        on_stall=lambda p, m, a: stalls.append((p, m, a)),
    )

    pid = "proj1"
    base_sha = "0" * 40
    commit_sha = "c" * 40

    detector.watch(
        project_id=pid,
        worktree=tmp_path / "wt1",
        module_order=1,
        attempt=1,
        branch="gladron/mod-1-test",
        baseline_sha=base_sha,
    )

    try:
        # Event for different project -> ignored
        other_ev = GitEvent(
            sha=commit_sha,
            branch="gladron/mod-1-test",
            ts=100,
            project_id="other_project",
        )
        detector.feed_git_event(other_ev)
        assert len(signals) == 0

        # Event for different branch -> ignored
        wrong_branch_ev = GitEvent(
            sha=commit_sha,
            branch="gladron/other-branch",
            ts=100,
            project_id=pid,
        )
        detector.feed_git_event(wrong_branch_ev)
        assert len(signals) == 0

        # Event for baseline SHA -> ignored
        base_ev = GitEvent(
            sha=base_sha,
            branch="gladron/mod-1-test",
            ts=100,
            project_id=pid,
        )
        detector.feed_git_event(base_ev)
        assert len(signals) == 0

        # Valid git event -> signal emitted
        valid_ev = GitEvent(
            sha=commit_sha,
            branch="gladron/mod-1-test",
            ts=100,
            project_id=pid,
        )
        detector.feed_git_event(valid_ev)
        assert len(signals) == 1
        sig = signals[0]
        assert sig.kind == "commit"
        assert sig.commit_sha == commit_sha
        assert sig.project_id == pid
        assert sig.module_order == 1
        assert sig.attempt == 1
        assert sig.dedupe_key == f"{pid}:1:1:{commit_sha}"

        # Duplicate event -> deduplicated, no second signal
        detector.feed_git_event(valid_ev)
        assert len(signals) == 1
    finally:
        detector.unwatch(pid)


def test_completion_detector_feed_adapter_finished(tmp_path: Path) -> None:
    signals: list[CompletionSignal] = []
    detector = CompletionDetector(
        on_signal=signals.append,
        on_probe=lambda *_: None,
        on_stall=lambda *_: None,
    )

    pid = "proj2"
    detector.watch(
        project_id=pid,
        worktree=tmp_path / "wt2",
        module_order=2,
        attempt=1,
        branch="gladron/mod-2",
        baseline_sha="0" * 40,
    )

    try:
        # Unwatched project -> ignored
        detector.feed_adapter_finished("unknown", commit_sha="abc")
        assert len(signals) == 0

        # Watched project -> emits adapter signal
        detector.feed_adapter_finished(pid, commit_sha="abc")
        assert len(signals) == 1
        assert signals[0].kind == "adapter"
        assert signals[0].commit_sha == "abc"
        assert signals[0].project_id == pid
        assert signals[0].module_order == 2

        # Duplicate call -> deduplicated
        detector.feed_adapter_finished(pid, commit_sha="abc")
        assert len(signals) == 1
    finally:
        detector.unwatch(pid)


def test_completion_detector_manual_fs_activity(tmp_path: Path) -> None:
    signals: list[CompletionSignal] = []
    detector = CompletionDetector(
        on_signal=signals.append,
        on_probe=lambda *_: None,
        on_stall=lambda *_: None,
    )

    pid = "proj3"
    wt = tmp_path / "wt3"
    detector.watch(
        project_id=pid,
        worktree=wt,
        module_order=1,
        attempt=1,
        branch="main",
        baseline_sha="0" * 40,
    )

    try:
        # General activity file -> updates activity, no signal
        other_file = wt / "app.py"
        other_file.write_text("print(1)", encoding="utf-8")
        detector.notify_fs_activity(pid, other_file)
        assert len(signals) == 0

        # Invalid handoff file -> ignored
        hf_path = handoff_path(wt, 1)
        hf_path.parent.mkdir(parents=True, exist_ok=True)
        hf_path.write_text("not json", encoding="utf-8")
        detector.notify_fs_activity(pid, hf_path)
        assert len(signals) == 0

        # Valid handoff file -> emits handoff signal
        data = {
            "module": 1,
            "attempt": 1,
            "status": "done",
            "summary": "Module 1 done",
            "files_changed": [],
            "commands_run": [],
            "open_questions": [],
            "dependencies_added": [],
        }
        hf_path.write_text(json.dumps(data), encoding="utf-8")
        detector.notify_fs_activity(pid, hf_path)
        assert len(signals) == 1
        assert signals[0].kind == "handoff"
        assert signals[0].commit_sha is None

        # Re-notifying identical content -> deduplicated
        detector.notify_fs_activity(pid, hf_path)
        assert len(signals) == 1

        # Changing content -> emits new handoff signal
        data["summary"] = "Module 1 updated"
        hf_path.write_text(json.dumps(data), encoding="utf-8")
        detector.notify_fs_activity(pid, hf_path)
        assert len(signals) == 2
        assert signals[1].kind == "handoff"
    finally:
        detector.unwatch(pid)


def test_completion_detector_real_watchdog(tmp_path: Path) -> None:
    signals: list[CompletionSignal] = []
    detector = CompletionDetector(
        on_signal=signals.append,
        on_probe=lambda *_: None,
        on_stall=lambda *_: None,
    )

    pid = "proj_wd"
    wt = tmp_path / "wt_wd"
    detector.watch(
        project_id=pid,
        worktree=wt,
        module_order=5,
        attempt=1,
        branch="gladron/mod-5",
        baseline_sha="0" * 40,
    )

    try:
        hf_path = handoff_path(wt, 5)
        hf_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "module": 5,
            "attempt": 1,
            "status": "done",
            "summary": "Watchdog detected module 5 completion",
            "files_changed": ["a.txt"],
            "commands_run": [],
            "open_questions": [],
            "dependencies_added": [],
        }
        hf_path.write_text(json.dumps(data), encoding="utf-8")

        # Poll watchdog up to 4.0 seconds for file creation event
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not signals:
            time.sleep(0.05)

        assert len(signals) >= 1
        assert signals[0].kind == "handoff"
        assert signals[0].module_order == 5
        assert signals[0].project_id == pid
    finally:
        detector.unwatch(pid)


def test_completion_detector_tick_quiescence_and_stall(tmp_path: Path) -> None:
    clock_time = 1000.0

    def mock_clock() -> float:
        return clock_time

    probes: list[tuple[str, int]] = []
    stalls: list[tuple[str, int, int]] = []
    signals: list[CompletionSignal] = []

    detector = CompletionDetector(
        on_signal=signals.append,
        on_probe=lambda p, a: probes.append((p, a)),
        on_stall=lambda p, m, a: stalls.append((p, m, a)),
        clock=mock_clock,
        quiescence_s=20.0,
        stall_timeout_s=100.0,
    )

    pid = "proj_tick"
    wt = tmp_path / "wt_tick"
    detector.watch(
        project_id=pid,
        worktree=wt,
        module_order=3,
        attempt=2,
        branch="gladron/mod-3",
        baseline_sha="0" * 40,
    )

    try:
        # Initial tick at t=1000.0 -> no probe, no stall
        detector.tick()
        assert len(probes) == 0
        assert len(stalls) == 0

        # Advance to t=1025.0 (25s quiescence >= 20.0s) -> 1 probe fired
        clock_time = 1025.0
        detector.tick()
        assert len(probes) == 1
        assert probes[0] == (pid, 2)

        # Advance without activity -> probe not fired again during same quiet period
        clock_time = 1030.0
        detector.tick()
        assert len(probes) == 1

        # Activity occurs at t=1035.0
        clock_time = 1035.0
        detector.notify_fs_activity(pid, wt / "work.py")

        # At t=1045.0 (10s since activity < 20s) -> no new probe
        clock_time = 1045.0
        detector.tick()
        assert len(probes) == 1

        # At t=1060.0 (25s since activity >= 20s) -> second probe fired
        clock_time = 1060.0
        detector.tick()
        assert len(probes) == 2

        # Advance past stall timeout (t=1105.0, elapsed = 105.0 >= 100.0) -> stall fired
        clock_time = 1105.0
        detector.tick()
        assert len(stalls) == 1
        assert stalls[0] == (pid, 3, 2)

        # Subsequent tick -> stall not repeated
        clock_time = 1110.0
        detector.tick()
        assert len(stalls) == 1
    finally:
        detector.unwatch(pid)


def test_completion_detector_stall_suppressed_by_completion(tmp_path: Path) -> None:
    clock_time = 1000.0

    def mock_clock() -> float:
        return clock_time

    stalls: list[tuple[str, int, int]] = []
    signals: list[CompletionSignal] = []

    detector = CompletionDetector(
        on_signal=signals.append,
        on_probe=lambda *_: None,
        on_stall=lambda p, m, a: stalls.append((p, m, a)),
        clock=mock_clock,
        quiescence_s=20.0,
        stall_timeout_s=50.0,
    )

    pid = "proj_stall_suppressed"
    detector.watch(
        project_id=pid,
        worktree=tmp_path / "wt_ss",
        module_order=1,
        attempt=1,
        branch="gladron/mod-1",
        baseline_sha="0" * 40,
    )

    try:
        # Signal completion at t=1010.0
        clock_time = 1010.0
        detector.feed_adapter_finished(pid, commit_sha="sha1")
        assert len(signals) == 1

        # Advance past stall timeout at t=1060.0 (elapsed 60.0s > 50.0s)
        clock_time = 1060.0
        detector.tick()
        # Stall is suppressed because completion was signaled!
        assert len(stalls) == 0
    finally:
        detector.unwatch(pid)


def test_completion_detector_reentrant_unwatch(tmp_path: Path) -> None:
    detector: CompletionDetector | None = None

    def on_signal_callback(signal: CompletionSignal) -> None:
        if detector is not None:
            # Re-entrant unwatch must not deadlock
            detector.unwatch(signal.project_id)

    detector = CompletionDetector(
        on_signal=on_signal_callback,
        on_probe=lambda *_: None,
        on_stall=lambda *_: None,
    )

    pid = "proj_reentrant"
    detector.watch(
        project_id=pid,
        worktree=tmp_path / "wt_reentrant",
        module_order=1,
        attempt=1,
        branch="main",
        baseline_sha="0" * 40,
    )

    detector.feed_adapter_finished(pid, commit_sha="fin")
    # Project unwatched without deadlocking
    assert detector._watches.get(pid) is None


def test_completion_detector_dedupe_bound(tmp_path: Path) -> None:
    signals: list[CompletionSignal] = []
    detector = CompletionDetector(
        on_signal=signals.append,
        on_probe=lambda *_: None,
        on_stall=lambda *_: None,
    )

    pid = "proj_dedupe"
    detector.watch(
        project_id=pid,
        worktree=tmp_path / "wt_dedupe",
        module_order=1,
        attempt=1,
        branch="main",
        baseline_sha="0" * 40,
    )

    try:
        # Emit 1050 distinct signals
        for i in range(1050):
            detector.feed_adapter_finished(pid, commit_sha=f"sha_{i}")

        assert len(signals) == 1050
        assert len(detector._dedupe_keys) == 1000
    finally:
        detector.unwatch(pid)
