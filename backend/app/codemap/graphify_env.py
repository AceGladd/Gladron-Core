"""Hardened runtime environment and provenance verification for Graphify."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from app.core.errors import SecurityError

GRAPHIFY_PACKAGE: Final[str] = "graphifyy"
OFFICIAL_REPO_MARKER: Final[str] = "github.com/Graphify-Labs/graphify"

HARDENED_ENV: Final[Mapping[str, str]] = {
    "GRAPHIFY_BACKEND": "none",
    "GRAPHIFY_QUERY_LOG_DISABLE": "1",
    "PYTHONUTF8": "1",
    "NO_COLOR": "1",
}


def normalize_package_name(name: str) -> str:
    """PEP 503 normalization for python package names."""
    return re.sub(r"[-_.]+", "-", name).lower()


def assert_official_package(name: str) -> None:
    """Verify that the package name strictly normalizes to official 'graphifyy'."""
    normalized = normalize_package_name(name)
    if normalized != "graphifyy":
        raise SecurityError(
            "refusing non-official graphify package",
            details={"name": name, "normalized": normalized},
        )


def hardened_env(
    sandbox_home: Path,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct an isolated execution environment inside a sandbox directory.

    Guarantees no outbound network proxies, no secret environment variables,
    and redirects user directories into the provided sandbox home.
    """
    sandbox_home.mkdir(parents=True, exist_ok=True)
    appdata_dir = sandbox_home / "AppData"
    localappdata_dir = sandbox_home / "LocalAppData"
    appdata_dir.mkdir(parents=True, exist_ok=True)
    localappdata_dir.mkdir(parents=True, exist_ok=True)

    env: dict[str, str] = {
        **HARDENED_ENV,
        "HOME": str(sandbox_home),
        "USERPROFILE": str(sandbox_home),
        "APPDATA": str(appdata_dir),
        "LOCALAPPDATA": str(localappdata_dir),
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
    }
    if "FAKE_GRAPHIFY_MODE" in os.environ:
        env["FAKE_GRAPHIFY_MODE"] = os.environ["FAKE_GRAPHIFY_MODE"]
    if extra:
        env.update(extra)

    for k in env:
        upper = k.upper()
        if upper.endswith(("_API_KEY", "_TOKEN", "_SECRET")):
            raise SecurityError(
                f"forbidden environment variable in hardened env: {k}",
                details={"variable": k},
            )

    return env
