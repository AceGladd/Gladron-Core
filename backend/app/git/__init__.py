"""Git repository abstraction, worktree operations, and managed hooks."""

from __future__ import annotations

from app.git.hooks import (
    HOOK_NAMES,
    MANAGED_MARKER,
    HookStatus,
    generate_secret,
    hook_status,
    install_hooks,
    render_post_commit,
    render_pre_push,
    uninstall_hooks,
)
from app.git.repo import REF_RE, GitError, GitRepo, validate_ref
from app.git.worktree import (
    FORBIDDEN_ARGS,
    RepoOps,
    module_branch_name,
    passed_tag,
    pre_tag,
    slugify,
)

__all__ = [
    "FORBIDDEN_ARGS",
    "HOOK_NAMES",
    "MANAGED_MARKER",
    "REF_RE",
    "GitError",
    "GitRepo",
    "HookStatus",
    "RepoOps",
    "generate_secret",
    "hook_status",
    "install_hooks",
    "module_branch_name",
    "passed_tag",
    "pre_tag",
    "render_post_commit",
    "render_pre_push",
    "slugify",
    "uninstall_hooks",
    "validate_ref",
]
