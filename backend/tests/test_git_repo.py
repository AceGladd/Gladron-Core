"""Tests for Git repository abstraction and safe subprocess wrappers."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

import app.git.repo as git_repo_mod
from app.core.errors import NotFoundError, ValidationFailure
from app.core.safe_exec import ExecResult
from app.git.repo import GitError, GitRepo, validate_ref


def _init_repo(path: Path) -> GitRepo:
    """Initialize a git repository with standard test configuration."""
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Gladron Test"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@gladron.local"], cwd=path, check=True, capture_output=True
    )
    return GitRepo(path)


def test_validate_ref_accepted() -> None:
    """Valid branch, tag, and revision names must pass validation."""
    assert validate_ref("main") == "main"
    assert validate_ref("gladron/mod-1-x") == "gladron/mod-1-x"
    assert validate_ref("HEAD~2") == "HEAD~2"
    assert validate_ref("abc123") == "abc123"
    assert validate_ref("v1.0.0") == "v1.0.0"
    assert validate_ref("HEAD^") == "HEAD^"
    assert validate_ref("release_2026.11.01+build.1") == "release_2026.11.01+build.1"


def test_validate_ref_rejected() -> None:
    """Flag injections, path traversals, whitespace, empty refs, and @{ syntax must fail."""
    with pytest.raises(ValidationFailure):
        validate_ref("--upload-pack=x")

    with pytest.raises(ValidationFailure):
        validate_ref("a..b")

    with pytest.raises(ValidationFailure):
        validate_ref("branch with spaces")

    with pytest.raises(ValidationFailure):
        validate_ref("")

    with pytest.raises(ValidationFailure):
        validate_ref("@{u}")

    with pytest.raises(ValidationFailure):
        validate_ref("HEAD@{1}")

    with pytest.raises(ValidationFailure):
        validate_ref("-bad-prefix")


def test_git_repo_non_repo_path_raises_not_found(tmp_path: Path) -> None:
    """Instantiating GitRepo on non-existent or non-git directories must raise NotFoundError."""
    missing_dir = tmp_path / "does_not_exist"
    with pytest.raises(NotFoundError):
        GitRepo(missing_dir)

    plain_dir = tmp_path / "plain_dir"
    plain_dir.mkdir()
    with pytest.raises(NotFoundError):
        GitRepo(plain_dir)


def test_git_repo_worktree_file_accepted(tmp_path: Path) -> None:
    """A worktree where .git is a file must be accepted and common dir shared."""
    main_dir = tmp_path / "main_repo"
    main_dir.mkdir()
    repo = _init_repo(main_dir)

    (main_dir / "base.txt").write_text("initial base content\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init: commit on main")

    wt_dir = tmp_path / "worktree_repo"
    repo.run("worktree", "add", "-b", "feature-wt", str(wt_dir))

    git_file = wt_dir / ".git"
    assert git_file.is_file()

    wt_repo = GitRepo(wt_dir)
    assert wt_repo.current_branch() == "feature-wt"
    assert wt_repo.git_common_dir() == repo.git_common_dir()


def test_git_repo_full_lifecycle(tmp_path: Path) -> None:
    """Test every GitRepo method across 3 commits, branch, tag, rename, and binary file."""
    repo_dir = tmp_path / "lifecycle_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    # Commit 1: Initial files including a binary file
    (repo_dir / "initial.txt").write_text("Line 1: Hello\nLine 2: World\n", encoding="utf-8")
    (repo_dir / "binary.bin").write_bytes(b"\x00\x01\x02\x03\xff\xfe")
    repo.run("add", ".")
    repo.run("commit", "-m", "feat: initial commit with text and binary")

    # Commit 2: Rename initial.txt to renamed.txt, append line, tag v1.0.0
    repo.run("mv", "initial.txt", "renamed.txt")
    (repo_dir / "renamed.txt").write_text(
        "Line 1: Hello\nLine 2: World\nLine 3: Appended\n",
        encoding="utf-8",
    )
    repo.run("add", "renamed.txt")
    repo.run("commit", "-m", "refactor: rename initial to renamed and append")
    repo.run("tag", "v1.0.0")

    # Commit 3: Add new feature file and create branch feature/alpha
    (repo_dir / "feature.txt").write_text("Feature content alpha\n", encoding="utf-8")
    repo.run("add", "feature.txt")
    repo.run("commit", "-m", "feat: add feature file")
    repo.run("branch", "feature/alpha")

    # Method 1 & 2: git_dir and git_common_dir
    g_dir = repo.git_dir()
    assert g_dir.is_dir()
    assert g_dir.name == ".git"

    common_dir = repo.git_common_dir()
    assert common_dir.is_dir()
    assert common_dir.name == ".git"

    # Method 3 & 4: head and current_branch
    head_sha = repo.head()
    assert len(head_sha) == 40
    assert all(c in "0123456789abcdef" for c in head_sha)
    assert repo.current_branch() == "main"

    # Method 5: rev_parse
    assert repo.rev_parse("HEAD") == head_sha
    assert len(repo.rev_parse("v1.0.0")) == 40
    assert len(repo.rev_parse("feature/alpha")) == 40
    assert repo.rev_parse("feature/alpha") == head_sha
    assert len(repo.rev_parse("HEAD~1")) == 40

    # Method 6: is_clean
    assert repo.is_clean(include_untracked=True) is True
    assert repo.is_clean(include_untracked=False) is True

    # Method 7 & 8: branch_exists and tag_exists
    assert repo.branch_exists("main") is True
    assert repo.branch_exists("feature/alpha") is True
    assert repo.branch_exists("nonexistent-branch") is False

    assert repo.tag_exists("v1.0.0") is True
    assert repo.tag_exists("v2.0.0") is False

    # Method 9: list_tags
    tags_all = repo.list_tags()
    assert "v1.0.0" in tags_all
    assert repo.list_tags("v1.") == ["v1.0.0"]
    assert repo.list_tags("v2.") == []

    # Method 10: commit_message
    assert repo.commit_message("HEAD") == "feat: add feature file"
    assert repo.commit_message("HEAD~1") == "refactor: rename initial to renamed and append"
    assert repo.commit_message("HEAD~2") == "feat: initial commit with text and binary"

    # Method 11: commit_time
    c_time = repo.commit_time("HEAD")
    assert isinstance(c_time, datetime)
    assert c_time.tzinfo == UTC
    assert c_time.year >= 2024

    # Method 12: changed_files
    c_files_3 = repo.changed_files("HEAD~1", "HEAD")
    assert c_files_3 == ["feature.txt"]

    c_files_2 = repo.changed_files("HEAD~2", "HEAD~1")
    assert "renamed.txt" in c_files_2

    # Method 13: name_status (renames recorded as ("R", new_path))
    ns_2 = repo.name_status("HEAD~2", "HEAD~1")
    assert any(status == "R" and path == "renamed.txt" for status, path in ns_2)

    ns_3 = repo.name_status("HEAD~1", "HEAD")
    assert any(status == "A" and path == "feature.txt" for status, path in ns_3)

    # Method 14: numstat (binary counted as 0)
    num_2 = repo.numstat("HEAD~2", "HEAD~1")
    assert any(path == "renamed.txt" and added >= 1 for path, added, deleted in num_2)

    # Check binary file in first commit against empty tree
    empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    num_1 = repo.numstat(empty_tree, "HEAD~2")
    assert any(path == "binary.bin" and added == 0 and deleted == 0 for path, added, deleted in num_1)

    # Method 15: diff_text
    diff = repo.diff_text("HEAD~1", "HEAD", unified=0)
    assert "feature.txt" in diff
    assert "+Feature content alpha" in diff

    # Method 16: merge_base
    mb = repo.merge_base("main", "feature/alpha")
    assert mb == head_sha

    # Method 17: remotes
    repo.run("remote", "add", "origin", "https://github.com/gladron/core.git")
    remotes = repo.remotes()
    assert remotes.get("origin") == "https://github.com/gladron/core.git"

    # Method 18: show_file
    feature_text = repo.show_file("HEAD", "feature.txt")
    assert feature_text == "Feature content alpha\n"

    renamed_text = repo.show_file("HEAD~1", "renamed.txt")
    assert renamed_text is not None and "Line 3: Appended" in renamed_text

    missing_text = repo.show_file("HEAD", "missing.txt")
    assert missing_text is None


def test_detached_head_current_branch_is_none(tmp_path: Path) -> None:
    """Detached HEAD must result in current_branch() returning None."""
    repo_dir = tmp_path / "detached_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "file.txt").write_text("test\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")

    assert repo.current_branch() == "main"

    repo.run("checkout", "--detach", "HEAD")
    assert repo.current_branch() is None


def test_is_clean_untracked_flag(tmp_path: Path) -> None:
    """is_clean respects the include_untracked flag correctly."""
    repo_dir = tmp_path / "clean_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "committed.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "first")

    assert repo.is_clean(include_untracked=True) is True
    assert repo.is_clean(include_untracked=False) is True

    (repo_dir / "untracked.txt").write_text("untracked data\n", encoding="utf-8")
    assert repo.is_clean(include_untracked=True) is False
    assert repo.is_clean(include_untracked=False) is True

    repo.run("add", "untracked.txt")
    assert repo.is_clean(include_untracked=False) is False


def test_show_file_path_validation(tmp_path: Path) -> None:
    """show_file must reject paths with '..' or absolute paths."""
    repo_dir = tmp_path / "show_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    (repo_dir / "a.txt").write_text("content\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "c1")

    with pytest.raises(ValidationFailure):
        repo.show_file("HEAD", "../outside.txt")

    with pytest.raises(ValidationFailure):
        repo.show_file("HEAD", "sub/../../outside.txt")

    with pytest.raises(ValidationFailure):
        repo.show_file("HEAD", "/root.txt")

    with pytest.raises(ValidationFailure):
        repo.show_file("HEAD", "")


def test_git_error_redaction_and_truncation() -> None:
    """GitError must redact secrets from stderr and truncate details to <= 500 characters."""
    secret_token = "ghp_" + ("A" * 36)
    long_stderr = f"Error: authentication failed for {secret_token} " + ("padding_" * 100)

    err = GitError(
        "git command failed",
        args=["git", "fetch", "--all"],
        returncode=128,
        stderr=long_stderr,
    )

    assert err.code == "GIT_ERROR"
    assert err.returncode == 128
    assert secret_token not in str(err.details.get("stderr"))
    stderr_detail = str(err.details.get("stderr", ""))
    assert "[REDACTED]" in stderr_detail
    assert len(stderr_detail) <= 500
    assert err.details.get("args") == ["fetch", "--all"]


def test_git_error_from_failed_command(tmp_path: Path) -> None:
    """A failed git run with check=True must raise GitError with details."""
    repo_dir = tmp_path / "err_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    with pytest.raises(GitError) as exc_info:
        repo.run("checkout", "nonexistent-branch-name", check=True)

    err = exc_info.value
    assert err.returncode != 0
    assert err.timed_out is False
    assert err.details.get("args") == ["checkout", "nonexistent-branch-name"]


def test_timeout_propagates_as_git_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Timeouts during git command execution must propagate as GitError."""
    repo_dir = tmp_path / "timeout_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    def _fake_safe_run(
        args: Sequence[str],
        *,
        cwd: Path,
        timeout_s: float,
        env_allowlist: Iterable[str] = (),
        extra_env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_000_000,
        stdin_text: str | None = None,
    ) -> ExecResult:
        return ExecResult(
            args=tuple(args),
            returncode=None,
            stdout="",
            stderr="process killed after timeout",
            timed_out=True,
            truncated=False,
            duration_s=timeout_s,
        )

    monkeypatch.setattr(git_repo_mod, "safe_run", _fake_safe_run)

    with pytest.raises(GitError) as exc_info:
        repo.run("status")

    err = exc_info.value
    assert err.timed_out is True
    assert "timed out after" in err.message


def test_git_terminal_prompt_env_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Git execution must set GIT_TERMINAL_PROMPT=0, GIT_OPTIONAL_LOCKS=0, and LC_ALL=C."""
    repo_dir = tmp_path / "env_repo"
    repo_dir.mkdir()
    repo = _init_repo(repo_dir)

    captured_extra_env: dict[str, str] = {}

    def _fake_safe_run(
        args: Sequence[str],
        *,
        cwd: Path,
        timeout_s: float,
        env_allowlist: Iterable[str] = (),
        extra_env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_000_000,
        stdin_text: str | None = None,
    ) -> ExecResult:
        if extra_env:
            captured_extra_env.update(extra_env)
        return ExecResult(
            args=tuple(args),
            returncode=0,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_s=0.01,
        )

    monkeypatch.setattr(git_repo_mod, "safe_run", _fake_safe_run)

    repo.run("status", check=False)

    assert captured_extra_env.get("GIT_TERMINAL_PROMPT") == "0"
    assert captured_extra_env.get("GIT_OPTIONAL_LOCKS") == "0"
    assert captured_extra_env.get("LC_ALL") == "C"
