"""Git hooks management: post-commit event webhook notifications and pre-push protection."""

from __future__ import annotations

import contextlib
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from app.core.errors import PolicyViolation, ValidationFailure
from app.git.repo import GitRepo

MANAGED_MARKER: Final[str] = "# GLADRON-MANAGED v1"
HOOK_NAMES: Final[tuple[str, ...]] = ("post-commit", "pre-push")

_PROJECT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{32}$")
_WEBHOOK_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"^http://(?:127\.0\.0\.1|localhost)(?::\d+)?/api/webhooks/git-event(?:\?.*)?$"
)


@dataclass(frozen=True, slots=True)
class HookStatus:
    name: str
    installed: bool
    managed: bool
    has_backup: bool


def generate_secret() -> str:
    """Generate a high-entropy secret token of 64 hexadecimal characters."""
    return secrets.token_hex(32)


def render_post_commit(
    *,
    project_id: str,
    webhook_url: str,
    signer: Literal["openssl", "python"] = "openssl",
    python_path: str | None = None,
) -> str:
    """Render the POSIX sh post-commit hook script with project and webhook placeholders."""
    if not _PROJECT_ID_RE.fullmatch(project_id):
        raise ValidationFailure(
            f"Invalid project_id: {project_id!r} (must match ^[0-9a-f]{{32}}$)"
        )

    if not _WEBHOOK_URL_RE.fullmatch(webhook_url):
        raise ValidationFailure(f"Invalid webhook_url: {webhook_url!r}")

    if signer == "openssl":
        sig_line = (
            'sig=$(printf \'%s\' "$body" | openssl dgst -sha256 -hmac "$(cat "$gd/gladron-hmac-secret")"'
            " | sed 's/^.* //')"
        )
    elif signer == "python":
        if not python_path:
            raise ValidationFailure("python_path is required when signer is 'python'")
        py_path = Path(python_path)
        if not py_path.exists():
            raise ValidationFailure(f"python_path does not exist: {python_path}")
        py_str = str(py_path.resolve()).replace("\\", "/")
        sig_line = (
            f'sig=$(printf \'%s\' "$body" | "{py_str}" -c '
            '"import hmac,hashlib,sys;print(hmac.new(open(sys.argv[1],\'rb\').read().strip(),'
            'sys.stdin.buffer.read(),hashlib.sha256).hexdigest())" "$gd/gladron-hmac-secret")'
        )
    else:
        raise ValidationFailure(f"Invalid signer: {signer!r}")

    return (
        "#!/bin/sh\n"
        "# GLADRON-MANAGED v1\n"
        "gd=$(git rev-parse --git-common-dir)\n"
        'prev="$gd/hooks/post-commit.gladron-backup"\n'
        "msg=$(git log -1 --pretty=%s)\n"
        'case "$msg" in\n'
        '  "[GLADRON-MOD-"*) ;;\n'
        '  *) [ -x "$prev" ] && "$prev" "$@"; exit 0 ;;\n'
        "esac\n"
        "sha=$(git rev-parse HEAD)\n"
        "branch=$(git rev-parse --abbrev-ref HEAD)\n"
        "ts=$(date +%s)\n"
        'body="{\\"sha\\":\\"$sha\\",\\"branch\\":\\"$branch\\",\\"ts\\":$ts}"\n'
        f"{sig_line}\n"
        f'url="${{GLADRON_WEBHOOK_URL:-{webhook_url}}}"\n'
        'if ! curl --max-time 3 -sS -f -X POST -H "Content-Type: application/json" '
        f'-H "X-Gladron-Project: {project_id}" '
        '-H "X-Gladron-Signature: $sig" '
        '--data "$body" "$url" >/dev/null 2>&1; then\n'
        '  mkdir -p "$gd/gladron-spool"\n'
        '  printf \'%s\\n%s\\n\' "$body" "$sig" > "$gd/gladron-spool/$sha.json"\n'
        "fi\n"
        '[ -x "$prev" ] && "$prev" "$@"\n'
        "exit 0\n"
    )


def render_pre_push() -> str:
    """Render the POSIX sh pre-push hook script protecting gladron/* branches."""
    return (
        "#!/bin/sh\n"
        "# GLADRON-MANAGED v1\n"
        "gd=$(git rev-parse --git-common-dir)\n"
        'prev="$gd/hooks/pre-push.gladron-backup"\n'
        "input=$(cat)\n"
        "blocked=0\n"
        'printf \'%s\\n\' "$input" | while read local_ref local_sha remote_ref remote_sha; do\n'
        '  case "$remote_ref" in\n'
        "    refs/heads/gladron/*)\n"
        '      expected=$(cat "$gd/gladron-push-token" 2>/dev/null)\n'
        '      if [ -z "$GLADRON_PUSH_TOKEN" ] || [ "$GLADRON_PUSH_TOKEN" != "$expected" ]; then\n'
        '        echo "gladron: pushing gladron/* refs is reserved for the Brain" >&2\n'
        "        exit 1\n"
        "      fi ;;\n"
        "  esac\n"
        "done\n"
        "status=$?\n"
        "[ $status -ne 0 ] && exit $status\n"
        'if [ -x "$prev" ]; then printf \'%s\\n\' "$input" | "$prev" "$@"; exit $?; fi\n'
        "exit 0\n"
    )


def _write_atomic(path: Path, content: str) -> None:
    """Write content to path atomically with LF newlines and UTF-8 encoding."""
    tmp = path.with_suffix(f".tmp_{secrets.token_hex(6)}")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    tmp.replace(path)


def install_hooks(
    repo: GitRepo,
    *,
    project_id: str,
    webhook_url: str,
    secret: str,
    push_token: str,
    signer: Literal["openssl", "python"] = "openssl",
    python_path: str | None = None,
) -> list[HookStatus]:
    """Install managed Git hooks and security secrets in the common Git directory."""
    if len(secret) < 32:
        raise ValidationFailure("secret must be at least 32 characters long")
    if len(push_token) < 32:
        raise ValidationFailure("push_token must be at least 32 characters long")

    common = repo.git_common_dir()
    hooks_dir = common / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    # Write secret and push-token atomically without trailing newline
    _write_atomic(common / "gladron-hmac-secret", secret)
    _write_atomic(common / "gladron-push-token", push_token)

    for hook_name in HOOK_NAMES:
        hook_path = hooks_dir / hook_name
        backup_path = hooks_dir / f"{hook_name}.gladron-backup"

        if hook_path.is_file():
            content = hook_path.read_text(encoding="utf-8", errors="replace")
            if MANAGED_MARKER not in content:
                if backup_path.exists():
                    raise PolicyViolation(
                        f"Cannot backup existing hook: {backup_path} already exists"
                    )
                hook_path.replace(backup_path)

        if hook_name == "post-commit":
            rendered = render_post_commit(
                project_id=project_id,
                webhook_url=webhook_url,
                signer=signer,
                python_path=python_path,
            )
        else:
            rendered = render_pre_push()

        _write_atomic(hook_path, rendered)
        with contextlib.suppress(OSError):
            hook_path.chmod(0o755)

    return hook_status(repo)


def uninstall_hooks(repo: GitRepo) -> list[HookStatus]:
    """Remove Gladron-managed hooks, restore backups, and clean up secrets."""
    common = repo.git_common_dir()
    hooks_dir = common / "hooks"

    for hook_name in HOOK_NAMES:
        hook_path = hooks_dir / hook_name
        backup_path = hooks_dir / f"{hook_name}.gladron-backup"

        if hook_path.is_file():
            content = hook_path.read_text(encoding="utf-8", errors="replace")
            if MANAGED_MARKER in content:
                hook_path.unlink()
                if backup_path.is_file():
                    backup_path.replace(hook_path)
        elif backup_path.is_file():
            backup_path.replace(hook_path)

    hmac_secret_file = common / "gladron-hmac-secret"
    if hmac_secret_file.is_file():
        hmac_secret_file.unlink()

    push_token_file = common / "gladron-push-token"
    if push_token_file.is_file():
        push_token_file.unlink()

    spool_dir = common / "gladron-spool"
    if spool_dir.is_dir() and not any(spool_dir.iterdir()):
        with contextlib.suppress(OSError):
            spool_dir.rmdir()

    return hook_status(repo)


def hook_status(repo: GitRepo) -> list[HookStatus]:
    """Inspect and report the status of all Gladron Git hooks."""
    common = repo.git_common_dir()
    hooks_dir = common / "hooks"
    statuses: list[HookStatus] = []

    for name in HOOK_NAMES:
        hook_path = hooks_dir / name
        backup_path = hooks_dir / f"{name}.gladron-backup"

        installed = hook_path.is_file()
        has_backup = backup_path.is_file()
        managed = False

        if installed:
            try:
                text = hook_path.read_text(encoding="utf-8", errors="replace")
                managed = MANAGED_MARKER in text
            except OSError:
                managed = False

        statuses.append(
            HookStatus(
                name=name,
                installed=installed,
                managed=managed,
                has_backup=has_backup,
            )
        )

    return statuses
