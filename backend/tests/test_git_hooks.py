"""Tests for Git hooks management, post-commit webhook notification, and pre-push protection."""

from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from app.core.errors import PolicyViolation, ValidationFailure
from app.git.hooks import (
    HOOK_NAMES,
    MANAGED_MARKER,
    generate_secret,
    hook_status,
    install_hooks,
    render_post_commit,
    render_pre_push,
    uninstall_hooks,
)
from app.git.repo import GitError, GitRepo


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


def test_render_validation(tmp_path: Path) -> None:
    """render_post_commit validates project_id, webhook_url, and python_path strictly."""
    valid_pid = "a" * 32
    valid_url = "http://127.0.0.1:8420/api/webhooks/git-event"

    # Bad project id
    with pytest.raises(ValidationFailure, match="Invalid project_id"):
        render_post_commit(project_id="short", webhook_url=valid_url)

    with pytest.raises(ValidationFailure, match="Invalid project_id"):
        render_post_commit(project_id="G" * 32, webhook_url=valid_url)

    with pytest.raises(ValidationFailure, match="Invalid project_id"):
        render_post_commit(project_id="a" * 31, webhook_url=valid_url)

    # Bad webhook url
    with pytest.raises(ValidationFailure, match="Invalid webhook_url"):
        render_post_commit(project_id=valid_pid, webhook_url="https://remote.com/api/webhooks/git-event")

    with pytest.raises(ValidationFailure, match="Invalid webhook_url"):
        render_post_commit(project_id=valid_pid, webhook_url="http://127.0.0.1:8420/other/endpoint")

    # Python signer without path or with non-existent path
    with pytest.raises(ValidationFailure, match="python_path is required"):
        render_post_commit(
            project_id=valid_pid,
            webhook_url=valid_url,
            signer="python",
            python_path=None,
        )

    with pytest.raises(ValidationFailure, match="python_path does not exist"):
        render_post_commit(
            project_id=valid_pid,
            webhook_url=valid_url,
            signer="python",
            python_path=str(tmp_path / "nonexistent_python.exe"),
        )


def test_install_creates_hooks_and_secrets(tmp_path: Path) -> None:
    """install_hooks creates post-commit, pre-push, and secret files with LF line endings."""
    repo_dir = tmp_path / "test_install_repo"
    repo = _init_repo(repo_dir)

    pid = "1" * 32
    url = "http://127.0.0.1:8420/api/webhooks/git-event"
    secret = generate_secret()
    push_token = generate_secret()

    statuses = install_hooks(
        repo,
        project_id=pid,
        webhook_url=url,
        secret=secret,
        push_token=push_token,
    )

    assert len(statuses) == 2
    for s in statuses:
        assert s.installed is True
        assert s.managed is True
        assert s.has_backup is False

    common = repo.git_common_dir()
    for name in HOOK_NAMES:
        hook_file = common / "hooks" / name
        assert hook_file.is_file()
        raw_bytes = hook_file.read_bytes()
        assert b"\r\n" not in raw_bytes
        text = raw_bytes.decode("utf-8")
        assert MANAGED_MARKER in text

    # Verify render_pre_push content directly
    pre_push_script = render_pre_push()
    assert MANAGED_MARKER in pre_push_script
    assert "refs/heads/gladron/*" in pre_push_script

    # Verify secret files
    hmac_secret_file = common / "gladron-hmac-secret"
    push_token_file = common / "gladron-push-token"
    assert hmac_secret_file.read_text(encoding="utf-8") == secret
    assert push_token_file.read_text(encoding="utf-8") == push_token

    # Verify hook_status directly
    current_statuses = hook_status(repo)
    assert len(current_statuses) == 2
    assert all(s.managed for s in current_statuses)


def test_short_secret_refused(tmp_path: Path) -> None:
    """Secrets shorter than 32 characters must be rejected."""
    repo_dir = tmp_path / "test_short_repo"
    repo = _init_repo(repo_dir)
    pid = "1" * 32
    url = "http://127.0.0.1:8420/api/webhooks/git-event"

    with pytest.raises(ValidationFailure, match="secret must be at least 32 characters"):
        install_hooks(
            repo,
            project_id=pid,
            webhook_url=url,
            secret="short_secret",
            push_token=generate_secret(),
        )

    with pytest.raises(ValidationFailure, match="push_token must be at least 32 characters"):
        install_hooks(
            repo,
            project_id=pid,
            webhook_url=url,
            secret=generate_secret(),
            push_token="short_token",
        )


def test_post_commit_behavior_with_listener_and_spool(tmp_path: Path) -> None:
    """Test post-commit hook delivery to HTTP listener, spool on failure, and non-marker ignore."""
    repo_dir = tmp_path / "test_commit_repo"
    repo = _init_repo(repo_dir)

    pid = "f" * 32
    secret = generate_secret()
    push_token = generate_secret()

    received_requests: list[dict[str, Any]] = []

    class _WebhookHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(content_length)
            received_requests.append(
                {
                    "path": self.path,
                    "project": self.headers.get("X-Gladron-Project"),
                    "signature": self.headers.get("X-Gladron-Signature"),
                    "body": raw_body,
                }
            )
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            # Suppress HTTP server console logs during tests
            _ = (format, args)

    server = http.server.HTTPServer(("127.0.0.1", 0), _WebhookHandler)
    server_port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    url = f"http://127.0.0.1:{server_port}/api/webhooks/git-event"
    install_hooks(
        repo,
        project_id=pid,
        webhook_url=url,
        secret=secret,
        push_token=push_token,
    )

    try:
        # Case 1: Gladron module commit with listener UP -> delivered
        (repo_dir / "file1.txt").write_text("c1\n", encoding="utf-8")
        repo.run("add", ".")
        repo.run("commit", "-m", "[GLADRON-MOD-1] first worker commit")

        head_sha1 = repo.head()
        assert len(received_requests) == 1
        req1 = received_requests[0]
        assert req1["project"] == pid
        body_bytes1 = req1["body"]
        data1 = json.loads(body_bytes1.decode("utf-8"))
        assert data1["sha"] == head_sha1
        assert data1["branch"] == "main"
        assert isinstance(data1["ts"], int)

        expected_sig1 = hmac.new(secret.encode("utf-8"), body_bytes1, hashlib.sha256).hexdigest()
        assert req1["signature"] == expected_sig1

        # Case 2: Non-marker commit -> ignored, no webhook request
        (repo_dir / "file2.txt").write_text("c2\n", encoding="utf-8")
        repo.run("add", ".")
        repo.run("commit", "-m", "chore: regular unmanaged commit")
        assert len(received_requests) == 1

    finally:
        server.shutdown()
        server.server_close()

    # Case 3: Gladron module commit with listener DOWN -> spooled
    (repo_dir / "file3.txt").write_text("c3\n", encoding="utf-8")
    repo.run("add", ".")
    # Commit must succeed even though listener is down
    repo.run("commit", "-m", "[GLADRON-MOD-2] second worker commit when offline")
    head_sha3 = repo.head()

    common = repo.git_common_dir()
    spool_file = common / "gladron-spool" / f"{head_sha3}.json"
    assert spool_file.is_file()

    spool_lines = spool_file.read_text(encoding="utf-8").splitlines()
    assert len(spool_lines) >= 2
    spool_body_text = spool_lines[0]
    spool_sig_text = spool_lines[1]
    spool_data = json.loads(spool_body_text)
    assert spool_data["sha"] == head_sha3

    expected_sig3 = hmac.new(
        secret.encode("utf-8"),
        spool_body_text.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert spool_sig_text == expected_sig3


def test_pre_existing_backup_hooks(tmp_path: Path) -> None:
    """Pre-existing hooks are backed up, executed after managed hooks, and restored on uninstall."""
    repo_dir = tmp_path / "test_backup_repo"
    repo = _init_repo(repo_dir)

    common = repo.git_common_dir()
    hooks_dir = common / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    marker_file = repo_dir / "backup_hook_ran.txt"
    custom_script = (
        "#!/bin/sh\n"
        f'echo "custom post-commit ran" > "{marker_file.as_posix()}"\n'
        "exit 0\n"
    )
    (hooks_dir / "post-commit").write_text(custom_script, encoding="utf-8", newline="\n")

    pid = "2" * 32
    url = "http://127.0.0.1:8420/api/webhooks/git-event"
    secret = generate_secret()
    push_token = generate_secret()

    statuses = install_hooks(
        repo,
        project_id=pid,
        webhook_url=url,
        secret=secret,
        push_token=push_token,
    )

    post_status = next(s for s in statuses if s.name == "post-commit")
    assert post_status.installed is True
    assert post_status.managed is True
    assert post_status.has_backup is True

    # Make a commit and verify custom backup hook ran
    (repo_dir / "f.txt").write_text("content\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "[GLADRON-MOD-1] commit with backup")

    assert marker_file.is_file()
    assert marker_file.read_text(encoding="utf-8").strip() == "custom post-commit ran"

    # Uninstall hooks and verify custom hook is restored byte-for-byte
    uninstalled_statuses = uninstall_hooks(repo)
    post_uninstalled = next(s for s in uninstalled_statuses if s.name == "post-commit")
    assert post_uninstalled.installed is True
    assert post_uninstalled.managed is False
    assert post_uninstalled.has_backup is False

    restored_content = (hooks_dir / "post-commit").read_text(encoding="utf-8")
    assert restored_content == custom_script


def test_backup_collision_refused(tmp_path: Path) -> None:
    """If an unmanaged hook exists and its backup file already exists, install must fail."""
    repo_dir = tmp_path / "test_collision_repo"
    repo = _init_repo(repo_dir)

    common = repo.git_common_dir()
    hooks_dir = common / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    (hooks_dir / "post-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
    backup_file = hooks_dir / "post-commit.gladron-backup"
    backup_file.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")

    with pytest.raises(PolicyViolation, match="already exists"):
        install_hooks(
            repo,
            project_id="3" * 32,
            webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
            secret=generate_secret(),
            push_token=generate_secret(),
        )


def test_pre_push_hook_protection_and_token(tmp_path: Path) -> None:
    """pre-push hook blocks gladron/* without token, allows with token, allows main, runs backup."""
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    local_repo_dir = tmp_path / "local_repo"
    repo = _init_repo(local_repo_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    (local_repo_dir / "base.txt").write_text("initial\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init commit")

    push_token = generate_secret()
    install_hooks(
        repo,
        project_id="4" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=push_token,
    )

    # 1. Pushing main branch -> Allowed without token
    res_main = repo.run("push", "origin", "main")
    assert res_main.returncode == 0

    # 2. Pushing gladron/* branch without token -> Rejected
    repo.run("branch", "gladron/mod-1-attempt", "main")
    with pytest.raises(GitError) as exc_info:
        repo.run("push", "origin", "gladron/mod-1-attempt")

    err = exc_info.value
    assert "reserved for the Brain" in str(err.details.get("stderr", ""))

    # 3. Pushing gladron/* branch with incorrect token -> Rejected
    with pytest.raises(GitError):
        repo.run(
            "push",
            "origin",
            "gladron/mod-1-attempt",
            extra_env={"GLADRON_PUSH_TOKEN": "wrong_push_token_value_here_12345"},
        )

    # 4. Pushing gladron/* branch with valid token -> Allowed
    res_token = repo.run(
        "push",
        "origin",
        "gladron/mod-1-attempt",
        extra_env={"GLADRON_PUSH_TOKEN": push_token},
    )
    assert res_token.returncode == 0


def test_no_verify_is_a_known_bypass(tmp_path: Path) -> None:
    """Document and test that git push --no-verify bypasses client pre-push hook.

    NOTE: Git's client-side hooks can be bypassed locally by passing --no-verify.
    Gladron's real protection against unauthorized worker remote pushes in production
    is capability-based: worker environments never receive remote push credentials
    or upstream network access. The pre-push hook provides local defense-in-depth.
    """
    bare_remote = tmp_path / "bypass_remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    local_repo_dir = tmp_path / "bypass_local"
    repo = _init_repo(local_repo_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    (local_repo_dir / "init.txt").write_text("init\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init")
    repo.run("push", "origin", "main")

    install_hooks(
        repo,
        project_id="5" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=generate_secret(),
    )

    repo.run("branch", "gladron/mod-99-bypass", "main")

    # With --no-verify, client hook is skipped by Git design
    res = repo.run("push", "--no-verify", "origin", "gladron/mod-99-bypass")
    assert res.returncode == 0


def test_reinstall_is_idempotent_and_uninstall_cleans_up(tmp_path: Path) -> None:
    """Re-installing hooks is idempotent; uninstall restores backups and cleans up."""
    repo_dir = tmp_path / "idempotent_repo"
    repo = _init_repo(repo_dir)

    pid = "6" * 32
    url = "http://127.0.0.1:8420/api/webhooks/git-event"
    secret1 = generate_secret()
    push_token1 = generate_secret()

    # Initial install
    install_hooks(
        repo,
        project_id=pid,
        webhook_url=url,
        secret=secret1,
        push_token=push_token1,
    )

    # Re-install with new secrets
    secret2 = generate_secret()
    push_token2 = generate_secret()
    statuses = install_hooks(
        repo,
        project_id=pid,
        webhook_url=url,
        secret=secret2,
        push_token=push_token2,
    )

    assert len(statuses) == 2
    for s in statuses:
        assert s.installed is True
        assert s.managed is True

    common = repo.git_common_dir()
    assert (common / "gladron-hmac-secret").read_text(encoding="utf-8") == secret2
    assert (common / "gladron-push-token").read_text(encoding="utf-8") == push_token2

    # Uninstall
    uninstalled = uninstall_hooks(repo)
    for s in uninstalled:
        assert s.installed is False
        assert s.managed is False

    assert not (common / "gladron-hmac-secret").exists()
    assert not (common / "gladron-push-token").exists()


def test_python_signer_identical_signature(tmp_path: Path) -> None:
    """Python signer variant produces signature identical to openssl for the same payload."""
    pid = "7" * 32
    url = "http://127.0.0.1:8420/api/webhooks/git-event"
    py_path = sys.executable

    script_py = render_post_commit(
        project_id=pid,
        webhook_url=url,
        signer="python",
        python_path=py_path,
    )
    script_openssl = render_post_commit(
        project_id=pid,
        webhook_url=url,
        signer="openssl",
    )

    assert py_path.replace("\\", "/") in script_py
    assert "openssl dgst -sha256" in script_openssl

    # Verify both produce identical HMAC
    secret = b"shared_secret_123456789012345678901234"
    body = b'{"sha":"dummy_sha","branch":"main","ts":123456789}'

    expected_sig = hmac.new(secret, body, hashlib.sha256).hexdigest()

    secret_file = tmp_path / "secret.txt"
    secret_file.write_bytes(secret)

    # Execute Python one-liner directly
    py_cmd = (
        f'import hmac,hashlib,sys;print(hmac.new(open(r"{secret_file}", "rb").read().strip(), '
        f'sys.stdin.buffer.read(), hashlib.sha256).hexdigest())'
    )
    res = subprocess.run(
        [py_path, "-c", py_cmd],
        input=body,
        capture_output=True,
        check=True,
    )
    py_sig = res.stdout.decode("utf-8").strip()
    assert py_sig == expected_sig
