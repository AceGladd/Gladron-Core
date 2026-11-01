"""Git repository abstraction, safe subprocess wrappers, worktree operations, hooks, push, and completion."""

from app.git.completion import (
    CompletionDetector,
    CompletionSignal,
    drain_spool,
    handoff_path,
    parse_handoff,
)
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
from app.git.push import GladronPusher
from app.git.repo import REF_RE, GitError, GitRepo, validate_ref
from app.git.webhook import (
    GitEvent,
    ReplayCache,
    build_webhook_router,
    verify_webhook,
)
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
    "CompletionDetector",
    "CompletionSignal",
    "GitError",
    "GitEvent",
    "GitRepo",
    "GladronPusher",
    "HookStatus",
    "ReplayCache",
    "RepoOps",
    "build_webhook_router",
    "drain_spool",
    "generate_secret",
    "handoff_path",
    "hook_status",
    "install_hooks",
    "module_branch_name",
    "parse_handoff",
    "passed_tag",
    "pre_tag",
    "render_post_commit",
    "render_pre_push",
    "slugify",
    "uninstall_hooks",
    "validate_ref",
    "verify_webhook",
]
