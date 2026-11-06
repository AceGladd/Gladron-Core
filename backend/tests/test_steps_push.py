"""Tests for post-pass push orchestration, workflow synchronization, and CI tracking."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal

import pytest

from app.core.config import Settings
from app.core.ports import PushResult
from app.core.redactor import get_redactor
from app.core.steps_push import GitPushAdapter, ci_failure_followup
from app.git.hooks import generate_secret, install_hooks
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.pipeline.outer_loop import WorkflowSpec
from app.techintel.tech_lock import Component, TechLock, WindowsInfo

VALID_SHA1: Final[str] = "a" * 40
VALID_SHA2: Final[str] = "b" * 40
VALID_SHA3: Final[str] = "c" * 40
VALID_SHA4: Final[str] = "d" * 40


def _init_local_repo(path: Path) -> GitRepo:
    """Initialize a git repository with standard test configuration."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Gladron Test"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@gladron.local"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    return GitRepo(path)


def _init_bare_remote(path: Path) -> Path:
    """Initialize a bare git repository to serve as remote."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare"], cwd=path, check=True, capture_output=True)
    return path


def _make_action_component(name: str, sha: str, tag: str) -> Component:
    """Create a TechLock Component representing a pinned GitHub Action."""
    return Component(
        id=name,
        kind="github-action",
        pinned=tag,
        pinned_released_at="2026-01-01T00:00:00Z",
        latest_stable=tag,
        latest_released_at="2026-01-01T00:00:00Z",
        status="CURRENT",
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=True, native_build_required=False),
        rejected_newer=[],
        sources=[],
        decision=f"sha={sha}",
        adr=None,
    )


def _make_valid_tech_lock() -> TechLock:
    """Create a TechLock containing all required pinned GitHub actions."""
    components = [
        _make_action_component("actions/checkout", VALID_SHA1, "v4.1.7"),
        _make_action_component("actions/dependency-review-action", VALID_SHA2, "v4.3.3"),
        _make_action_component("actions/upload-artifact", VALID_SHA3, "v4.3.4"),
        _make_action_component("actions/setup-python", VALID_SHA4, "v5.1.0"),
    ]
    return TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=components,
    )


def _make_workflow_spec() -> WorkflowSpec:
    """Create a minimal WorkflowSpec for Python testing."""
    return WorkflowSpec(
        has_python=True,
        has_node=False,
        python_version="3.11",
        node_version="20",
        run_codeql=False,
        test_command="pytest",
        project_name="GladronCore",
    )


@pytest.mark.anyio
async def test_push_disabled(tmp_path: Path) -> None:
    """Verify that push_after_pass=False immediately returns pushed=False with 'push disabled'."""
    repo = _init_local_repo(tmp_path / "local")
    adapter = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=False),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        ci_status=None,
        brain_commit=lambda _p, _f, _m: None,
        base_branch_for=lambda _: "main",
    )

    res = await adapter.push_after_pass("p1", "m1")
    assert res.pushed is False
    assert res.ci_status == "not_checked"
    assert res.message == "push disabled"


@pytest.mark.anyio
async def test_no_remote_configured(tmp_path: Path) -> None:
    """Verify that a repository with no configured remotes returns 'no remote configured'."""
    repo = _init_local_repo(tmp_path / "local")
    adapter = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        ci_status=None,
        brain_commit=lambda _p, _f, _m: None,
        base_branch_for=lambda _: "main",
    )

    res = await adapter.push_after_pass("p1", "m1")
    assert res.pushed is False
    assert res.ci_status == "not_checked"
    assert res.message == "no remote configured"


@pytest.mark.anyio
async def test_push_success_advances_base_branch_and_excludes_module_branches(tmp_path: Path) -> None:
    """Verify successful push to bare remote advances base branch and does not push module branches."""
    bare_remote = _init_bare_remote(tmp_path / "remote.git")
    local_dir = tmp_path / "local"
    repo = _init_local_repo(local_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    # Create initial commit on main
    (local_dir / "README.md").write_text("# Project\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init main")

    # Install git hooks with secret and push token
    push_token = generate_secret()
    install_hooks(
        repo,
        project_id="8" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=push_token,
    )

    # Create local module branch
    repo.run("branch", "gladron/mod-1", "main")

    adapter = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True, outer_loop_ci=False),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        ci_status=None,
        brain_commit=lambda _p, _f, _m: None,
        base_branch_for=lambda _: "main",
    )

    res = await adapter.push_after_pass("p1", "m1")
    assert res.pushed is True
    assert res.ci_status == "not_checked"
    assert "pushed main" in res.message

    # Verify remote base branch matches local main
    remote_head_proc = await asyncio.to_thread(
        subprocess.run,
        ["git", "--git-dir", str(bare_remote), "rev-parse", "main"],
        capture_output=True,
        text=True,
        check=True,
    )
    remote_head = remote_head_proc.stdout.strip()
    local_head = repo.rev_parse("main")
    assert remote_head == local_head

    # Verify gladron/mod-1 branch does NOT exist on remote
    remote_branches_proc = await asyncio.to_thread(
        subprocess.run,
        ["git", "--git-dir", str(bare_remote), "branch"],
        capture_output=True,
        text=True,
        check=True,
    )
    remote_branches = remote_branches_proc.stdout
    assert "gladron/mod-1" not in remote_branches


@pytest.mark.anyio
async def test_workflow_committed_once_and_not_recommitted(tmp_path: Path) -> None:
    """Verify workflow is rendered and committed via brain_commit once, and not recommitted when identical."""
    bare_remote = _init_bare_remote(tmp_path / "remote.git")
    local_dir = tmp_path / "local"
    repo = _init_local_repo(local_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    (local_dir / "README.md").write_text("# Init\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "initial")

    push_token = generate_secret()
    install_hooks(
        repo,
        project_id="8" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=push_token,
    )

    committed_files: list[dict[str, str]] = []

    def mock_brain_commit(p_id: str, files: Mapping[str, str], message: str) -> str | None:
        committed_files.append(dict(files))
        for rel_path, content in files.items():
            dest = local_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8", newline="\n")
        repo.run("add", ".")
        repo.run("commit", "-m", message)
        return repo.head()

    tech_lock = _make_valid_tech_lock()
    spec = _make_workflow_spec()

    adapter = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True, outer_loop_ci=True),
        tech_lock_for=lambda _: tech_lock,
        workflow_spec_for=lambda _: spec,
        ci_status=None,
        brain_commit=mock_brain_commit,
        base_branch_for=lambda _: "main",
    )

    # First push: workflow does not exist on base branch -> committed
    res1 = await adapter.push_after_pass("p1", "m1")
    assert res1.pushed is True
    assert len(committed_files) == 1
    assert ".github/workflows/gladron-ci.yml" in committed_files[0]

    # Second push: workflow already committed and identical -> brain_commit NOT called
    res2 = await adapter.push_after_pass("p1", "m1")
    assert res2.pushed is True
    assert len(committed_files) == 1  # Still 1, no duplicate commit!


@pytest.mark.anyio
async def test_unpinned_action_skips_workflow_and_still_pushes(tmp_path: Path) -> None:
    """Verify an unpinned action in tech lock raises ValidationFailure, skips workflow, and still pushes."""
    bare_remote = _init_bare_remote(tmp_path / "remote.git")
    local_dir = tmp_path / "local"
    repo = _init_local_repo(local_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    (local_dir / "README.md").write_text("# Test\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    push_token = generate_secret()
    install_hooks(
        repo,
        project_id="8" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=push_token,
    )

    # Missing actions/checkout -> causes render_workflow ValidationFailure
    incomplete_lock = TechLock(
        schema_=1,
        generated_at="2026-01-01T00:00:00Z",
        policy_sha256="0" * 64,
        components=[],
    )
    spec = _make_workflow_spec()

    brain_commit_called = False

    def mock_brain_commit(p_id: str, files: Mapping[str, str], message: str) -> str | None:
        nonlocal brain_commit_called
        brain_commit_called = True
        return None

    adapter = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True, outer_loop_ci=True),
        tech_lock_for=lambda _: incomplete_lock,
        workflow_spec_for=lambda _: spec,
        ci_status=None,
        brain_commit=mock_brain_commit,
        base_branch_for=lambda _: "main",
    )

    res = await adapter.push_after_pass("p1", "m1")
    assert res.pushed is True
    assert brain_commit_called is False
    assert "workflow skipped:" in res.message
    assert "pushed main" in res.message


@pytest.mark.anyio
async def test_push_failure_reported_without_leaking_token(tmp_path: Path) -> None:
    """Verify push errors are caught, reported in PushResult, and secret tokens are redacted."""
    local_dir = tmp_path / "local"
    repo = _init_local_repo(local_dir)
    # Point origin to invalid directory so git push fails
    repo.run("remote", "add", "origin", str(tmp_path / "nonexistent.git"))

    (local_dir / "f.txt").write_text("content\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "first commit")

    secret_token = "secret_token_1234567890abcdef123456"
    install_hooks(
        repo,
        project_id="8" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=secret_token,
    )

    # Register the secret with Redactor
    get_redactor().register(secret_token)

    adapter = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True, outer_loop_ci=False),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        ci_status=None,
        brain_commit=lambda _p, _f, _m: None,
        base_branch_for=lambda _: "main",
    )

    # Must NOT raise exception
    res = await adapter.push_after_pass("p1", "m1")
    assert res.pushed is False
    assert res.ci_status == "not_checked"
    assert "push failed:" in res.message
    # Assert token string is NEVER exposed in the result message
    assert secret_token not in res.message


@pytest.mark.anyio
async def test_ci_status_polling_success_failure_and_pending(tmp_path: Path) -> None:
    """Verify CI polling returns success, failure, and pending on wait expiration with a fake clock."""
    bare_remote = _init_bare_remote(tmp_path / "remote.git")
    local_dir = tmp_path / "local"
    repo = _init_local_repo(local_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    (local_dir / "f.txt").write_text("content\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    push_token = generate_secret()
    install_hooks(
        repo,
        project_id="8" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=push_token,
    )

    virtual_clock = 0.0

    async def fake_sleep(seconds: float) -> None:
        nonlocal virtual_clock
        virtual_clock += seconds

    # Case 1: CI status becomes success after 2 polls
    poll_count = 0

    async def mock_ci_success(
        p_id: str, c_sha: str
    ) -> Literal["success", "failure", "pending", "unknown"]:
        nonlocal poll_count
        poll_count += 1
        if poll_count < 2:
            return "pending"
        return "success"

    adapter_success = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        ci_status=mock_ci_success,
        brain_commit=lambda _p, _f, _m: None,
        base_branch_for=lambda _: "main",
        sleep=fake_sleep,
        ci_poll_s=10.0,
        ci_wait_s=60.0,
    )

    res_success = await adapter_success.push_after_pass("p1", "m1")
    assert res_success.pushed is True
    assert res_success.ci_status == "success"
    assert "(CI: success)" in res_success.message

    # Case 2: CI status returns failure immediately
    async def mock_ci_failure(
        p_id: str, c_sha: str
    ) -> Literal["success", "failure", "pending", "unknown"]:
        return "failure"

    adapter_failure = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        ci_status=mock_ci_failure,
        brain_commit=lambda _p, _f, _m: None,
        base_branch_for=lambda _: "main",
        sleep=fake_sleep,
        ci_poll_s=10.0,
        ci_wait_s=60.0,
    )

    res_failure = await adapter_failure.push_after_pass("p1", "m1")
    assert res_failure.pushed is True
    assert res_failure.ci_status == "failure"
    assert "(CI: failure)" in res_failure.message

    # Case 3: CI status remains pending until wait expires
    async def mock_ci_pending(
        p_id: str, c_sha: str
    ) -> Literal["success", "failure", "pending", "unknown"]:
        return "pending"

    adapter_pending = GitPushAdapter(
        repo_for=lambda _: repo,
        pusher_for=lambda r: GladronPusher(r, base_branch="main"),
        settings_for=lambda _: Settings(push_after_pass=True),
        tech_lock_for=lambda _: None,
        workflow_spec_for=lambda _: None,
        ci_status=mock_ci_pending,
        brain_commit=lambda _p, _f, _m: None,
        base_branch_for=lambda _: "main",
        sleep=fake_sleep,
        ci_poll_s=20.0,
        ci_wait_s=60.0,
    )

    res_pending = await adapter_pending.push_after_pass("p1", "m1")
    assert res_pending.pushed is True
    assert res_pending.ci_status == "pending"
    assert "(CI: pending)" in res_pending.message


def test_ci_failure_followup() -> None:
    """Verify ci_failure_followup returns decision_needed notification on failure and None otherwise."""
    res_fail = PushResult(pushed=True, ci_status="failure", message="push ok, CI failed")
    notif = ci_failure_followup("proj-1", "mod-1", res_fail)
    assert notif is not None
    assert notif.kind == "decision_needed"
    assert "CI failed after push" in notif.body

    res_ok = PushResult(pushed=True, ci_status="success", message="push ok, CI passed")
    assert ci_failure_followup("proj-1", "mod-1", res_ok) is None

    res_pending = PushResult(pushed=True, ci_status="pending", message="push ok, CI pending")
    assert ci_failure_followup("proj-1", "mod-1", res_pending) is None

    res_not_checked = PushResult(pushed=False, ci_status="not_checked", message="push disabled")
    assert ci_failure_followup("proj-1", "mod-1", res_not_checked) is None


def test_hooks_guard_direct_push_of_module_branch_fails(tmp_path: Path) -> None:
    """Verify hooks guard: a direct git push of a gladron/* branch without push token fails."""
    bare_remote = _init_bare_remote(tmp_path / "remote.git")
    local_dir = tmp_path / "local"
    repo = _init_local_repo(local_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    (local_dir / "f.txt").write_text("data\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    push_token = generate_secret()
    install_hooks(
        repo,
        project_id="8" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=push_token,
    )

    repo.run("branch", "gladron/mod-test", "main")

    # Direct push without GLADRON_PUSH_TOKEN should fail via pre-push hook
    res = repo.run("push", "origin", "gladron/mod-test", check=False)
    assert res.returncode != 0
    assert "pushing gladron/* refs is reserved for the Brain" in res.stderr
