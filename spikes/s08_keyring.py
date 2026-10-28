"""Spike s08: Windows Credential Vault keyring probe.

Tests:
1. Active keyring backend verification (WinVaultKeyring).
2. Credential size limits across [16, 512, 1024, 2048, 2560, 4096] characters.
3. Plain-text leak detection in repository and AppData.
4. Clean deletion verification.
"""

from __future__ import annotations

import os
import secrets
import string
import sys
import time
from pathlib import Path

import keyring

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, utc_iso, write_result

TEST_SIZES: tuple[int, ...] = (16, 512, 1024, 2048, 2560, 4096)
ALPHABET: str = string.ascii_letters + string.digits
SERVICE_NAME: str = "gladron_core_spike"
USERNAME: str = "probe"

INSECURE_BACKEND_SUBSTRINGS: tuple[str, ...] = (
    "fail",
    "null",
    "chainer",
    "plaintext",
    "keyrings.alt",
)


def _generate_random_secret(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    kr = keyring.get_keyring()
    backend_name = f"{type(kr).__module__}.{type(kr).__name__}"

    backend_lower = backend_name.lower()
    insecure_backend = any(sub in backend_lower for sub in INSECURE_BACKEND_SUBSTRINGS)

    size_results: dict[str, str] = {}
    max_ok_size: int = 0

    # Test credential sizes
    for size in TEST_SIZES:
        val = _generate_random_secret(size)
        try:
            keyring.set_password(SERVICE_NAME, USERNAME, val)
            retrieved = keyring.get_password(SERVICE_NAME, USERNAME)
            if retrieved == val:
                size_results[str(size)] = "ok"
                max_ok_size = max(max_ok_size, size)
            else:
                size_results[str(size)] = "ValueMismatch"
            keyring.delete_password(SERVICE_NAME, USERNAME)
        except Exception as exc:  # noqa: BLE001
            size_results[str(size)] = type(exc).__name__
            try:
                if keyring.get_password(SERVICE_NAME, USERNAME) is not None:
                    keyring.delete_password(SERVICE_NAME, USERNAME)
            except Exception as del_exc:  # noqa: BLE001
                print(f"Notice: cleanup on failure: {del_exc}", file=sys.stderr)

    # 3. Plain-text leak check
    leak_marker = _generate_random_secret(40)
    leak_found = False

    try:
        keyring.set_password(SERVICE_NAME, USERNAME, leak_marker)

        search_roots: list[Path] = [_ROOT]
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if localappdata:
            gladron_dir = Path(localappdata) / "Gladron"
            if gladron_dir.is_dir():
                search_roots.append(gladron_dir)

        skip_dirs = {
            ".git",
            ".venv-spikes",
            ".venv",
            "venv",
            "__pycache__",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
        }

        for s_root in search_roots:
            for current_root, dir_names, file_names in os.walk(s_root):
                dir_names[:] = [d for d in dir_names if d not in skip_dirs]
                for fname in file_names:
                    file_path = Path(current_root) / fname
                    try:
                        if file_path.is_file() and file_path.stat().st_size < 10_000_000:
                            content = file_path.read_text(encoding="utf-8", errors="replace")
                            if leak_marker in content:
                                leak_found = True
                                break
                    except OSError:
                        continue
                if leak_found:
                    break
            if leak_found:
                break
    finally:
        try:
            keyring.delete_password(SERVICE_NAME, USERNAME)
        except Exception as exc:  # noqa: BLE001
            print(f"Notice: leak check delete_password: {exc}", file=sys.stderr)

    # 4. Verify deletion
    deleted_check = keyring.get_password(SERVICE_NAME, USERNAME)
    deletion_verified = deleted_check is None

    # Status determination
    is_winvault = "WinVaultKeyring" in backend_name and not insecure_backend
    up_to_1024_pass = (
        size_results.get("16") == "ok"
        and size_results.get("512") == "ok"
        and size_results.get("1024") == "ok"
    )

    pass_all = is_winvault and up_to_1024_pass and (not leak_found) and deletion_verified
    status = "PASS" if pass_all else "FAIL"

    evidence: list[str] = [
        f"Backend: {backend_name}",
        f"Max OK size: {max_ok_size}",
        f"Sizes up to 1024 pass: {up_to_1024_pass}",
        f"Leak found: {leak_found}",
        f"Deletion verified: {deletion_verified}",
    ]
    notes: list[str] = []

    if insecure_backend:
        notes.append("insecure or unavailable backend")
    if not up_to_1024_pass:
        notes.append("vault size limit below required 1024 characters")
    if leak_found:
        notes.append("secret marker found in repository or local AppData plain-text files")

    data: dict[str, object] = {
        "backend": backend_name,
        "max_ok_size": max_ok_size,
        "size_results": size_results,
        "leak_found": leak_found,
        "deletion_verified": deletion_verified,
    }

    result = SpikeResult(
        id="s08_keyring",
        title="Windows Credential Vault keyring probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s08_keyring: {status} -> {out_file.as_posix()} (backend: {backend_name}, max_ok_size: {max_ok_size})")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
