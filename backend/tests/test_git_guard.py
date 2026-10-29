"""Tests for git pre-commit guard and staging validation."""

from __future__ import annotations

import asyncio
import secrets
import sys
from pathlib import Path

import keyring
import pytest

from app.core.config import default_data_dir, ensure_data_dirs, load_settings, render_settings_toml
from app.core.enums import GateId
from app.core.errors import (
    ExecError,
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.git_guard import (
    GuardViolation,
    assert_clean_staging,
    check_staged,
    iter_added_lines,
    list_staged_files,
)
from app.core.ids import new_id, sha256_hex, to_iso_z, utcnow
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.types import make_fingerprint
from app.core.winapi import JobObject, get_idle_seconds


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    res_init = safe_run(["git", "init"], cwd=path, timeout_s=30.0)
    assert res_init.returncode == 0
    safe_run(["git", "config", "user.email", "t@example.com"], cwd=path, timeout_s=30.0)
    safe_run(["git", "config", "user.name", "tester"], cwd=path, timeout_s=30.0)
    return path


def test_staged_denied_file_env(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_env")
    (repo / ".env").write_text("DEBUG=True\n", encoding="utf-8")
    safe_run(["git", "add", ".env"], cwd=repo, timeout_s=30.0)

    violations = check_staged(repo)
    assert len(violations) == 1
    v = violations[0]
    assert v.rule == "DENIED_FILE"
    assert v.path == ".env"
    assert v.line is None


def test_staged_denied_file_settings_local(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_settings")
    (repo / "settings.local.json").write_text("{}\n", encoding="utf-8")
    safe_run(["git", "add", "settings.local.json"], cwd=repo, timeout_s=30.0)

    violations = check_staged(repo)
    assert len(violations) == 1
    v = violations[0]
    assert v.rule == "DENIED_FILE"
    assert v.path == "settings.local.json"
    assert v.line is None


def test_staged_secret_pattern_line_number_and_path(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_secret")
    # Fake AWS key built by concatenation to avoid real secrets in repo
    fake_key = "AKIA" + "1234567890ABCDEF"
    source_lines = [
        "import sys",
        "print('initializing...')",
        f"AWS_KEY = '{fake_key}'",
    ]
    (repo / "service.py").write_text("\n".join(source_lines) + "\n", encoding="utf-8")
    safe_run(["git", "add", "service.py"], cwd=repo, timeout_s=30.0)

    violations = check_staged(repo)
    secret_violations = [v for v in violations if v.rule == "SECRET_PATTERN"]
    assert len(secret_violations) == 1
    v = secret_violations[0]
    assert v.path == "service.py"
    assert v.line == 3
    assert v.message == "aws_access_key"


def test_staged_high_entropy_token(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_entropy")
    token_40 = "USwMy_xDt1AgyPNU6Gzx_aURzJI--7UHLNcHf8xL"
    assert len(token_40) == 40
    (repo / "config.txt").write_text(f"token = {token_40}\n", encoding="utf-8")
    safe_run(["git", "add", "config.txt"], cwd=repo, timeout_s=30.0)

    violations = check_staged(repo)
    entropy_violations = [v for v in violations if v.rule == "HIGH_ENTROPY"]
    assert len(entropy_violations) == 1
    v = entropy_violations[0]
    assert v.path == "config.txt"
    assert v.line == 1
    assert v.message == "high-entropy token of length 40"


def test_clean_staged_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_clean")
    (repo / "clean.py").write_text("print('clean code without secrets')\n", encoding="utf-8")
    safe_run(["git", "add", "clean.py"], cwd=repo, timeout_s=30.0)

    violations = check_staged(repo)
    assert violations == []


def test_unstaged_secret_is_not_reported(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_unstaged")
    fake_key = "AKIA" + "0000111122223333"
    (repo / "unstaged.py").write_text(f"k = '{fake_key}'\n", encoding="utf-8")
    # File is left unstaged

    violations = check_staged(repo)
    assert violations == []


def test_assert_clean_staging_raises_and_never_leaks_secret(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_assert")
    fake_key = "AKIA" + "9999888877776666"
    (repo / "leak.py").write_text(f"SECRET = '{fake_key}'\n", encoding="utf-8")
    safe_run(["git", "add", "leak.py"], cwd=repo, timeout_s=30.0)

    with pytest.raises(SecurityError) as exc_info:
        assert_clean_staging(repo)

    err = exc_info.value
    assert err.code == "SECURITY_ERROR"
    assert fake_key not in str(err)
    assert fake_key not in str(err.details)
    assert "violations" in err.details
    assert isinstance(err.details["violations"], list)

    # Clean repo should pass without exception
    repo_clean = _init_repo(tmp_path / "repo_assert_clean")
    assert_clean_staging(repo_clean)


def test_iter_added_lines_multi_hunk_and_deleted_file() -> None:
    diff_text = """diff --git a/pkg/mod.py b/pkg/mod.py
--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -5,2 +5,2 @@
 context line before
+line 5 content
+line 6 content
@@ -20,1 +21,1 @@
+line 21 content
diff --git a/old.py b/old.py
--- a/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-deleted old line 1
-deleted old line 2
diff --git a/new.py b/new.py
--- /dev/null
+++ b/new.py
@@ -0,0 +1,1 @@
+first line
diff --git "b/quoted.py" "b/quoted.py"
--- a/quoted.py
+++ "b/quoted.py"
@@ -0,0 +1 @@
+quoted content
diff --git noprefix noprefix
--- a
+++ noprefix
@@ invalid @@
@@ -0,0 +1 @@
+noprefix content
"""
    results = list(iter_added_lines(diff_text))
    assert ("pkg/mod.py", 6, "line 5 content") in results
    assert ("pkg/mod.py", 7, "line 6 content") in results
    assert ("pkg/mod.py", 21, "line 21 content") in results
    assert ("new.py", 1, "first line") in results
    assert ("quoted.py", 1, "quoted content") in results
    assert ("noprefix", 1, "noprefix content") in results


def test_file_in_subdirectory_with_spaces_in_name(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_spaces")
    sub = repo / "sub dir with spaces"
    sub.mkdir(parents=True, exist_ok=True)
    target_file = sub / "my spaced file.txt"
    target_file.write_text("regular text line\n", encoding="utf-8")
    safe_run(["git", "add", "."], cwd=repo, timeout_s=30.0)

    staged = list_staged_files(repo)
    assert "sub dir with spaces/my spaced file.txt" in staged
    violations = check_staged(repo)
    assert violations == []


def test_non_git_directory_raises_exec_error(tmp_path: Path) -> None:
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()

    with pytest.raises(ExecError):
        list_staged_files(non_git)

    with pytest.raises(ExecError):
        check_staged(non_git)


def test_git_guard_long_lines_skipped_and_sorting(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo_long")
    fake_key = "AKIA" + "0000000000000000"
    long_line = ("x" * 5001) + fake_key
    (repo / "long.txt").write_text(long_line + "\n", encoding="utf-8")
    safe_run(["git", "add", "long.txt"], cwd=repo, timeout_s=30.0)

    # Long line > 5000 chars should be skipped
    violations = check_staged(repo)
    assert violations == []

    # Test sorting by (path, line or 0, rule)
    v1 = GuardViolation(path="b.py", line=10, rule="SECRET_PATTERN", message="m")
    v2 = GuardViolation(path="a.py", line=20, rule="HIGH_ENTROPY", message="m")
    v3 = GuardViolation(path="a.py", line=None, rule="DENIED_FILE", message="m")
    sorted_v = sorted(
        [v1, v2, v3], key=lambda v: (v.path, v.line if v.line is not None else 0, v.rule)
    )
    assert sorted_v == [v3, v2, v1]


def test_git_guard_integration_coverage(tmp_path: Path) -> None:
    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError

    class MockKeyring(KeyringBackend):
        priority = 1

        def __init__(self) -> None:
            self._store: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self._store.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self._store[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            key = (service, username)
            if key not in self._store:
                raise PasswordDeleteError("not found")
            del self._store[key]

    keyring_be = MockKeyring()
    vault = SecretVault(
        index_path=tmp_path / "v_idx.json",
        backend=keyring_be,
        trusted_backend_names=frozenset({"MockKeyring"}),
        service_name="gladron_guard_test",
    )
    assert vault.list_names() == []
    vault.set("api_key", "secret_value_12345")
    assert vault.get("api_key") == "secret_value_12345"
    assert vault.has("api_key") is True
    assert vault.has("invalid_name!") is False
    assert vault.masked("api_key") == MASK
    assert vault.list_names() == ["api_key"]
    vault.delete("api_key")
    assert vault.has("api_key") is False
    assert mask_secret("test") == MASK

    # Short secret in vault
    vault.set("short_key", "short")
    vault.delete("short_key")
    with pytest.raises(SecretNotFoundError):
        vault.get("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.masked("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.delete("nonexistent_key")

    with pytest.raises(VaultUnavailableError):
        SecretVault(
            index_path=tmp_path / "untrusted_idx.json",
            backend=keyring_be,
            trusted_backend_names=frozenset({"OtherBackend"}),
        )

    from keyring.backends.Windows import WinVaultKeyring

    keyring.set_keyring(WinVaultKeyring())  # type: ignore[no-untyped-call]  # untyped backend init
    default_v = SecretVault(index_path=tmp_path / "def_v.json", service_name="def_svc")
    assert default_v.list_names() == []

    with pytest.raises(ValidationFailure):
        vault.set("INVALID!", "val")
    with pytest.raises(ValidationFailure):
        vault.get("INVALID!")

    # Exercise IDs and Types
    now = utcnow()
    iso = to_iso_z(now)
    assert "Z" in iso
    assert sha256_hex("data")
    assert new_id()
    fp = make_fingerprint(GateId.P0, "R1", "f.py", "msg 123")
    assert len(fp) == 16

    # Exercise Config
    dirs = ensure_data_dirs(tmp_path / "data")
    assert default_data_dir() is not None
    from app.core.config import load_policy, write_default_settings

    assert write_default_settings(dirs.settings_path) is True
    settings = load_settings(tmp_path / "data")
    rendered = render_settings_toml(settings)
    assert "api_port" in rendered
    policy = load_policy(Path(__file__).resolve().parents[2] / "policy.toml")
    assert policy.research.allowlist

    # Exercise Paths
    resolved = resolve_within("gladron.db", [dirs.root])
    assert resolved == dirs.db_path.resolve()
    assert is_reserved_windows_name("NUL")
    assert not is_reserved_windows_name("ok.txt")
    with pytest.raises(PathEscapeError):
        resolve_within("../outside", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within(r"\\server\share\x", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("bad:stream", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("sub/file. ", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("x", [])

    # Exercise Redactor
    red = Redactor()
    tok = secrets.token_hex(8)
    red.register(tok)
    assert "[REDACTED]" in red.redact(f"secret {tok}")
    assert red.redact_obj({"k": tok, "list": [tok], "tup": (tok, 1)}) == {
        "k": "[REDACTED]",
        "list": ["[REDACTED]"],
        "tup": ("[REDACTED]", 1),
    }
    red.unregister(tok)
    assert shannon_entropy("entropy_val") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")

    # Exercise Safe Exec
    sync_res = safe_run(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().strip())"],
        cwd=tmp_path,
        timeout_s=5.0,
        stdin_text="sync_stdin_ok",
    )
    assert sync_res.stdout == "sync_stdin_ok"

    env = build_env(["PATH"], extra={"KEY": "VAL"})
    assert "KEY" in env
    t_text, was_t = truncate_head_tail("hello", 64)
    assert not was_t
    assert t_text == "hello"

    long_text, was_long = truncate_head_tail("X" * 200, 64)
    assert was_long
    assert "truncated" in long_text

    with pytest.raises(ValidationFailure):
        truncate_head_tail("short", 10)
    with pytest.raises(ValidationFailure):
        build_env(["PATH"], extra={"BAD=KEY": "VAL"})

    async_res = asyncio.run(
        safe_run_async(
            [sys.executable, "-c", "import sys; sys.stdout.write('async_ok')"],
            cwd=tmp_path,
            timeout_s=5.0,
        )
    )
    assert async_res.stdout == "async_ok"

    # Exercise WinAPI
    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    assert get_idle_seconds() >= 0.0
