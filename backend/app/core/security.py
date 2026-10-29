"""Security and credentials vault management."""

from __future__ import annotations

import contextlib
import json
import re
import tempfile
import threading
from pathlib import Path
from typing import Final

import keyring
from keyring.backend import KeyringBackend
from keyring.errors import KeyringError, PasswordDeleteError

from app.core.errors import SecretNotFoundError, ValidationFailure, VaultUnavailableError
from app.core.redactor import Redactor, get_redactor

SERVICE_NAME: Final[str] = "gladron_core"
MAX_SECRET_LENGTH: Final[int] = 1024
MASK: Final[str] = "••••••••••••"
NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")


def mask_secret(value: str) -> str:
    """Always return fixed MASK regardless of input to avoid leaking length or contents."""
    _ = value
    return MASK


class SecretVault:
    """Manages secure storage of credentials in OS keyring with a local index."""

    def __init__(
        self,
        *,
        index_path: Path,
        backend: KeyringBackend | None = None,
        trusted_backend_names: frozenset[str] = frozenset({"WinVaultKeyring"}),
        service_name: str = SERVICE_NAME,
        redactor: Redactor | None = None,
    ) -> None:
        if backend is None:
            backend = keyring.get_keyring()

        backend_name = type(backend).__name__
        if backend_name not in trusted_backend_names:
            raise VaultUnavailableError(
                f"Untrusted keyring backend '{backend_name}'",
                details={"backend": backend_name},
            )

        self._backend: KeyringBackend = backend
        self._index_path: Path = index_path
        self._service_name: str = service_name
        self._redactor: Redactor = redactor if redactor is not None else get_redactor()
        self._lock: threading.Lock = threading.Lock()

    def _read_index_names(self) -> set[str]:
        if not self._index_path.is_file():
            return set()
        try:
            raw = self._index_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                names = data.get("names")
                if isinstance(names, list):
                    return {
                        item
                        for item in names
                        if isinstance(item, str) and NAME_RE.match(item)
                    }
        except (json.JSONDecodeError, OSError, TypeError, ValueError, UnicodeDecodeError):
            return set()
        return set()

    def _write_index_names(self, names: set[str]) -> None:
        self._index_path.parent.mkdir(parents=True, exist_ok=True)
        sorted_names = sorted(names)
        content = json.dumps({"names": sorted_names}, indent=2) + "\n"

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=self._index_path.parent,
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(content)
            temp_file.flush()

        try:
            temp_path.replace(self._index_path)
        except BaseException:
            with contextlib.suppress(OSError):
                temp_path.unlink(missing_ok=True)
            raise

    def set(self, name: str, value: str) -> None:
        if not NAME_RE.match(name) or not (1 <= len(value) <= MAX_SECRET_LENGTH):
            raise ValidationFailure(
                f"Invalid secret name or value length for '{name}'",
                details={"name": name},
            )

        try:
            self._backend.set_password(self._service_name, name, value)
        except KeyringError as exc:
            raise VaultUnavailableError(
                f"Backend error setting secret '{name}'",
                details={"backend": type(self._backend).__name__},
            ) from exc

        if len(value) >= 8:
            self._redactor.register(value)

        with self._lock:
            names = self._read_index_names()
            names.add(name)
            self._write_index_names(names)

    def get(self, name: str) -> str:
        if not NAME_RE.match(name):
            raise ValidationFailure(f"Invalid secret name '{name}'", details={"name": name})

        try:
            value = self._backend.get_password(self._service_name, name)
        except KeyringError as exc:
            raise VaultUnavailableError(
                f"Backend error getting secret '{name}'",
                details={"backend": type(self._backend).__name__},
            ) from exc

        if value is None:
            raise SecretNotFoundError(f"Secret '{name}' not found", details={"name": name})

        return value

    def delete(self, name: str) -> None:
        if not NAME_RE.match(name):
            raise ValidationFailure(f"Invalid secret name '{name}'", details={"name": name})

        current_val: str | None = None
        try:
            current_val = self._backend.get_password(self._service_name, name)
        except KeyringError:
            current_val = None

        try:
            self._backend.delete_password(self._service_name, name)
        except PasswordDeleteError as exc:
            raise SecretNotFoundError(f"Secret '{name}' not found", details={"name": name}) from exc
        except KeyringError as exc:
            raise VaultUnavailableError(
                f"Backend error deleting secret '{name}'",
                details={"backend": type(self._backend).__name__},
            ) from exc

        if current_val is not None and len(current_val) >= 8:
            self._redactor.unregister(current_val)

        with self._lock:
            names = self._read_index_names()
            names.discard(name)
            self._write_index_names(names)

    def list_names(self) -> list[str]:
        with self._lock:
            return sorted(self._read_index_names())

    def has(self, name: str) -> bool:
        if not NAME_RE.match(name):
            return False
        with self._lock:
            return name in self._read_index_names()

    def masked(self, name: str) -> str:
        if not NAME_RE.match(name):
            raise ValidationFailure(f"Invalid secret name '{name}'", details={"name": name})
        if not self.has(name):
            raise SecretNotFoundError(f"Secret '{name}' not found", details={"name": name})
        return mask_secret(name)
