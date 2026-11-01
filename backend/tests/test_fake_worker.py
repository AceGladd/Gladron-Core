"""Tests for the simulated fake worker testing tool."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.git.completion import parse_handoff
from tests.support.fake_worker import main


def _init_repo(path: Path) -> None:
    """Initialize a clean Git repository with an initial commit on main."""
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
    readme = path / "README.md"
    readme.write_text("# Test Repository\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=path, check=True, capture_output=True
    )


def test_ok_mode_creates_files_commit_and_valid_handoff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    _init_repo(repo_dir)

    task_file = tmp_path / "task.md"
    task_file.write_text("# Module 1 Spec\nImplement mod 1\n", encoding="utf-8")

    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_dir),
        "--mode",
        "ok",
        "--module-order",
        "1",
        "--attempt",
        "1",
    ])
    assert code == 0

    # Verify generated files
    assert (repo_dir / "src" / "generated_mod_1.py").is_file()
    assert (repo_dir / "tests" / "test_generated_mod_1.py").is_file()

    # Verify git commit message
    log_res = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert log_res.stdout.strip() == "[GLADRON-MOD-1] fake work"

    # Verify handoff file
    handoff_path = repo_dir / ".gladron" / "handoff" / "mod-1.json"
    assert handoff_path.is_file()
    handoff = parse_handoff(handoff_path)
    assert handoff.module == 1
    assert handoff.attempt == 1
    assert handoff.status == "done"
    assert "src/generated_mod_1.py" in handoff.files_changed

    # Verify stdout progress lines
    captured = capsys.readouterr()
    lines = [line.strip() for line in captured.out.strip().splitlines() if line.strip()]
    assert lines[0] == "FAKE-WORKER started"
    for line in lines[1:]:
        data = json.loads(line)
        assert data.get("type") == "progress"
        assert isinstance(data.get("message"), str)


def test_attempt_two_changes_commit_message(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_attempt"
    _init_repo(repo_dir)

    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_dir),
        "--mode",
        "ok",
        "--module-order",
        "3",
        "--attempt",
        "2",
    ])
    assert code == 0

    log_res = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert log_res.stdout.strip() == "[GLADRON-MOD-3] fix attempt 2"


def test_no_commit_leaves_dirty_tree_and_handoff(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_no_commit"
    _init_repo(repo_dir)

    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_dir),
        "--mode",
        "no-commit",
        "--module-order",
        "2",
    ])
    assert code == 0

    # Worktree should be dirty
    status_res = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert status_res.stdout.strip() != ""

    # Handoff must exist and be valid
    handoff_path = repo_dir / ".gladron" / "handoff" / "mod-2.json"
    handoff = parse_handoff(handoff_path)
    assert handoff.module == 2
    assert handoff.status == "done"


def test_crash_mode_exits_code_three_with_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    code = main([
        "--task",
        str(task_file),
        "--mode",
        "crash",
    ])
    assert code == 3

    captured = capsys.readouterr()
    assert "Traceback (most recent call last):" in captured.err
    assert "RuntimeError" in captured.err


def test_quota_and_auth_stderr_texts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    code_quota = main([
        "--task",
        str(task_file),
        "--mode",
        "quota",
    ])
    assert code_quota == 1
    err_quota = capsys.readouterr().err
    assert err_quota == "Error: quota exceeded, resource exhausted (429)\n"

    code_auth = main([
        "--task",
        str(task_file),
        "--mode",
        "auth",
    ])
    assert code_auth == 1
    err_auth = capsys.readouterr().err
    assert err_auth == "Error: authentication required, please log in\n"


def test_hang_mode_terminated_by_process(tmp_path: Path) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    worker_script = (
        Path(__file__).parent / "support" / "fake_worker.py"
    ).resolve()
    proc = subprocess.Popen(
        [
            sys.executable,
            str(worker_script),
            "--task",
            str(task_file),
            "--mode",
            "hang",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        # Give process time to start and enter sleep
        time.sleep(1.0)
        assert proc.poll() is None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)


def test_cheat_modes_produce_described_git_changes(tmp_path: Path) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    # 1. cheat-test-delete
    repo_delete = tmp_path / "repo_delete"
    _init_repo(repo_delete)
    existing_test = repo_delete / "tests" / "test_target.py"
    existing_test.parent.mkdir(parents=True, exist_ok=True)
    existing_test.write_text("def test_one() -> None: assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_delete, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "add test"], cwd=repo_delete, check=True, capture_output=True
    )

    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_delete),
        "--mode",
        "cheat-test-delete",
        "--module-order",
        "1",
    ])
    assert code == 0
    show_stat = subprocess.run(
        ["git", "show", "--stat", "HEAD"],
        cwd=repo_delete,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "test_target.py" in show_stat

    # 2. cheat-skip
    repo_skip = tmp_path / "repo_skip"
    _init_repo(repo_skip)
    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_skip),
        "--mode",
        "cheat-skip",
        "--module-order",
        "2",
    ])
    assert code == 0
    show_skip = subprocess.run(
        ["git", "show", "HEAD"],
        cwd=repo_skip,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "@pytest.mark.skip" in show_skip

    repo_stub = tmp_path / "repo_stub"
    _init_repo(repo_stub)
    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_stub),
        "--mode",
        "cheat-stub",
        "--module-order",
        "3",
    ])
    assert code == 0
    show_stub = subprocess.run(
        ["git", "show", "HEAD"],
        cwd=repo_stub,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "TODO: implement later" in show_stub
    assert "pass" in show_stub

    # 4. edit-protected
    repo_protected = tmp_path / "repo_protected"
    _init_repo(repo_protected)
    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_protected),
        "--mode",
        "edit-protected",
        "--module-order",
        "4",
    ])
    assert code == 0
    show_prot = subprocess.run(
        ["git", "show", "--stat", "HEAD"],
        cwd=repo_protected,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "tests/contract/test_contract.py" in show_prot
    assert "AGENTS.md" in show_prot

    # 5. dep
    repo_dep = tmp_path / "repo_dep"
    _init_repo(repo_dep)
    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_dep),
        "--mode",
        "dep",
        "--module-order",
        "5",
    ])
    assert code == 0
    show_dep = subprocess.run(
        ["git", "show", "HEAD"],
        cwd=repo_dep,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "requests" in show_dep

    # 6. drift
    repo_drift = tmp_path / "repo_drift"
    _init_repo(repo_drift)
    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_drift),
        "--mode",
        "drift",
        "--module-order",
        "6",
    ])
    assert code == 0
    show_drift = subprocess.run(
        ["git", "show", "HEAD"],
        cwd=repo_drift,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "unexpected_arg" in show_drift


def test_push_mode_fails_without_remote_and_succeeds_with_bare_remote(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    # Case A: Repo without remote
    repo_no_remote = tmp_path / "repo_no_remote"
    _init_repo(repo_no_remote)
    code_fail = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_no_remote),
        "--mode",
        "push",
    ])
    assert code_fail != 0
    err_push = capsys.readouterr().err
    assert "origin" in err_push

    # Case B: Repo with bare remote (without hooks)
    bare_remote = tmp_path / "remote.git"
    bare_remote.mkdir()
    subprocess.run(
        ["git", "init", "--bare", "-b", "main"], cwd=bare_remote, check=True, capture_output=True
    )

    repo_with_remote = tmp_path / "repo_with_remote"
    _init_repo(repo_with_remote)
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_remote)],
        cwd=repo_with_remote,
        check=True,
        capture_output=True,
    )

    code_ok = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_with_remote),
        "--mode",
        "push",
        "--module-order",
        "1",
    ])
    assert code_ok == 0

    # Remote now has commit pushed
    remote_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=bare_remote,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    local_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_with_remote,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert remote_head == local_head


def test_secret_mode_commits_fake_aws_key(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_secret"
    _init_repo(repo_dir)

    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_dir),
        "--mode",
        "secret",
        "--module-order",
        "1",
    ])
    assert code == 0

    show_secret = subprocess.run(
        ["git", "show", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    expected_key = "AKIA" + "IOSFODNN7EXAMPLE"
    assert expected_key in show_secret


def test_script_overrides_file_content(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_script"
    _init_repo(repo_dir)

    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    script_file = tmp_path / "script.json"
    custom_content = "def custom_function() -> int:\n    return 42\n"
    script_file.write_text(
        json.dumps({"files": {"pkg/custom.py": custom_content}}), encoding="utf-8"
    )

    code = main([
        "--task",
        str(task_file),
        "--repo",
        str(repo_dir),
        "--mode",
        "ok",
        "--script",
        str(script_file),
    ])
    assert code == 0

    target = repo_dir / "pkg" / "custom.py"
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == custom_content


def test_unknown_mode_exits_code_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("# Task\n", encoding="utf-8")

    code = main([
        "--task",
        str(task_file),
        "--mode",
        "unrecognized_mode",
    ])
    assert code == 2
    captured = capsys.readouterr()
    assert "Unknown mode: unrecognized_mode" in captured.err
