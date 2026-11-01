"""Tests for AgyHeadlessAdapter, agy CLI facts configuration loading, and stream parsing."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.enums import FailureClass
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST
from app.workers.agy_headless import (
    AgyFacts,
    AgyHeadlessAdapter,
    load_agy_facts,
)
from app.workers.base import TaskPackage, WorkerState

TEST_ALLOWLIST: tuple[str, ...] = (*DEFAULT_ENV_ALLOWLIST, "FAKE_AGY_MODE", "FAKE_AGY_GARBAGE")


def _fake_agy_script() -> Path:
    return (Path(__file__).parent / "support" / "fake_agy.py").resolve()


def _valid_facts(
    fake_script: Path,
    *,
    prompt_via: str = "arg",
    needs_tty: bool = False,
    model_flag: str = "--model",
    missing: tuple[str, ...] = (),
) -> AgyFacts:
    return AgyFacts(
        source="spikes/out/s01",
        reviewed=True,
        executable=(sys.executable, str(fake_script)),
        print_flag="-p",
        json_flag="--output-format",
        stream_flag="stream-json",
        prompt_via=prompt_via,
        model_flag=model_flag,
        cwd_mode="process_cwd",
        needs_tty=needs_tty,
        quota_patterns=("quota exceeded", "resource exhausted", r"429\b"),
        auth_patterns=("authentication required", "please log in", r"401\b"),
        type_key="type",
        final_types=("result",),
        error_types=("error",),
        text_key="text",
        missing=missing,
    )


def _init_repo(path: Path) -> None:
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
    (path / "README.md").write_text("# Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


def _make_task(cwd: Path, *, prompt_text: str = "# Prompt\nRun task\n") -> TaskPackage:
    return TaskPackage(
        task_id="t1",
        project_id="p1",
        module_id="m1",
        module_order=1,
        attempt=1,
        prompt_text=prompt_text,
        prompt_path=cwd / ".gladron" / "tasks" / "current.md",
        cwd=cwd,
        timeout_s=30.0,
        handoff_path=cwd / ".gladron" / "handoff" / "mod-1.json",
        context_sha256="ctx_hash",
        branch="main",
    )


def test_facts_loading_default_has_missing_keys() -> None:
    facts = load_agy_facts()
    assert facts.source == "spikes/out/s01"
    assert facts.reviewed is True
    # Default facts from unverified spike have missing required fields
    assert "executable" in facts.missing
    assert "print_flag" in facts.missing
    assert "prompt_via" in facts.missing
    assert "cwd_mode" in facts.missing
    assert "type_key" in facts.missing
    assert "final_types" in facts.missing


def test_facts_loading_valid_custom_toml(tmp_path: Path) -> None:
    toml_content = (
        '[meta]\n'
        'source = "custom/test"\n'
        'reviewed = true\n\n'
        '[cli]\n'
        'executable = ["agy"]\n'
        'print_flag = "-p"\n'
        'json_flag = "--format"\n'
        'stream_flag = "stream-json"\n'
        'prompt_via = "arg"\n'
        'model_flag = "--model"\n'
        'cwd_mode = "process_cwd"\n'
        'needs_tty = false\n\n'
        '[patterns]\n'
        'quota = ["429"]\n'
        'auth = ["401"]\n\n'
        '[stream]\n'
        'type_key = "type"\n'
        'final_types = ["result"]\n'
        'error_types = ["error"]\n'
        'text_key = "text"\n'
    )
    p = tmp_path / "custom_facts.toml"
    p.write_text(toml_content, encoding="utf-8")

    facts = load_agy_facts(p)
    assert facts.missing == ()
    assert facts.executable == ("agy",)
    assert facts.prompt_via == "arg"
    assert facts.needs_tty is False


def test_probe_states(tmp_path: Path) -> None:
    script = _fake_agy_script()

    # 1. Missing facts -> not ok, details list keys
    missing_facts = _valid_facts(script, missing=("executable", "print_flag"))
    adapter_missing = AgyHeadlessAdapter(facts=missing_facts)
    res_missing = adapter_missing.probe()
    assert res_missing.ok is False
    assert "missing required facts: executable, print_flag" in res_missing.detail

    # 2. needs_tty is True -> not ok, ConPTY unavailable
    tty_facts = _valid_facts(script, needs_tty=True)
    adapter_tty = AgyHeadlessAdapter(facts=tty_facts)
    res_tty = adapter_tty.probe()
    assert res_tty.ok is False
    assert res_tty.detail == "UNVERIFIED: ConPTY not implemented"

    # 3. Executable missing / failing -> not ok
    bad_exe_facts = AgyFacts(
        source="test",
        reviewed=True,
        executable=("non_existent_binary_xyz_12345",),
        print_flag="-p",
        json_flag="",
        stream_flag="",
        prompt_via="arg",
        model_flag="",
        cwd_mode="process_cwd",
        needs_tty=False,
        quota_patterns=(),
        auth_patterns=(),
        type_key="type",
        final_types=("result",),
        error_types=(),
        text_key="text",
        missing=(),
    )
    adapter_bad = AgyHeadlessAdapter(facts=bad_exe_facts)
    res_bad = adapter_bad.probe()
    assert res_bad.ok is False

    # 4. OK with version output
    good_facts = _valid_facts(script)
    adapter_good = AgyHeadlessAdapter(facts=good_facts)
    res_good = adapter_good.probe()
    assert res_good.ok is True
    assert "agy 2.4.0 (test-fake)" in res_good.detail
    assert res_good.version == "agy 2.4.0 (test-fake)"


@pytest.mark.asyncio
async def test_dispatch_builds_expected_argv_and_never_leaks_long_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    script = _fake_agy_script()

    # Register environment variable that must not leak into worker environment
    monkeypatch.setenv("LEAKY_SECRET_VAR", "super_secret_token_123")

    unique_marker = "UNIQUE_LONG_PROMPT_BODY_MARKER_99999"
    long_prompt = f"# Specification\nHere is a massive prompt body: {unique_marker}\n"
    task = _make_task(tmp_path, prompt_text=long_prompt)

    # 1. prompt_via = "arg" with model configured
    facts_arg = _valid_facts(script, prompt_via="arg", model_flag="--model")
    adapter = AgyHeadlessAdapter(facts=facts_arg, model="gemini-2.5-pro")

    handle = await adapter.dispatch(task)
    argv_str = handle.extra.get("argv", "")

    # Short instruction passed in argv
    expected_short = "Read the file .gladron/tasks/current.md and execute it exactly."
    assert expected_short in argv_str
    # Long prompt text NEVER passed in argv
    assert unique_marker not in argv_str
    # Model flag and value included
    assert "--model gemini-2.5-pro" in argv_str

    # Verify task file written to disk inside cwd
    written_file = tmp_path / ".gladron" / "tasks" / "current.md"
    assert written_file.is_file()
    assert unique_marker in written_file.read_text(encoding="utf-8")

    await adapter.cancel(handle)

    # 2. prompt_via = "file" without model
    facts_file = _valid_facts(script, prompt_via="file")
    adapter_file = AgyHeadlessAdapter(facts=facts_file, model=None)
    handle_file = await adapter_file.dispatch(task)
    argv_file_str = handle_file.extra.get("argv", "")
    assert ".gladron/tasks/current.md" in argv_file_str
    assert unique_marker not in argv_file_str
    assert "--model" not in argv_file_str
    await adapter_file.cancel(handle_file)


@pytest.mark.asyncio
async def test_poll_lifecycle_running_and_finished(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    script = _fake_agy_script()
    facts = _valid_facts(script)
    adapter = AgyHeadlessAdapter(facts=facts, env_allowlist=TEST_ALLOWLIST)
    task = _make_task(tmp_path)

    handle = await adapter.dispatch(task)

    # Wait for completion
    for _ in range(40):
        poll_res = await adapter.poll(handle)
        if poll_res.state == WorkerState.FINISHED:
            break
        assert poll_res.state == WorkerState.RUNNING
        await asyncio.sleep(0.05)

    final_poll = await adapter.poll(handle)
    assert final_poll.state == WorkerState.FINISHED
    assert final_poll.exit_code == 0
    assert final_poll.failure_class is None

    await adapter.cancel(handle)


@pytest.mark.asyncio
async def test_poll_quota_and_auth_error_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    script = _fake_agy_script()
    facts = _valid_facts(script)
    adapter = AgyHeadlessAdapter(facts=facts, env_allowlist=TEST_ALLOWLIST)
    task = _make_task(tmp_path)

    # 1. Quota failure
    monkeypatch.setenv("FAKE_AGY_MODE", "quota")
    h_quota = await adapter.dispatch(task)
    for _ in range(30):
        res = await adapter.poll(h_quota)
        if res.state == WorkerState.FAILED:
            break
        await asyncio.sleep(0.05)

    assert res.state == WorkerState.FAILED
    assert res.failure_class == FailureClass.QUOTA
    assert res.exit_code == 1
    await adapter.cancel(h_quota)

    # 2. Auth failure
    monkeypatch.setenv("FAKE_AGY_MODE", "auth")
    h_auth = await adapter.dispatch(task)
    for _ in range(30):
        res = await adapter.poll(h_auth)
        if res.state == WorkerState.FAILED:
            break
        await asyncio.sleep(0.05)

    assert res.state == WorkerState.FAILED
    assert res.failure_class == FailureClass.INFRA
    assert res.exit_code == 1
    await adapter.cancel(h_auth)


@pytest.mark.asyncio
async def test_poll_crash_exit_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    script = _fake_agy_script()
    facts = _valid_facts(script)
    adapter = AgyHeadlessAdapter(facts=facts, env_allowlist=TEST_ALLOWLIST)
    task = _make_task(tmp_path)

    monkeypatch.setenv("FAKE_AGY_MODE", "crash")
    h_crash = await adapter.dispatch(task)
    for _ in range(30):
        res = await adapter.poll(h_crash)
        if res.state == WorkerState.FAILED:
            break
        await asyncio.sleep(0.05)

    assert res.state == WorkerState.FAILED
    # Unknown reason crash maps to INFRA
    assert res.failure_class == FailureClass.INFRA
    assert res.exit_code == 3
    await adapter.cancel(h_crash)


@pytest.mark.asyncio
async def test_hang_mode_and_cancel_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    script = _fake_agy_script()
    facts = _valid_facts(script)
    adapter = AgyHeadlessAdapter(facts=facts, env_allowlist=TEST_ALLOWLIST)
    task = _make_task(tmp_path)

    monkeypatch.setenv("FAKE_AGY_MODE", "hang")
    h_hang = await adapter.dispatch(task)
    await asyncio.sleep(0.1)

    poll_hang = await adapter.poll(h_hang)
    assert poll_hang.state == WorkerState.RUNNING

    # Cancel must terminate process and clear handles
    await adapter.cancel(h_hang)

    # Once cancelled, handle becomes unknown
    poll_after = await adapter.poll(h_hang)
    assert poll_after.state == WorkerState.UNKNOWN


@pytest.mark.asyncio
async def test_no_final_event_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    script = _fake_agy_script()
    facts = _valid_facts(script)
    adapter = AgyHeadlessAdapter(facts=facts, env_allowlist=TEST_ALLOWLIST)
    task = _make_task(tmp_path)

    monkeypatch.setenv("FAKE_AGY_MODE", "no_final")
    h_no_final = await adapter.dispatch(task)
    for _ in range(30):
        res = await adapter.poll(h_no_final)
        if res.state == WorkerState.FINISHED:
            break
        await asyncio.sleep(0.05)

    assert res.state == WorkerState.FINISHED
    assert res.exit_code == 0
    assert res.detail == "no final event; relying on commit/handoff signals"
    await adapter.cancel(h_no_final)


@pytest.mark.asyncio
async def test_json_lines_parser_tolerant_of_garbage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    script = _fake_agy_script()
    facts = _valid_facts(script)
    adapter = AgyHeadlessAdapter(facts=facts, env_allowlist=TEST_ALLOWLIST)
    task = _make_task(tmp_path)

    # Output non-JSON banner line before JSON lines
    monkeypatch.setenv("FAKE_AGY_GARBAGE", "1")
    monkeypatch.setenv("FAKE_AGY_MODE", "ok")

    handle = await adapter.dispatch(task)
    for _ in range(30):
        res = await adapter.poll(handle)
        if res.state == WorkerState.FINISHED:
            break
        await asyncio.sleep(0.05)

    assert res.state == WorkerState.FINISHED
    assert res.detail == "process finished with final event"
    await adapter.cancel(handle)
