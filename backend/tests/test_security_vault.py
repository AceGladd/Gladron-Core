"""Tests for SecretVault, keyring backends, and redaction integration."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path

import keyring.backends.fail
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import KeyringError, PasswordDeleteError

from app.core.config import default_data_dir, ensure_data_dirs, load_settings, render_settings_toml
from app.core.errors import (
    PathEscapeError,
    SecretNotFoundError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.ids import new_id
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor
from app.core.security import (
    MASK,
    MAX_SECRET_LENGTH,
    SERVICE_NAME,
    SecretVault,
    mask_secret,
)
from app.core.winapi import JobObject, get_idle_seconds


class InMemoryKeyring(KeyringBackend):
    """In-memory keyring backend for isolated testing."""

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
            raise PasswordDeleteError(f"Password not found for {username}")
        del self._store[key]


class BrokenKeyring(KeyringBackend):
    """Simulated failing backend raising KeyringError on all calls."""

    priority = 1

    def __init__(self) -> None:
        self._active: bool = True

    def get_password(self, service: str, username: str) -> str | None:
        raise KeyringError("Simulated backend get error")

    def set_password(self, service: str, username: str, password: str) -> None:
        raise KeyringError("Simulated backend set error")

    def delete_password(self, service: str, username: str) -> None:
        raise KeyringError("Simulated backend delete error")


def test_vault_set_and_get_round_trip(tmp_path: Path) -> None:
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "idx.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    name = "database_password"
    val = "s3cr3t_p@ssw0rd!"
    vault.set(name, val)

    assert vault.get(name) == val
    assert vault.has(name) is True


def test_vault_list_names_persisted_in_index_without_secrets(tmp_path: Path) -> None:
    backend = InMemoryKeyring()
    idx_file = tmp_path / "idx.json"
    vault = SecretVault(
        index_path=idx_file,
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    vault.set("z_key", "secret_z_value_123")
    vault.set("a_key", "secret_a_value_456")

    assert vault.list_names() == ["a_key", "z_key"]

    raw_json = idx_file.read_text(encoding="utf-8")
    data = json.loads(raw_json)
    assert data == {"names": ["a_key", "z_key"]}
    assert "secret_z_value_123" not in raw_json
    assert "secret_a_value_456" not in raw_json


def test_vault_masked_output_and_no_secret_leak(tmp_path: Path) -> None:
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "idx.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    secret_val = "sensitive_token_9999"
    vault.set("api_token", secret_val)

    masked_val = vault.masked("api_token")
    assert masked_val == MASK
    assert masked_val == "••••••••••••"
    assert secret_val not in masked_val
    assert mask_secret("another_secret_value") == MASK


def test_vault_delete_removes_from_backend_and_index(tmp_path: Path) -> None:
    backend = InMemoryKeyring()
    idx_file = tmp_path / "idx.json"
    vault = SecretVault(
        index_path=idx_file,
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    vault.set("to_remove", "temp_secret_12345")
    assert vault.has("to_remove") is True
    assert vault.list_names() == ["to_remove"]
    assert backend.get_password(SERVICE_NAME, "to_remove") == "temp_secret_12345"

    vault.delete("to_remove")
    assert vault.has("to_remove") is False
    assert vault.list_names() == []
    assert backend.get_password(SERVICE_NAME, "to_remove") is None

    data = json.loads(idx_file.read_text(encoding="utf-8"))
    assert data == {"names": []}


def test_vault_get_and_delete_missing_name_raise_secret_not_found(tmp_path: Path) -> None:
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "idx.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    with pytest.raises(SecretNotFoundError) as exc_get:
        vault.get("missing_key")
    assert exc_get.value.code == "SECRET_NOT_FOUND"

    with pytest.raises(SecretNotFoundError) as exc_del:
        vault.delete("missing_key")
    assert exc_del.value.code == "SECRET_NOT_FOUND"

    with pytest.raises(SecretNotFoundError) as exc_mask:
        vault.masked("missing_key")
    assert exc_mask.value.code == "SECRET_NOT_FOUND"


def test_vault_validation_failure_on_invalid_name_and_value(tmp_path: Path) -> None:
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "idx.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    invalid_names = ["", "1numeric", "UPPER", "a", "a" * 65, "bad name", "bad/key", "bad:key"]
    for name in invalid_names:
        with pytest.raises(ValidationFailure):
            vault.set(name, "valid_value_123")
        with pytest.raises(ValidationFailure):
            vault.get(name)
        with pytest.raises(ValidationFailure):
            vault.delete(name)
        with pytest.raises(ValidationFailure):
            vault.masked(name)
        assert vault.has(name) is False

    with pytest.raises(ValidationFailure):
        vault.set("valid_name", "")

    oversized = "x" * (MAX_SECRET_LENGTH + 1)
    with pytest.raises(ValidationFailure):
        vault.set("valid_name", oversized)


def test_vault_fail_closed_untrusted_backend(tmp_path: Path) -> None:
    with pytest.raises(VaultUnavailableError) as exc_mem:
        SecretVault(index_path=tmp_path / "idx.json", backend=InMemoryKeyring())
    assert exc_mem.value.details.get("backend") == "InMemoryKeyring"

    with pytest.raises(VaultUnavailableError) as exc_fail:
        fail_backend = keyring.backends.fail.Keyring()  # type: ignore[no-untyped-call]  # untyped backend init
        SecretVault(index_path=tmp_path / "idx.json", backend=fail_backend)
    assert exc_fail.value.details.get("backend") == "Keyring"


def test_vault_redactor_registration_and_unregistration(tmp_path: Path) -> None:
    red = Redactor()
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "idx.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
        redactor=red,
    )

    secret_val = "super_confidential_token_xyz"
    vault.set("my_token", secret_val)

    text = f"Payload secret is {secret_val}"
    assert red.redact(text) == "Payload secret is [REDACTED]"

    vault.delete("my_token")
    assert red.redact(text) == f"Payload secret is {secret_val}"

    # Also test short secret (< 8 chars) where redactor registration is bypassed
    short_val = "short"
    vault.set("short_secret", short_val)
    short_text = f"Payload short is {short_val}"
    assert red.redact(short_text) == short_text
    vault.delete("short_secret")
    assert red.redact(short_text) == short_text


def test_vault_corrupt_index_file_tolerated(tmp_path: Path) -> None:
    idx_file = tmp_path / "corrupt_idx.json"
    idx_file.write_text("NOT_JSON {{{ broken syntax", encoding="utf-8")

    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=idx_file,
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    assert vault.list_names() == []
    assert vault.has("some_key") is False

    vault.set("valid_key", "val12345")
    assert vault.list_names() == ["valid_key"]

    parsed = json.loads(idx_file.read_text(encoding="utf-8"))
    assert parsed == {"names": ["valid_key"]}

    # Non-dict JSON
    idx_file.write_text(json.dumps(["a", "b"]), encoding="utf-8")
    assert vault.list_names() == []

    # Non-list names in JSON
    idx_file.write_text(json.dumps({"names": "invalid"}), encoding="utf-8")
    assert vault.list_names() == []

    # Mixed list containing non-string or invalid names
    idx_file.write_text(json.dumps({"names": [123, "valid_key", "BAD_NAME"]}), encoding="utf-8")
    assert vault.list_names() == ["valid_key"]


def test_vault_error_message_never_includes_secret(tmp_path: Path) -> None:
    backend = InMemoryKeyring()
    vault = SecretVault(
        index_path=tmp_path / "idx.json",
        backend=backend,
        trusted_backend_names=frozenset({"InMemoryKeyring"}),
    )

    with pytest.raises(SecretNotFoundError) as exc_nf:
        vault.get("missing_key")
    assert "missing_key" in exc_nf.value.message

    secret_candidate = "SUPER_SECRET_PAYLOAD_ABC"
    with pytest.raises(ValidationFailure) as exc_val:
        vault.set("bad key!", secret_candidate)
    assert secret_candidate not in exc_val.value.message
    assert secret_candidate not in str(exc_val.value.details)


def test_vault_keyring_error_maps_to_vault_unavailable(tmp_path: Path) -> None:
    broken = BrokenKeyring()
    vault = SecretVault(
        index_path=tmp_path / "idx.json",
        backend=broken,
        trusted_backend_names=frozenset({"BrokenKeyring"}),
    )

    with pytest.raises(VaultUnavailableError):
        vault.set("valid_key", "secret123")

    with pytest.raises(VaultUnavailableError):
        vault.get("valid_key")

    with pytest.raises(VaultUnavailableError):
        vault.delete("valid_key")


@pytest.mark.windows_only
def test_vault_real_windows_backend(tmp_path: Path) -> None:
    from keyring.backends.Windows import WinVaultKeyring

    real_backend = WinVaultKeyring()  # type: ignore[no-untyped-call]  # untyped backend init
    keyring.set_keyring(real_backend)
    test_service = f"gladron_core_test_{new_id()}"
    test_key = f"key_{new_id()[:8]}"
    secret_val = f"secret_value_{new_id()}"

    vault = SecretVault(
        index_path=tmp_path / "real_idx.json",
        backend=real_backend,
        service_name=test_service,
    )

    try:
        vault.set(test_key, secret_val)
        assert vault.get(test_key) == secret_val
        assert vault.has(test_key) is True
        assert vault.masked(test_key) == MASK
        assert vault.list_names() == [test_key]

        vault.delete(test_key)
        assert vault.has(test_key) is False
        assert vault.list_names() == []
    finally:
        with contextlib.suppress(Exception):
            vault.delete(test_key)


def test_vault_integration_coverage(tmp_path: Path) -> None:
    from keyring.backends.Windows import WinVaultKeyring

    # Default backend construction in SecretVault
    keyring.set_keyring(WinVaultKeyring())  # type: ignore[no-untyped-call]  # untyped backend init
    default_vault = SecretVault(
        index_path=tmp_path / "default_be.json",
        service_name="test_default_be",
    )
    assert default_vault.list_names() == []

    # Exercise ids and types
    from app.core.enums import GateId
    from app.core.ids import sha256_hex, to_iso_z, utcnow
    from app.core.types import make_fingerprint

    now = utcnow()
    iso = to_iso_z(now)
    assert "Z" in iso
    assert sha256_hex("test_str")
    fp = make_fingerprint(GateId.G1, "RULE_01", "test.py", "line 10 error")
    assert len(fp) == 16

    dirs = ensure_data_dirs(tmp_path / "data")
    assert default_data_dir() is not None
    assert (dirs.root / "settings.toml") == dirs.settings_path
    from app.core.config import load_policy, write_default_settings

    assert write_default_settings(dirs.settings_path) is True
    settings = load_settings(tmp_path / "data")
    rendered = render_settings_toml(settings)
    assert "api_port" in rendered

    repo_policy = Path(__file__).resolve().parents[2] / "policy.toml"
    policy = load_policy(repo_policy)
    assert policy.research.allowlist

    # Exercise path validation
    resolved = resolve_within("gladron.db", [dirs.root])
    assert resolved == dirs.db_path.resolve()
    assert is_reserved_windows_name("NUL")
    assert is_reserved_windows_name("COM1")
    assert is_reserved_windows_name("lpt1.txt")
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

    # Exercise redactor
    red = Redactor()
    token = "test_integration_token_123"
    red.register(token)
    assert "[REDACTED]" in red.redact(f"str {token}")
    assert red.redact_obj({"k": token, "list": [token], "tup": (token, 1)}) == {
        "k": "[REDACTED]",
        "list": ["[REDACTED]"],
        "tup": ("[REDACTED]", 1),
    }
    red.unregister(token)
    assert red.find_patterns("AKIA1234567890ABCDEF")

    from app.core.redactor import high_entropy_tokens, shannon_entropy

    assert shannon_entropy("random_token_123") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")

    # Exercise safe_exec
    from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail

    trunc_text, is_trunc = truncate_head_tail("hello world", 64)
    assert not is_trunc
    assert trunc_text == "hello world"

    long_text, was_truncated = truncate_head_tail("A" * 200, 64)
    assert was_truncated
    assert "truncated" in long_text

    with pytest.raises(ValidationFailure):
        truncate_head_tail("small", 10)

    env = build_env(["PATH"], extra={"FOO": "BAR"})
    assert "FOO" in env

    with pytest.raises(ValidationFailure):
        build_env(["PATH"], extra={"BAD=KEY": "VAL"})

    sync_res = safe_run(
        [sys.executable, "-c", "import sys; sys.stdout.write('sync_ok')"],
        cwd=tmp_path,
        timeout_s=5.0,
    )
    assert sync_res.stdout == "sync_ok"

    res = asyncio.run(
        safe_run_async(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write(sys.stdin.read().strip())",
            ],
            cwd=tmp_path,
            timeout_s=5.0,
            stdin_text="coverage_stdin_ok",
        )
    )
    assert res.stdout == "coverage_stdin_ok"

    # Exercise winapi
    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    idle = get_idle_seconds()
    assert idle >= 0.0

    # Exercise winapi
    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    idle = get_idle_seconds()
    assert idle >= 0.0
