"""Tests for GladronPusher, webhook HMAC verification, and webhook API router."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.errors import AuthError, PolicyViolation, ValidationFailure
from app.git.hooks import generate_secret, install_hooks
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.git.webhook import (
    GitEvent,
    ReplayCache,
    build_webhook_router,
    verify_webhook,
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


# =====================================================================
# GladronPusher Tests
# =====================================================================


def test_pusher_without_hooks_installed_refused(tmp_path: Path) -> None:
    """Pushing without gladron-push-token present in git common dir must raise PolicyViolation."""
    repo = _init_repo(tmp_path / "repo")
    pusher = GladronPusher(repo)

    assert pusher.has_remote() is False

    with pytest.raises(PolicyViolation, match="Remote 'origin' is not configured"):
        pusher.push("main")

    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    repo.run("remote", "add", "origin", str(bare_remote))
    assert pusher.has_remote() is True

    with pytest.raises(PolicyViolation, match="hooks not installed"):
        pusher.push("main")


def test_pusher_unallowed_branch_refused(tmp_path: Path) -> None:
    """Pusher must refuse any branch that is neither base_branch nor starting with gladron/."""
    repo = _init_repo(tmp_path / "repo")
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    repo.run("remote", "add", "origin", str(bare_remote))

    pusher = GladronPusher(repo, base_branch="main")

    with pytest.raises(PolicyViolation, match="only 'main' or gladron/\\* branches are allowed"):
        pusher.push("feature/random-branch")


def test_pusher_happy_path_and_secret_redaction(tmp_path: Path) -> None:
    """Pusher succeeds with hooks installed and push token is never in raised error text."""
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    local_dir = tmp_path / "local"
    repo = _init_repo(local_dir)
    repo.run("remote", "add", "origin", str(bare_remote))

    (local_dir / "f.txt").write_text("hello\n", encoding="utf-8")
    repo.run("add", ".")
    repo.run("commit", "-m", "init commit")

    push_token = generate_secret()
    install_hooks(
        repo,
        project_id="8" * 32,
        webhook_url="http://127.0.0.1:8420/api/webhooks/git-event",
        secret=generate_secret(),
        push_token=push_token,
    )

    pusher = GladronPusher(repo, base_branch="main")

    # Push main branch
    res_main = pusher.push("main", remote="origin", set_upstream=True)
    assert res_main.returncode == 0

    # Create and push gladron/mod-1-x branch
    repo.run("branch", "gladron/mod-1-x", "main")
    res_mod = pusher.push("gladron/mod-1-x", remote="origin")
    assert res_mod.returncode == 0

    # Unknown remote refused
    with pytest.raises(PolicyViolation, match="Remote 'upstream' is not configured"):
        pusher.push("gladron/mod-1-x", remote="upstream")

    # Verify push_token is not leaked in error details if a push command fails
    fake_remote = tmp_path / "nonexistent_remote.git"
    repo.run("remote", "add", "broken", str(fake_remote))
    with pytest.raises(Exception) as exc_info:
        pusher.push("gladron/mod-1-x", remote="broken")

    err_str = str(exc_info.value)
    assert push_token not in err_str


# =====================================================================
# verify_webhook Tests
# =====================================================================


def test_verify_webhook_happy_path() -> None:
    """verify_webhook parses valid payload, checks HMAC, and returns GitEvent."""
    secret = "test_webhook_secret_12345678901234567890"
    pid = "a" * 32
    now = 1730000000.0
    body_data = {
        "sha": "1234567890abcdef1234567890abcdef12345678",
        "branch": "gladron/mod-1-feature",
        "ts": int(now),
    }
    body_bytes = json.dumps(body_data).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()

    replay = ReplayCache(clock=lambda: now)

    event = verify_webhook(
        secret=secret,
        body=body_bytes,
        signature=sig,
        project_header=pid,
        now=now,
        replay=replay,
    )

    assert isinstance(event, GitEvent)
    assert event.project_id == pid
    assert event.sha == body_data["sha"]
    assert event.branch == body_data["branch"]
    assert event.ts == int(now)


def test_verify_webhook_errors() -> None:
    """verify_webhook strictly rejects bad signature, wrong secret, stale ts, replays, and bad schemas."""
    secret = "test_webhook_secret_12345678901234567890"
    pid = "b" * 32
    now = 1730000000.0
    replay = ReplayCache(clock=lambda: now)

    valid_data = {
        "sha": "0123456789abcdef0123456789abcdef01234567",
        "branch": "main",
        "ts": int(now),
    }
    valid_body = json.dumps(valid_data).encode("utf-8")
    valid_sig = hmac.new(secret.encode("utf-8"), valid_body, hashlib.sha256).hexdigest()

    # Bad project header
    with pytest.raises(ValidationFailure, match="Invalid project header"):
        verify_webhook(
            secret=secret,
            body=valid_body,
            signature=valid_sig,
            project_header="short",
            now=now,
            replay=replay,
        )

    # Bad signature format
    with pytest.raises(AuthError, match="bad signature"):
        verify_webhook(
            secret=secret,
            body=valid_body,
            signature="not_hex_length_64",
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Wrong secret
    with pytest.raises(AuthError, match="bad signature"):
        verify_webhook(
            secret="different_secret_value_1234567890123456",
            body=valid_body,
            signature=valid_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Tampered body
    with pytest.raises(AuthError, match="bad signature"):
        verify_webhook(
            secret=secret,
            body=valid_body + b" ",
            signature=valid_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Stale timestamp (past)
    stale_past_data = dict(valid_data, ts=int(now - 301))
    stale_past_body = json.dumps(stale_past_data).encode("utf-8")
    stale_past_sig = hmac.new(secret.encode("utf-8"), stale_past_body, hashlib.sha256).hexdigest()
    with pytest.raises(AuthError, match="stale"):
        verify_webhook(
            secret=secret,
            body=stale_past_body,
            signature=stale_past_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Future timestamp
    future_data = dict(valid_data, ts=int(now + 301))
    future_body = json.dumps(future_data).encode("utf-8")
    future_sig = hmac.new(secret.encode("utf-8"), future_body, hashlib.sha256).hexdigest()
    with pytest.raises(AuthError, match="stale"):
        verify_webhook(
            secret=secret,
            body=future_body,
            signature=future_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Replay protection: first call succeeds, second fails
    replay_sig = hmac.new(secret.encode("utf-8"), valid_body, hashlib.sha256).hexdigest()
    verify_webhook(
        secret=secret,
        body=valid_body,
        signature=replay_sig,
        project_header=pid,
        now=now,
        replay=replay,
    )
    with pytest.raises(AuthError, match="replay"):
        verify_webhook(
            secret=secret,
            body=valid_body,
            signature=replay_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Extra JSON key
    extra_key_data = dict(valid_data, extra_key="forbidden")
    extra_key_body = json.dumps(extra_key_data).encode("utf-8")
    extra_key_sig = hmac.new(secret.encode("utf-8"), extra_key_body, hashlib.sha256).hexdigest()
    with pytest.raises(ValidationFailure, match="Body must contain exactly sha, branch, ts"):
        verify_webhook(
            secret=secret,
            body=extra_key_body,
            signature=extra_key_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Bad sha length
    bad_sha_data = dict(valid_data, sha="short_sha")
    bad_sha_body = json.dumps(bad_sha_data).encode("utf-8")
    bad_sha_sig = hmac.new(secret.encode("utf-8"), bad_sha_body, hashlib.sha256).hexdigest()
    with pytest.raises(ValidationFailure, match="Invalid sha in body"):
        verify_webhook(
            secret=secret,
            body=bad_sha_body,
            signature=bad_sha_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )

    # Bad branch characters
    bad_branch_data = dict(valid_data, branch="branch with spaces and *?")
    bad_branch_body = json.dumps(bad_branch_data).encode("utf-8")
    bad_branch_sig = hmac.new(secret.encode("utf-8"), bad_branch_body, hashlib.sha256).hexdigest()
    with pytest.raises(ValidationFailure, match="Invalid branch in body"):
        verify_webhook(
            secret=secret,
            body=bad_branch_body,
            signature=bad_branch_sig,
            project_header=pid,
            now=now,
            replay=replay,
        )


# =====================================================================
# build_webhook_router Tests
# =====================================================================


def test_webhook_router_endpoints() -> None:
    """Test webhook router dispatch, error responses, payload limit, and replay rejection."""
    secret = "secret_key_for_project_c" + ("0" * 20)
    pid = "c" * 32
    fixed_now = 1730005000.0

    recorded_events: list[GitEvent] = []

    def _secret_for(p: str) -> str | None:
        return secret if p == pid else None

    def _on_event(ev: GitEvent) -> None:
        if ev.branch == "explode":
            raise RuntimeError("Handler exception simulated")
        recorded_events.append(ev)

    replay_cache = ReplayCache(clock=lambda: fixed_now)
    router = build_webhook_router(
        secret_for=_secret_for,
        on_event=_on_event,
        replay=replay_cache,
        clock=lambda: fixed_now,
    )

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    # 1. Happy path: valid request -> 200 {"accepted": True}
    data = {
        "sha": "abcdef0123456789abcdef0123456789abcdef01",
        "branch": "main",
        "ts": int(fixed_now),
    }
    body_bytes = json.dumps(data).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()

    res = client.post(
        "/api/webhooks/git-event",
        content=body_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": pid,
            "X-Gladron-Signature": sig,
        },
    )
    assert res.status_code == 200
    assert res.json() == {"accepted": True}
    assert len(recorded_events) == 1
    assert recorded_events[0].sha == data["sha"]

    # 2. Replay: second identical request -> 401
    res_replay = client.post(
        "/api/webhooks/git-event",
        content=body_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": pid,
            "X-Gladron-Signature": sig,
        },
    )
    assert res_replay.status_code == 401
    assert res_replay.json() == {"error": {"code": "AUTH_ERROR", "message": "rejected"}}

    # 3. Unknown project vs Bad signature: byte-identical 401 responses
    dummy_data = {
        "sha": "9999999999abcdef0123456789abcdef01234567",
        "branch": "main",
        "ts": int(fixed_now),
    }
    dummy_body = json.dumps(dummy_data).encode("utf-8")
    dummy_sig = hmac.new(secret.encode("utf-8"), dummy_body, hashlib.sha256).hexdigest()

    # Unknown project
    res_unknown_pid = client.post(
        "/api/webhooks/git-event",
        content=dummy_body,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": "d" * 32,
            "X-Gladron-Signature": dummy_sig,
        },
    )
    assert res_unknown_pid.status_code == 401

    # Bad signature for valid project
    res_bad_sig = client.post(
        "/api/webhooks/git-event",
        content=dummy_body,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": pid,
            "X-Gladron-Signature": "0" * 64,
        },
    )
    assert res_bad_sig.status_code == 401
    assert res_unknown_pid.content == res_bad_sig.content

    # 4. Body over 4 KB -> 400
    oversized_body = b"{" + (b" " * 4100) + b"}"
    res_oversized = client.post(
        "/api/webhooks/git-event",
        content=oversized_body,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": pid,
            "X-Gladron-Signature": "0" * 64,
        },
    )
    assert res_oversized.status_code == 400

    # 5. Handler exception in on_event still responds 200 {"accepted": True}
    data_explode = {
        "sha": "8888888888abcdef0123456789abcdef01234567",
        "branch": "explode",
        "ts": int(fixed_now),
    }
    body_explode = json.dumps(data_explode).encode("utf-8")
    sig_explode = hmac.new(secret.encode("utf-8"), body_explode, hashlib.sha256).hexdigest()

    res_explode = client.post(
        "/api/webhooks/git-event",
        content=body_explode,
        headers={
            "Content-Type": "application/json",
            "X-Gladron-Project": pid,
            "X-Gladron-Signature": sig_explode,
        },
    )
    assert res_explode.status_code == 200
    assert res_explode.json() == {"accepted": True}
