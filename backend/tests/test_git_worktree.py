"""Tests for Git worktree operations, branch lifecycle, and safe fast-forward merges."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.core.errors import PathEscapeError, PolicyViolation
from app.git.repo import GitError, GitRepo
from app.git.worktree import (
    FORBIDDEN_ARGS,
    RepoOps,
    _assert_no_force,
    module_branch_name,
    passed_tag,
    pre_tag,
    slugify,
)


def _init_repo(path: Path) -> GitRepo:
    """Initialize a git repository with standard test configuration."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Gladron Test"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@gladron.local"], cwd=path, check=True, capture_output=True
    )
    return GitRepo(path)


def test_names_and_slugs() -> None:
    """Test slugify normalization and canonical branch/tag name generators."""
    assert slugify("Add User Authentication Flow") == "add-user-authentication-flow"
    assert slugify("   ") == "module"
    assert slugify("") == "module"
    assert slugify("---") == "module"
    assert slugify("!@#$%^") == "module"
    assert slugify("Core Models & DB Migration", max_len=20) == "core-models-db-migra"
    assert slugify("A" * 60, max_len=40) == "a" * 40
    assert slugify("abc-def", max_len=4) == "abc"

    assert module_branch_name(1, "Core Models") == "gladron/mod-1-core-models"
    assert pre_tag(1) == "gladron/pre-mod-1"
    assert pre_tag(42) == "gladron/pre-mod-42"
    assert passed_tag(1) == "gladron/mod-1-passed"
    assert passed_tag(42) == "gladron/mod-42-passed"


def test_assert_no_force_guards() -> None:
    """_assert_no_force must reject all forbidden force/lease/mirror flags."""
    _assert_no_force(["commit", "-m", "clean commit"])
    _assert_no_force(["branch", "new-branch", "main"])
    _assert_no_force(["merge", "--ff-only", "feature"])

    for flag in FORBIDDEN_ARGS:
        with pytest.raises(PolicyViolation, match="Forbidden git flag"):
            _assert_no_force([flag])
        with pytest.raises(PolicyViolation, match="Forbidden git flag"):
            _assert_no_force(["git", "subcommand", flag])
        with pytest.raises(PolicyViolation, match="Forbidden git flag"):
            _assert_no_force([f"{flag}=target"])


def test_repo_ops_has_no_push_method(tmp_path: Path) -> None:
    """RepoOps must have no push method under any circumstances."""
    repo = _init_repo(tmp_path / "repo")
    ops = RepoOps(repo)
    assert not hasattr(RepoOps, "push")
    assert not hasattr(ops, "push")


def test_branch_and_checkpoint_creation_and_refusals(tmp_path: Path) -> None:
    """Branch creation creates checkpoint tag and branch; duplicate branch and tag conflict fail."""
    repo_dir = tmp_path / "repo_branch"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("commit 1 on main\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init: commit 1")

    ops = RepoOps(repo)
    branch = ops.create_module_branch("main", 1, "Alpha Component")
    assert branch == "gladron/mod-1-alpha-component"
    assert repo.branch_exists(branch) is True
    assert repo.tag_exists("gladron/pre-mod-1") is True

    # Duplicate branch creation refused
    with pytest.raises(PolicyViolation, match="already exists"):
        ops.create_module_branch("main", 1, "Alpha Component")

    # Delete branch and add new commit to main to create tag conflict
    repo.run("branch", "-D", branch)
    (repo_dir / "base.txt").write_text("commit 2 on main\n", encoding="utf-8")
    repo.run("commit", "-am", "feat: commit 2")

    # Tag gladron/pre-mod-1 already exists pointing to commit 1, but main HEAD is now commit 2
    with pytest.raises(PolicyViolation, match=r"Checkpoint tag.*already exists pointing to"):
        ops.create_module_branch("main", 1, "Alpha Component")


def test_dirty_base_refused(tmp_path: Path) -> None:
    """Dirty base working tree must fail require_clean_base and create_module_branch."""
    repo_dir = tmp_path / "dirty_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("clean base\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")

    ops = RepoOps(repo)
    ops.require_clean_base("main")

    # Introduce untracked file
    (repo_dir / "dirty.txt").write_text("untracked dirty\n", encoding="utf-8")
    with pytest.raises(PolicyViolation, match="base branch is dirty"):
        ops.require_clean_base("main")

    with pytest.raises(PolicyViolation, match="base branch is dirty"):
        ops.create_module_branch("main", 2, "dirty-attempt")


def test_worktree_creation_and_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Worktree creation under root, path escape rejection, and removal with simulated lock retry."""
    repo_dir = tmp_path / "wt_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("c1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")

    ops = RepoOps(repo)
    wt_root = tmp_path / "worktrees"

    # Creation
    wt_path = ops.create_worktree("main", wt_root, name="worker-wt-1")
    assert wt_path.is_dir()
    assert (wt_path / ".git").is_file()

    # Rejection of path escaping outside root
    with pytest.raises(PathEscapeError):
        ops.create_worktree("main", wt_root, name="../escaped_wt")

    # Removal with simulated retry on first attempt
    original_run = repo.run
    first_call = True
    retry_sleeps: list[float] = []

    def _flaky_run(*args: str, **kwargs: Any) -> Any:
        nonlocal first_call
        if args and len(args) >= 2 and args[0] == "worktree" and args[1] == "remove" and first_call:
            first_call = False
            raise GitError("Simulated busy file lock on worktree removal")
        return original_run(*args, **kwargs)

    monkeypatch.setattr(repo, "run", _flaky_run)

    def _record_sleep(delay: float) -> None:
        retry_sleeps.append(delay)

    removed = ops.remove_worktree(wt_path, retries=3, delay_s=0.01, sleep=_record_sleep)
    assert removed is True
    assert not wt_path.exists()
    assert len(retry_sleeps) >= 1


def test_reset_branch_to_checkpoint(tmp_path: Path) -> None:
    """reset_branch_to_checkpoint rewinds the branch ref to pre_tag; refuses checked-out branch."""
    repo_dir = tmp_path / "reset_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("checkpoint content\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")
    c1_sha = repo.head()

    ops = RepoOps(repo)
    branch = ops.create_module_branch("main", 1, "test-reset")

    # Add commit on the module branch
    repo.run("checkout", branch)
    (repo_dir / "base.txt").write_text("modified on branch\n", encoding="utf-8")
    repo.run("commit", "-am", "branch commit c2")
    c2_sha = repo.head()
    assert c2_sha != c1_sha

    # Branch is currently checked out on repo -> must be refused
    with pytest.raises(PolicyViolation, match="currently checked out in a worktree"):
        ops.reset_branch_to_checkpoint(branch, 1)

    # Switch back to main; reset branch to checkpoint
    repo.run("checkout", "main")
    reset_sha = ops.reset_branch_to_checkpoint(branch, 1)
    assert reset_sha == c1_sha
    assert repo.rev_parse(branch) == c1_sha


def test_ff_only_merge_success_and_failure(tmp_path: Path) -> None:
    """ff-only merge succeeds when fast-forwardable; fails with PolicyViolation when diverged."""
    repo_dir = tmp_path / "ff_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")

    ops = RepoOps(repo)
    branch = ops.create_module_branch("main", 1, "ff-feature")

    # Add commit on branch
    repo.run("checkout", branch)
    (repo_dir / "feature.txt").write_text("feature file\n", encoding="utf-8")
    repo.run("add", "feature.txt")
    repo.run("commit", "-m", "c2 on feature")
    feature_sha = repo.head()

    # Success: merge while on main
    repo.run("checkout", "main")
    new_head = ops.merge_branch("main", branch, strategy="ff-only", message="merge feature")
    assert new_head == feature_sha
    assert repo.head() == feature_sha

    # Diverged failure: add commit to main, and another commit to a diverged branch
    (repo_dir / "base.txt").write_text("main update\n", encoding="utf-8")
    repo.run("commit", "-am", "c3 on main")

    diverged_branch = "gladron/mod-2-diverged"
    repo.run("branch", diverged_branch, feature_sha)
    # Add commit to diverged_branch via detached checkout
    repo.run("checkout", diverged_branch)
    (repo_dir / "diverged.txt").write_text("diverged content\n", encoding="utf-8")
    repo.run("add", "diverged.txt")
    repo.run("commit", "-m", "c4 on diverged")

    repo.run("checkout", "main")
    with pytest.raises(PolicyViolation, match="cannot fast-forward"):
        ops.merge_branch("main", diverged_branch, strategy="ff-only", message="merge diverged")


def test_squash_merge_creates_single_commit(tmp_path: Path) -> None:
    """Squash merge combines multiple branch commits into a single commit with message."""
    repo_dir = tmp_path / "squash_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("base\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")
    c1_sha = repo.head()

    ops = RepoOps(repo)
    branch = ops.create_module_branch("main", 1, "squash-feature")

    # Add two commits on feature branch
    repo.run("checkout", branch)
    (repo_dir / "f1.txt").write_text("f1\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "feature commit 1")

    (repo_dir / "f2.txt").write_text("f2\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "feature commit 2")

    repo.run("checkout", "main")
    squash_msg = "[GLADRON-MOD-1] implement squash feature"
    new_head = ops.merge_branch("main", branch, strategy="squash", message=squash_msg)

    assert repo.head() == new_head
    assert repo.commit_message("HEAD") == squash_msg
    # Verify parent is c1_sha (single squashed commit, not a merge commit)
    assert repo.rev_parse("HEAD~1") == c1_sha


def test_user_checkout_untouched_on_another_branch(tmp_path: Path) -> None:
    """When the user checkout is on another branch, merge happens in a temp worktree."""
    repo_dir = tmp_path / "untouched_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("base\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")

    ops = RepoOps(repo)
    feature_branch = ops.create_module_branch("main", 1, "mod-feature")

    # User works on user-working branch
    repo.run("checkout", "-b", "user-working")
    (repo_dir / "user_notes.txt").write_text("user notes\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "user WIP")

    # Meanwhile feature branch gets committed
    repo.run("checkout", feature_branch)
    (repo_dir / "feature.txt").write_text("done feature\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "feature done")
    feat_sha = repo.head()

    # User switches back to user-working
    repo.run("checkout", "user-working")
    assert repo.current_branch() == "user-working"

    # Merge feature_branch into main
    ops.merge_branch("main", feature_branch, strategy="ff-only", message="merge into main")

    # User's checkout must still be on user-working!
    assert repo.current_branch() == "user-working"
    # Main must have advanced to feat_sha
    assert repo.rev_parse("main") == feat_sha


def test_tag_passed_and_delete_branch(tmp_path: Path) -> None:
    """tag_passed creates milestone tag; delete_branch deletes gladron/ branches, refuses others."""
    repo_dir = tmp_path / "tag_del_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "base.txt").write_text("base\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")

    ops = RepoOps(repo)
    ops.tag_passed(1, "HEAD")
    assert repo.tag_exists("gladron/mod-1-passed") is True

    # Delete branch refuses non-gladron/
    with pytest.raises(PolicyViolation, match="Cannot delete non-Gladron branch"):
        ops.delete_branch("main")

    with pytest.raises(PolicyViolation, match="Cannot delete non-Gladron branch"):
        ops.delete_branch("feature/user-topic")

    # Delete gladron/ branch succeeds
    b = ops.create_module_branch("main", 2, "to-delete")
    assert repo.branch_exists(b) is True
    ops.delete_branch(b)
    assert repo.branch_exists(b) is False
