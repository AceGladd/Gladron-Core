"""Git branch pushing with token injection and strict upstream protection."""

from __future__ import annotations

from app.core.errors import PolicyViolation
from app.core.redactor import get_redactor
from app.core.safe_exec import ExecResult
from app.git.repo import GitRepo, validate_ref
from app.git.worktree import _assert_no_force


class GladronPusher:
    """Safely pushes base or module branches to upstream remotes."""

    def __init__(self, repo: GitRepo, *, base_branch: str = "main") -> None:
        self._repo: GitRepo = repo
        self._base_branch: str = base_branch

    def has_remote(self) -> bool:
        """Return True if any remotes are configured in the repository."""
        return bool(self._repo.remotes())

    def push(
        self,
        branch: str,
        *,
        remote: str = "origin",
        set_upstream: bool = False,
    ) -> ExecResult:
        """Push base branch or gladron/* branch using the one-time push token."""
        validate_ref(branch)
        if branch != self._base_branch and not branch.startswith("gladron/"):
            raise PolicyViolation(
                f"Branch {branch!r} cannot be pushed; "
                f"only {self._base_branch!r} or gladron/* branches are allowed"
            )

        remotes = self._repo.remotes()
        if remote not in remotes:
            raise PolicyViolation(f"Remote {remote!r} is not configured in repository")

        token_path = self._repo.git_common_dir() / "gladron-push-token"
        if not token_path.is_file():
            raise PolicyViolation("hooks not installed")

        token = token_path.read_text(encoding="utf-8").strip()
        if not token:
            raise PolicyViolation("hooks not installed")

        # Register secret with Redactor so it is never exposed in logs or exceptions
        get_redactor().register(token)

        args = ["push"]
        if set_upstream:
            args.append("-u")
        args.extend([remote, branch])

        _assert_no_force(args)

        return self._repo.run(*args, extra_env={"GLADRON_PUSH_TOKEN": token})
