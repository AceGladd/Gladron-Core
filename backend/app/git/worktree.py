"""Git worktree operations, module branch lifecycle, and safe fast-forward merges."""

from __future__ import annotations

import contextlib
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, Literal

from app.core.errors import PolicyViolation, ValidationFailure
from app.core.ids import new_id
from app.core.paths import resolve_within
from app.git.repo import GitError, GitRepo, validate_ref

FORBIDDEN_ARGS: Final[tuple[str, ...]] = (
    "--force",
    "-f",
    "--force-with-lease",
    "--mirror",
)


def _assert_no_force(args: Sequence[str]) -> None:
    """Ensure no forbidden force-push or force-mutation flags are present."""
    for arg in args:
        lower = arg.lower()
        if lower in FORBIDDEN_ARGS:
            raise PolicyViolation(f"Forbidden git flag: {arg}")
        for forbidden in FORBIDDEN_ARGS:
            if lower.startswith(f"{forbidden}="):
                raise PolicyViolation(f"Forbidden git flag: {arg}")


def slugify(text: str, max_len: int = 40) -> str:
    """Normalize text into a lower-case ASCII alphanumeric slug separated by hyphens.

    Collapses non-alphanumerics, strips leading/trailing hyphens, and falls back
    to 'module' if the resulting slug is empty.
    """
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not cleaned:
        return "module"
    truncated = cleaned[:max_len].rstrip("-")
    return truncated if truncated else "module"


def module_branch_name(order_index: int, title: str) -> str:
    """Return the canonical branch name for a module task."""
    slug = slugify(title)
    return f"gladron/mod-{order_index}-{slug}"


def pre_tag(n: int) -> str:
    """Return the checkpoint tag marking the base state prior to module execution."""
    return f"gladron/pre-mod-{n}"


def passed_tag(n: int) -> str:
    """Return the milestone tag marking successful module completion."""
    return f"gladron/mod-{n}-passed"


class RepoOps:
    """Operations over repository branches, worktrees, checkpoints, and merges."""

    def __init__(self, repo: GitRepo) -> None:
        self.repo: GitRepo = repo

    def require_clean_base(self, base_branch: str) -> None:
        """Verify the repository is clean and base_branch is either current or exists."""
        validate_ref(base_branch)
        curr = self.repo.current_branch()
        if not (curr == base_branch or self.repo.branch_exists(base_branch)):
            raise PolicyViolation(f"Base branch {base_branch!r} does not exist")
        if not self.repo.is_clean(include_untracked=True):
            raise PolicyViolation("base branch is dirty")

    def create_module_branch(
        self,
        base_branch: str,
        order_index: int,
        title: str,
    ) -> str:
        """Create a checkpoint tag and module branch from the base branch."""
        self.require_clean_base(base_branch)
        branch_name = module_branch_name(order_index, title)
        validate_ref(branch_name)

        if self.repo.branch_exists(branch_name):
            raise PolicyViolation(f"Module branch already exists: {branch_name}")

        base_head = self.repo.rev_parse(base_branch)
        tag = pre_tag(order_index)
        validate_ref(tag)

        if self.repo.tag_exists(tag):
            existing_target = self.repo.rev_parse(tag)
            if existing_target != base_head:
                raise PolicyViolation(
                    f"Checkpoint tag {tag} already exists pointing to {existing_target}, expected {base_head}"
                )
        else:
            _assert_no_force(["tag", tag, base_head])
            self.repo.run("tag", tag, base_head)

        _assert_no_force(["branch", branch_name, base_branch])
        self.repo.run("branch", branch_name, base_branch)
        return branch_name

    def reset_branch_to_checkpoint(self, branch: str, order_index: int) -> str:
        """Reset a module branch to its checkpoint tag without force flags.

        Refuses if the branch is currently checked out in any active worktree.
        """
        validate_ref(branch)
        tag = pre_tag(order_index)
        validate_ref(tag)

        if not self.repo.tag_exists(tag):
            raise PolicyViolation(f"Checkpoint tag {tag} does not exist")

        target_sha = self.repo.rev_parse(tag)

        checked_out_branches = self._list_checked_out_branches()
        if branch in checked_out_branches:
            raise PolicyViolation(f"Branch {branch} is currently checked out in a worktree")

        ref_name = f"refs/heads/{branch}"
        _assert_no_force(["update-ref", ref_name, target_sha])
        self.repo.run("update-ref", ref_name, target_sha)
        return target_sha

    def create_worktree(
        self,
        ref: str,
        root: Path,
        *,
        name: str | None = None,
    ) -> Path:
        """Create a detached throwaway worktree under root for verification or execution."""
        validate_ref(ref)
        root_resolved = root.resolve()
        root_resolved.mkdir(parents=True, exist_ok=True)

        dir_name = name if name is not None else new_id()
        dest = root_resolved / dir_name
        validated_path = resolve_within(dest, [root_resolved])

        _assert_no_force(["worktree", "add", "--detach", str(validated_path), ref])
        self.repo.run("worktree", "add", "--detach", str(validated_path), ref)
        return validated_path

    def remove_worktree(
        self,
        path: Path,
        *,
        retries: int = 3,
        delay_s: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> bool:
        """Remove a worktree directory with retries for file locks, then prune records."""
        resolved = path.resolve()

        # Try git worktree remove --force (exempt from _assert_no_force)
        for attempt in range(max(1, retries)):
            try:
                self.repo.run("worktree", "remove", "--force", str(resolved))
                break
            except (GitError, PermissionError, OSError):
                if attempt < retries - 1:
                    sleep(delay_s)

        # Prune worktree records
        with contextlib.suppress(GitError, OSError):
            self.repo.run("worktree", "prune")

        # If directory remains on disk, attempt removal via rmtree with retries
        if resolved.exists():
            for attempt in range(max(1, retries)):
                try:
                    shutil.rmtree(resolved, ignore_errors=False)
                    break
                except (PermissionError, OSError):
                    if attempt < retries - 1:
                        sleep(delay_s)

        return not resolved.exists()

    def merge_branch(
        self,
        base_branch: str,
        branch: str,
        *,
        strategy: Literal["ff-only", "squash"],
        message: str,
    ) -> str:
        """Fast-forward or squash merge a completed branch into the base branch."""
        validate_ref(base_branch)
        validate_ref(branch)

        base_sha = self.repo.rev_parse(base_branch)
        mb = self.repo.merge_base(base_branch, branch)
        if mb != base_sha:
            raise PolicyViolation("cannot fast-forward")

        current = self.repo.current_branch()
        if current == base_branch:
            if not self.repo.is_clean(include_untracked=True):
                raise PolicyViolation("base branch is dirty")

            if strategy == "ff-only":
                _assert_no_force(["merge", "--ff-only", branch])
                try:
                    self.repo.run("merge", "--ff-only", branch)
                except GitError as err:
                    raise PolicyViolation("cannot fast-forward") from err
            elif strategy == "squash":
                _assert_no_force(["merge", "--squash", branch])
                try:
                    self.repo.run("merge", "--squash", branch)
                except GitError as err:
                    raise PolicyViolation("cannot fast-forward") from err
                _assert_no_force(["commit", "-m", message])
                self.repo.run("commit", "-m", message)
            else:
                raise ValidationFailure(f"Unknown merge strategy: {strategy!r}")

            return self.repo.head()

        # User's checkout is on another branch: perform merge in a temporary worktree
        with tempfile.TemporaryDirectory() as td:
            wt_path = Path(td) / "merge_wt"
            _assert_no_force(["worktree", "add", str(wt_path), base_branch])
            self.repo.run("worktree", "add", str(wt_path), base_branch)
            wt_repo = GitRepo(wt_path)
            try:
                if strategy == "ff-only":
                    _assert_no_force(["merge", "--ff-only", branch])
                    try:
                        wt_repo.run("merge", "--ff-only", branch)
                    except GitError as err:
                        raise PolicyViolation("cannot fast-forward") from err
                elif strategy == "squash":
                    _assert_no_force(["merge", "--squash", branch])
                    try:
                        wt_repo.run("merge", "--squash", branch)
                    except GitError as err:
                        raise PolicyViolation("cannot fast-forward") from err
                    _assert_no_force(["commit", "-m", message])
                    wt_repo.run("commit", "-m", message)
                else:
                    raise ValidationFailure(f"Unknown merge strategy: {strategy!r}")

                new_head = wt_repo.head()
            finally:
                self.remove_worktree(wt_path)

        return new_head

    def tag_passed(self, order_index: int, ref: str) -> None:
        """Create the milestone tag marking verified module completion."""
        tag = passed_tag(order_index)
        validate_ref(tag)
        validate_ref(ref)
        _assert_no_force(["tag", tag, ref])
        self.repo.run("tag", tag, ref)

    def delete_branch(self, name: str) -> None:
        """Delete a Gladron worker branch after merging or retirement."""
        if not name.startswith("gladron/"):
            raise PolicyViolation(f"Cannot delete non-Gladron branch: {name}")
        validate_ref(name)
        _assert_no_force(["branch", "-D", name])
        self.repo.run("branch", "-D", name)

    def _list_checked_out_branches(self) -> set[str]:
        """Inspect all worktrees and return the set of branch names currently checked out."""
        res = self.repo.run("worktree", "list", "--porcelain")
        blocks = res.stdout.strip().split("\n\n")
        checked_out: set[str] = set()
        for block in blocks:
            for line in block.splitlines():
                if line.startswith("branch "):
                    b = line[len("branch ") :].strip()
                    if b.startswith("refs/heads/"):
                        checked_out.add(b[len("refs/heads/") :])
                    else:
                        checked_out.add(b)
        return checked_out
