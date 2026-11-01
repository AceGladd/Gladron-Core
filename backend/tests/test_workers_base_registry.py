"""Tests for worker base classes, task serialization, classification, and registry dispatch."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.enums import FailureClass
from app.core.errors import ConfigError, ExecError, PathEscapeError
from app.core.types import ProbeResult
from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerPoll,
    WorkerState,
    classify_text,
    write_task_file,
)
from app.workers.registry import AdapterRegistry


class FakeAdapter:
    """Configurable fake worker adapter for testing probing and dispatch fallback."""

    def __init__(
        self,
        name: str,
        *,
        ok: bool = True,
        raise_in_probe: bool = False,
        dispatch_fail_count: int = 0,
        dispatch_error: Exception | None = None,
    ) -> None:
        self.name = name
        self.ok = ok
        self.raise_in_probe = raise_in_probe
        self.dispatch_fail_count = dispatch_fail_count
        self.dispatch_error = dispatch_error
        self.dispatch_attempts = 0
        self.dispatched_tasks: list[TaskPackage] = []
        self.cancelled_handles: list[DispatchHandle] = []

    def probe(self) -> ProbeResult:
        if self.raise_in_probe:
            raise RuntimeError("Catastrophic probe exception")
        return ProbeResult(name=self.name, ok=self.ok, detail="ok" if self.ok else "unhealthy")

    async def dispatch(self, task: TaskPackage) -> DispatchHandle:
        self.dispatch_attempts += 1
        self.dispatched_tasks.append(task)

        if self.dispatch_fail_count > 0:
            self.dispatch_fail_count -= 1
            if self.dispatch_error is not None:
                raise self.dispatch_error
            raise ExecError(
                f"{self.name} connection refused",
                details={"failure_class": "INFRA"},
            )

        return DispatchHandle(
            handle_id=f"h_{self.name}_{self.dispatch_attempts}",
            adapter=self.name,
            started_at=datetime.now(UTC),
            pid=1234,
            extra={"test": "true"},
        )

    async def poll(self, handle: DispatchHandle) -> WorkerPoll:
        return WorkerPoll(
            state=WorkerState.FINISHED,
            failure_class=None,
            detail="completed successfully",
            exit_code=0,
            output_tail="",
        )

    async def cancel(self, handle: DispatchHandle) -> None:
        self.cancelled_handles.append(handle)


def _create_task(
    cwd: Path,
    prompt_path: Path,
    *,
    prompt_text: str = "# Task Title\nDo work\n",
) -> TaskPackage:
    return TaskPackage(
        task_id="t100",
        project_id="proj100",
        module_id="mod100",
        module_order=1,
        attempt=1,
        prompt_text=prompt_text,
        prompt_path=prompt_path,
        cwd=cwd,
        timeout_s=120.0,
        handoff_path=cwd / ".gladron" / "handoff" / "mod-1.json",
        context_sha256="ctx_hash_123",
        branch="gladron/mod-1",
    )


def test_write_task_file_inside_cwd_and_excludes(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "tester@test.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("# Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    target_prompt = repo_dir / ".gladron" / "tasks" / "current.md"
    task = _create_task(
        repo_dir,
        target_prompt,
        prompt_text="Line 1\r\nLine 2\rLine 3\n",
    )

    written_path = write_task_file(task)
    assert written_path == target_prompt
    assert written_path.is_file()

    # Verify UTF-8 and LF normalization
    raw_bytes = written_path.read_bytes()
    assert b"\r" not in raw_bytes
    assert raw_bytes.decode("utf-8") == "Line 1\nLine 2\nLine 3\n"

    # Verify .gladron directory created and excluded from git status
    assert (repo_dir / ".gladron").is_dir()
    exclude_file = repo_dir / ".git" / "info" / "exclude"
    assert exclude_file.is_file()
    assert ".gladron/" in exclude_file.read_text(encoding="utf-8")

    git_status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert git_status == ""


def test_write_task_file_refuses_path_outside_cwd(tmp_path: Path) -> None:
    repo_dir = tmp_path / "worktree"
    repo_dir.mkdir()
    outside_file = tmp_path / "escaping_task.md"

    task = _create_task(repo_dir, outside_file)
    with pytest.raises(PathEscapeError):
        write_task_file(task)


def test_classify_text_matrix() -> None:
    quota_pats = ["quota exceeded", "resource exhausted", r"429\b"]
    auth_pats = ["authentication required", "please log in", r"401\b", r"403\b"]

    # 1. Quota matches
    assert (
        classify_text(
            "Error: quota exceeded, resource exhausted (429)",
            quota_patterns=quota_pats,
            auth_patterns=auth_pats,
        )
        == FailureClass.QUOTA
    )
    assert (
        classify_text(
            "HTTP 429 Too Many Requests",
            quota_patterns=quota_pats,
            auth_patterns=auth_pats,
        )
        == FailureClass.QUOTA
    )

    # 2. Auth matches
    assert (
        classify_text(
            "Error: Authentication Required, please log in",
            quota_patterns=quota_pats,
            auth_patterns=auth_pats,
        )
        == FailureClass.INFRA
    )
    assert (
        classify_text(
            "Status 401 Unauthorized",
            quota_patterns=quota_pats,
            auth_patterns=auth_pats,
        )
        == FailureClass.INFRA
    )

    # 3. Both present -> quota checked first
    assert (
        classify_text(
            "Quota exceeded and authentication required",
            quota_patterns=quota_pats,
            auth_patterns=auth_pats,
        )
        == FailureClass.QUOTA
    )

    # 4. Neither matches
    assert (
        classify_text(
            "SyntaxError: invalid syntax at line 42",
            quota_patterns=quota_pats,
            auth_patterns=auth_pats,
        )
        is None
    )
    assert (
        classify_text(
            "",
            quota_patterns=quota_pats,
            auth_patterns=auth_pats,
        )
        is None
    )


def test_registry_unknown_priority_name() -> None:
    adapters: Mapping[str, FakeAdapter] = {"a1": FakeAdapter("a1")}
    with pytest.raises(ConfigError, match="Unknown adapter name in priority: missing"):
        AdapterRegistry(adapters, priority=["a1", "missing"])


@pytest.mark.asyncio
async def test_registry_probe_all_and_exception_handling() -> None:
    a1 = FakeAdapter("a1", ok=True)
    a2 = FakeAdapter("a2", ok=False)
    a3 = FakeAdapter("a3", raise_in_probe=True)

    registry = AdapterRegistry({"a1": a1, "a2": a2, "a3": a3}, priority=["a1", "a2", "a3"])
    probes = await registry.probe_all()

    assert probes["a1"].ok is True
    assert probes["a1"].detail == "ok"

    assert probes["a2"].ok is False
    assert probes["a2"].detail == "unhealthy"

    # Exception in probe becomes ProbeResult(ok=False, detail=<class name>)
    assert probes["a3"].ok is False
    assert probes["a3"].detail == "RuntimeError"


@pytest.mark.asyncio
async def test_registry_select_priority_and_failing_probes() -> None:
    a1 = FakeAdapter("a1", ok=False)
    a2 = FakeAdapter("a2", ok=True)
    a3 = FakeAdapter("a3", ok=True)

    registry = AdapterRegistry({"a1": a1, "a2": a2, "a3": a3}, priority=["a1", "a2", "a3"])

    # a1 fails probe, a2 selected
    selected = await registry.select()
    assert selected.name == "a2"

    # With a2 excluded, a3 selected
    selected_ex = await registry.select(exclude=["a2"])
    assert selected_ex.name == "a3"

    # When all eligible fail or are excluded -> ExecError with probe details
    with pytest.raises(ExecError, match="no worker adapter available") as exc_info:
        await registry.select(exclude=["a2", "a3"])
    details = exc_info.value.details
    assert "probes" in details


@pytest.mark.asyncio
async def test_dispatch_fallback_exact_sleeps_and_next_adapter(tmp_path: Path) -> None:
    # Adapter A fails 4 times (1 initial + 3 retries), so exhausts retries and falls back
    a1 = FakeAdapter("a1", ok=True, dispatch_fail_count=4)
    a2 = FakeAdapter("a2", ok=True, dispatch_fail_count=0)

    registry = AdapterRegistry({"a1": a1, "a2": a2}, priority=["a1", "a2"])
    task = _create_task(tmp_path, tmp_path / "prompt.md")

    sleep_calls: list[float] = []

    async def mock_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    adapter, handle = await registry.dispatch_with_fallback(
        task,
        max_infra_retries=3,
        sleep=mock_sleep,
    )

    # Fallback to second adapter
    assert adapter.name == "a2"
    assert handle.adapter == "a2"

    # Exact exponential backoff sleeps: 1.0, 2.0, 4.0
    assert sleep_calls == [1.0, 2.0, 4.0]

    # Verify attempts log records
    log = registry.attempts_log
    assert any("a1: dispatch attempt 1" in entry for entry in log)
    assert any("a1: backoff sleep 1.0s" in entry for entry in log)
    assert any("a1: backoff sleep 2.0s" in entry for entry in log)
    assert any("a1: backoff sleep 4.0s" in entry for entry in log)
    assert any("a1: retries exhausted, excluding and falling back" in entry for entry in log)
    assert any("a2: dispatch attempt 1" in entry for entry in log)
    assert any("a2: dispatch succeeded" in entry for entry in log)


@pytest.mark.asyncio
async def test_dispatch_quota_stops_everything(tmp_path: Path) -> None:
    quota_error = ExecError("Rate limited: quota exhausted", details={"failure_class": "QUOTA"})
    a1 = FakeAdapter("a1", ok=True, dispatch_fail_count=1, dispatch_error=quota_error)
    a2 = FakeAdapter("a2", ok=True, dispatch_fail_count=0)

    registry = AdapterRegistry({"a1": a1, "a2": a2}, priority=["a1", "a2"])
    task = _create_task(tmp_path, tmp_path / "prompt.md")

    sleep_calls: list[float] = []

    async def mock_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    with pytest.raises(ExecError) as exc_info:
        await registry.dispatch_with_fallback(task, sleep=mock_sleep)

    # Quota failure details preserved
    assert exc_info.value.details.get("failure_class") == "QUOTA"

    # No retry sleeps occurred
    assert sleep_calls == []

    # Second adapter was never tried
    assert a2.dispatch_attempts == 0
    assert any("QUOTA failure" in entry for entry in registry.attempts_log)
