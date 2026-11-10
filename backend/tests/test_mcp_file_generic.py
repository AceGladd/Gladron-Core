"""Tests for McpFileAdapter, GUI nudge notification, and GenericCliAdapter."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from app.core.enums import FailureClass
from app.core.errors import ValidationFailure
from app.git.completion import parse_handoff
from app.workers.base import (
    TaskPackage,
    WorkerState,
)
from app.workers.generic_cli import (
    CliManifest,
    GenericCliAdapter,
    load_manifest,
)
from app.workers.mcp_file import (
    McpFileAdapter,
    NudgeChannel,
)
from app.workers.process import ManagedProcess


class RecordingNudgeChannel(NudgeChannel):
    """Test channel recording dispatched nudges and tracking availability."""

    def __init__(self, *, is_available: bool = True) -> None:
        self.is_available: bool = is_available
        self.nudges: list[tuple[TaskPackage, str]] = []

    async def nudge(self, task: TaskPackage, text: str) -> None:
        self.nudges.append((task, text))

    def available(self) -> bool:
        return self.is_available


def _fake_worker_path() -> Path:
    return (Path(__file__).parent / "support" / "fake_worker.py").resolve()


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Tester"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "tester@test.local"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    (path / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=path, check=True, capture_output=True
    )


def _make_task(
    cwd: Path,
    *,
    prompt_text: str = "# Work to perform\nImplement feature.",
    module_order: int = 1,
) -> TaskPackage:
    task_dir = cwd / ".gladron" / "tasks"
    task_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = task_dir / f"task_{module_order}.md"
    handoff_path = cwd / ".gladron" / "handoff" / f"mod-{module_order}.json"

    return TaskPackage(
        task_id="task_test_01",
        project_id="proj_test_01",
        module_id="mod_test_01",
        module_order=module_order,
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
# McpFileAdapter Tests
# ============================================================================


def test_mcp_file_probe_matrix() -> None:
    """Verify probe returns expected status across all 4 registration/availability combinations."""
    # 1. Both registered and nudge available
    ch1 = RecordingNudgeChannel(is_available=True)
    adapter1 = McpFileAdapter(nudge=ch1, mcp_registered=lambda: True)
    res1 = adapter1.probe()
    assert res1.ok is True
    assert "mcp registered and nudge available" in res1.detail

    # 2. Only MCP registered
    ch2 = RecordingNudgeChannel(is_available=False)
    adapter2 = McpFileAdapter(nudge=ch2, mcp_registered=lambda: True)
    res2 = adapter2.probe()
    assert res2.ok is True
    assert res2.detail == "mcp registered"

    # 3. Only nudge available
    ch3 = RecordingNudgeChannel(is_available=True)
    adapter3 = McpFileAdapter(nudge=ch3, mcp_registered=lambda: False)
    res3 = adapter3.probe()
    assert res3.ok is True
    assert res3.detail == "nudge channel available"

    # 4. Neither available
    ch4 = RecordingNudgeChannel(is_available=False)
    adapter4 = McpFileAdapter(nudge=ch4, mcp_registered=lambda: False)
    res4 = adapter4.probe()
    assert res4.ok is False
    assert "neither mcp registered nor nudge channel available" in res4.detail


@pytest.mark.asyncio
async def test_mcp_file_dispatch_writes_task_and_sends_bounded_nudge(tmp_path: Path) -> None:
    """Verify dispatch writes the task file and sends a nudge under 500 chars with relative path."""
    channel = RecordingNudgeChannel(is_available=True)
    adapter = McpFileAdapter(nudge=channel, mcp_registered=lambda: True)

    long_body = "Instructions:\n" + ("Do step A and verify B.\n" * 200)
    task = _make_task(tmp_path, prompt_text=long_body)

    handle = await adapter.dispatch(task)

    # 1. Verify task file was written atomically to task.prompt_path
    assert task.prompt_path.is_file()
    assert task.prompt_path.read_text(encoding="utf-8") == long_body

    # 2. Verify nudge was received
    assert len(channel.nudges) == 1
    dispatched_task, nudge_text = channel.nudges[0]
    assert dispatched_task == task

    # 3. Verify nudge constraints: < 500 characters, contains relative path, excludes prompt body
    assert len(nudge_text) < 500
    rel_path = task.prompt_path.relative_to(task.cwd).as_posix()
    assert rel_path in nudge_text
    assert "Do step A and verify B." not in nudge_text

    # 4. Verify dispatch handle attributes
    assert handle.adapter == "mcp_file"
    assert handle.pid is None
    assert handle.extra["mode"] == "file+nudge"
    assert handle.extra["cwd"] == str(tmp_path)
    assert handle.extra["handoff"] == str(task.handoff_path)


@pytest.mark.asyncio
async def test_mcp_file_poll_running_then_finished(tmp_path: Path) -> None:
    """Verify poll reports RUNNING until handoff file exists, then transitions to FINISHED."""
    channel = RecordingNudgeChannel(is_available=True)
    adapter = McpFileAdapter(nudge=channel, mcp_registered=lambda: True)

    task = _make_task(tmp_path)
    handle = await adapter.dispatch(task)

    # Before handoff file exists
    poll1 = await adapter.poll(handle)
    assert poll1.state == WorkerState.RUNNING
    assert poll1.exit_code is None

    # Create handoff file
    task.handoff_path.parent.mkdir(parents=True, exist_ok=True)
    task.handoff_path.write_text('{"status": "ok"}', encoding="utf-8")

    # After handoff file exists
    poll2 = await adapter.poll(handle)
    assert poll2.state == WorkerState.FINISHED
    assert poll2.exit_code == 0
    assert "handoff file detected" in poll2.detail


@pytest.mark.asyncio
async def test_mcp_file_cancel_writes_marker(tmp_path: Path) -> None:
    """Verify cancel writes .gladron/CANCEL marker file inside working directory."""
    channel = RecordingNudgeChannel(is_available=True)
    adapter = McpFileAdapter(nudge=channel, mcp_registered=lambda: True)

    task = _make_task(tmp_path)
    handle = await adapter.dispatch(task)

    cancel_marker = tmp_path / ".gladron" / "CANCEL"
    assert not cancel_marker.exists()

    await adapter.cancel(handle)
    assert cancel_marker.is_file()
    assert cancel_marker.read_text(encoding="utf-8").strip() == "CANCELLED"


# ============================================================================
# GenericCliAdapter & CliManifest Tests
# ============================================================================


def test_load_manifest_valid(tmp_path: Path) -> None:
    """Verify loading a valid TOML manifest populates all CliManifest fields."""
    manifest_path = tmp_path / "worker.toml"
    content = """
name = "custom_tool"
command = ["custom_tool", "--task", "{prompt_file}", "--cwd", "{cwd}"]
prompt_via = "file"
cwd_mode = "process_cwd"
quota_patterns = ["quota exceeded", "429"]
auth_patterns = ["unauthorized", "login required"]
version_args = ["custom_tool", "--version"]
timeout_s = 120.0
"""
    manifest_path.write_text(content, encoding="utf-8")

    manifest = load_manifest(manifest_path)
    assert manifest.name == "custom_tool"
    assert manifest.command == ("custom_tool", "--task", "{prompt_file}", "--cwd", "{cwd}")
    assert manifest.prompt_via == "file"
    assert manifest.cwd_mode == "process_cwd"
    assert manifest.quota_patterns == ("quota exceeded", "429")
    assert manifest.auth_patterns == ("unauthorized", "login required")
    assert manifest.version_args == ("custom_tool", "--version")
    assert manifest.timeout_s == 120.0


def test_load_manifest_validation_failures(tmp_path: Path) -> None:
    """Verify load_manifest raises ValidationFailure on invalid configurations."""
    # 1. Non-existent file
    with pytest.raises(ValidationFailure, match="manifest file not found"):
        load_manifest(tmp_path / "missing.toml")

    # 2. Syntax error in TOML
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("name = [invalid toml", encoding="utf-8")
    with pytest.raises(ValidationFailure, match="failed to parse manifest TOML"):
        load_manifest(bad_toml)

    # 3. Missing name
    no_name = tmp_path / "no_name.toml"
    no_name.write_text('command = ["tool"]\n', encoding="utf-8")
    with pytest.raises(ValidationFailure, match="manifest missing valid name"):
        load_manifest(no_name)

    # 4. Empty command
    no_cmd = tmp_path / "no_cmd.toml"
    no_cmd.write_text('name = "test"\ncommand = []\n', encoding="utf-8")
    with pytest.raises(ValidationFailure, match="manifest command must be a non-empty list"):
        load_manifest(no_cmd)

    # 5. Invalid prompt_via
    bad_prompt = tmp_path / "bad_prompt.toml"
    bad_prompt.write_text('name = "test"\ncommand = ["tool"]\nprompt_via = "invalid"\n', encoding="utf-8")
    with pytest.raises(ValidationFailure, match="invalid prompt_via"):
        load_manifest(bad_prompt)

    # 6. Unsupported cwd_mode
    bad_cwd = tmp_path / "bad_cwd.toml"
    bad_cwd.write_text('name = "test"\ncommand = ["tool"]\ncwd_mode = "flag"\n', encoding="utf-8")
    with pytest.raises(ValidationFailure, match="unsupported cwd_mode"):
        load_manifest(bad_cwd)

    # 7. Non-positive timeout
    bad_timeout = tmp_path / "bad_timeout.toml"
    bad_timeout.write_text('name = "test"\ncommand = ["tool"]\ntimeout_s = -5.0\n', encoding="utf-8")
    with pytest.raises(ValidationFailure, match="timeout_s must be positive"):
        load_manifest(bad_timeout)


@pytest.mark.parametrize(
    "shell_exe",
    [
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "sh",
        "bash",
        r"C:\Windows\System32\cmd.exe",
        "/bin/sh",
        "/usr/bin/bash",
    ],
)
def test_load_manifest_rejects_shells(tmp_path: Path, shell_exe: str) -> None:
    """Verify load_manifest strictly forbids invoking shell executables directly."""
    manifest_path = tmp_path / "shell.toml"
    escaped = shell_exe.replace("\\", "\\\\")
    content = f"""
name = "shell_worker"
command = ["{escaped}", "-c", "echo hello"]
"""
    manifest_path.write_text(content, encoding="utf-8")

    with pytest.raises(ValidationFailure, match="shell executable not permitted"):
        load_manifest(manifest_path)


class CapturingProcess:
    """Mock process capturing execution arguments without spawning processes."""

    def __init__(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        env_allowlist: Sequence[str],
        stdin_text: str | None = None,
    ) -> None:
        self.args: tuple[str, ...] = tuple(args)
        self.cwd: Path = cwd
        self.stdin_text: str | None = stdin_text
        self.is_running: bool = False

    def start(self) -> int:
        return 99999

    def poll(self) -> int:
        return 0

    def stdout_tail(self) -> str:
        return "stdout mock"

    def stderr_tail(self) -> str:
        return ""

    def close(self) -> None:
        self.is_running = False


@pytest.mark.asyncio
async def test_generic_cli_placeholder_substitution(tmp_path: Path) -> None:
    """Verify placeholder substitution replaces {prompt_file}, {instruction}, and {cwd} safely."""
    captured: list[CapturingProcess] = []

    def factory(
        args: Sequence[str],
        *,
        cwd: Path,
        env_allowlist: Sequence[str],
        stdin_text: str | None = None,
    ) -> ManagedProcess:
        cp = CapturingProcess(args, cwd=cwd, env_allowlist=env_allowlist, stdin_text=stdin_text)
        captured.append(cp)
        return cp  # type: ignore[return-value]  # type check workaround

    manifest = CliManifest(
        name="placeholder_test",
        command=("my_tool", "--task", "{prompt_file}", "--instruction", "{instruction}", "--dir", "{cwd}"),
        prompt_via="file",
        cwd_mode="process_cwd",
        quota_patterns=(),
        auth_patterns=(),
        version_args=("my_tool", "--version"),
        timeout_s=30.0,
    )
    adapter = GenericCliAdapter(manifest, runner_factory=factory)

    huge_prompt = "Large Prompt Content:\n" + ("Line with secret instructions.\n" * 100)
    task = _make_task(tmp_path, prompt_text=huge_prompt)

    handle = await adapter.dispatch(task)
    assert handle.adapter == "placeholder_test"

    assert len(captured) == 1
    proc = captured[0]

    # Verify {prompt_file} is relative POSIX path
    rel_path = task.prompt_path.relative_to(task.cwd).as_posix()
    assert proc.args[2] == rel_path

    # Verify {instruction} contains instruction with relative path and does NOT contain prompt body
    instruction_arg = proc.args[4]
    assert instruction_arg == f"Read the file {rel_path} and execute it exactly."
    assert "Line with secret instructions." not in instruction_arg

    # Verify {cwd} is task.cwd
    assert proc.args[6] == str(task.cwd)


@pytest.mark.asyncio
async def test_generic_cli_dispatch_fake_worker_ok_end_to_end(tmp_path: Path) -> None:
    """Verify running fake_worker with mode 'ok' finishes cleanly, commits, and writes handoff."""
    _init_git_repo(tmp_path)
    fake_script = _fake_worker_path()

    manifest = CliManifest(
        name="fake_worker_ok",
        command=(
            sys.executable,
            str(fake_script),
            "--task",
            "{prompt_file}",
            "--repo",
            "{cwd}",
            "--mode",
            "ok",
            "--module-order",
            "1",
        ),
        prompt_via="file",
        cwd_mode="process_cwd",
        quota_patterns=("quota exceeded", "resource exhausted", r"429\b"),
        auth_patterns=("authentication required", "please log in", r"401\b"),
        version_args=(sys.executable, "-c", "print('fake_worker v1.0')"),
        timeout_s=30.0,
    )

    adapter = GenericCliAdapter(manifest)

    # 1. Test probe
    probe_res = adapter.probe()
    assert probe_res.ok is True
    assert "fake_worker v1.0" in probe_res.detail

    # 2. Dispatch task
    task = _make_task(tmp_path, module_order=1)
    handle = await adapter.dispatch(task)
    assert handle.pid is not None

    # 3. Poll until finished (maximum 10 seconds)
    poll_res = await adapter.poll(handle)
    for _ in range(50):
        if poll_res.state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.1)
        poll_res = await adapter.poll(handle)

    assert poll_res.state == WorkerState.FINISHED
    assert poll_res.exit_code == 0
    assert poll_res.failure_class is None

    # 4. Verify git commit marker is present
    log_res = await asyncio.to_thread(
        subprocess.run,
        ["git", "log", "-1", "--pretty=%s"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[GLADRON-MOD-1] fake work" in log_res.stdout

    # 5. Verify handoff file is present and valid JSON
    assert task.handoff_path.is_file()
    handoff = parse_handoff(task.handoff_path)
    assert handoff.module == 1
    assert handoff.attempt == 1
    assert handoff.status == "done"


@pytest.mark.asyncio
async def test_generic_cli_quota_and_auth_classification(tmp_path: Path) -> None:
    """Verify failed worker output is classified into QUOTA or INFRA failure classes."""
    _init_git_repo(tmp_path)
    fake_script = _fake_worker_path()

    # 1. Quota failure
    quota_manifest = CliManifest(
        name="fake_quota",
        command=(
            sys.executable,
            str(fake_script),
            "--task",
            "{prompt_file}",
            "--repo",
            "{cwd}",
            "--mode",
            "quota",
        ),
        prompt_via="file",
        cwd_mode="process_cwd",
        quota_patterns=("quota exceeded", "resource exhausted", r"429\b"),
        auth_patterns=("authentication required", "please log in", r"401\b"),
        version_args=(sys.executable, "-c", "print('ok')"),
        timeout_s=30.0,
    )
    quota_adapter = GenericCliAdapter(quota_manifest)
    quota_task = _make_task(tmp_path, module_order=2)
    quota_handle = await quota_adapter.dispatch(quota_task)

    for _ in range(50):
        quota_poll = await quota_adapter.poll(quota_handle)
        if quota_poll.state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.1)

    assert quota_poll.state == WorkerState.FAILED
    assert quota_poll.exit_code == 1
    assert quota_poll.failure_class == FailureClass.QUOTA

    # 2. Auth failure
    auth_manifest = CliManifest(
        name="fake_auth",
        command=(
            sys.executable,
            str(fake_script),
            "--task",
            "{prompt_file}",
            "--repo",
            "{cwd}",
            "--mode",
            "auth",
        ),
        prompt_via="file",
        cwd_mode="process_cwd",
        quota_patterns=("quota exceeded", "resource exhausted", r"429\b"),
        auth_patterns=("authentication required", "please log in", r"401\b"),
        version_args=(sys.executable, "-c", "print('ok')"),
        timeout_s=30.0,
    )
    auth_adapter = GenericCliAdapter(auth_manifest)
    auth_task = _make_task(tmp_path, module_order=3)
    auth_handle = await auth_adapter.dispatch(auth_task)

    for _ in range(50):
        auth_poll = await auth_adapter.poll(auth_handle)
        if auth_poll.state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.1)

    assert auth_poll.state == WorkerState.FAILED
    assert auth_poll.exit_code == 1
    assert auth_poll.failure_class == FailureClass.INFRA


@pytest.mark.asyncio
async def test_generic_cli_cancel_kills_hanging_fake_worker(tmp_path: Path) -> None:
    """Verify cancel terminates a hanging fake worker process."""
    _init_git_repo(tmp_path)
    fake_script = _fake_worker_path()

    manifest = CliManifest(
        name="fake_hang",
        command=(
            sys.executable,
            str(fake_script),
            "--task",
            "{prompt_file}",
            "--repo",
            "{cwd}",
            "--mode",
            "hang",
        ),
        prompt_via="file",
        cwd_mode="process_cwd",
        quota_patterns=(),
        auth_patterns=(),
        version_args=(sys.executable, "-c", "print('ok')"),
        timeout_s=30.0,
    )
    adapter = GenericCliAdapter(manifest)
    task = _make_task(tmp_path, module_order=4)

    handle = await adapter.dispatch(task)
    assert handle.pid is not None

    # Wait for process to start
    await asyncio.sleep(0.2)
    poll1 = await adapter.poll(handle)
    assert poll1.state == WorkerState.RUNNING

    # Cancel hanging process
    await adapter.cancel(handle)
    await asyncio.sleep(0.2)

    # Process handle is closed and removed
    poll2 = await adapter.poll(handle)
    assert poll2.state == WorkerState.UNKNOWN
