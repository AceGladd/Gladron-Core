"""DevSecOps tool detection and health status."""

from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from app.pipeline.gates.base import Runner
    from app.techintel.tech_lock import TechLock

_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"\d+(\.\d+)+")


@dataclass(frozen=True, slots=True)
class ToolStatus:
    """Detection status of an external security scanner or CLI tool."""

    name: str
    path: str | None
    version: str | None
    available: bool
    expected_version: str | None
    version_matches_lock: bool | None


def detect_tool(
    name: str,
    *,
    runner: Runner,
    version_args: Sequence[str] = ("--version",),
    lock: TechLock | None = None,
    lock_id: str | None = None,
    which: Callable[[str], str | None] | None = None,
) -> ToolStatus:
    """Detect presence, executable path, and version of a CLI tool.

    Locates the tool via shutil.which (or custom which callable); version is extracted from the
    first line of version command output matching `\\d+(\\.\\d+)+`. Compares with
    lock.pinned_version(lock_id or name); a mismatch is recorded, not fatal.
    """
    which_fn = which if which is not None else shutil.which
    tool_path = which_fn(name)
    expected = lock.pinned_version(lock_id or name) if lock is not None else None

    if tool_path is None:
        return ToolStatus(
            name=name,
            path=None,
            version=None,
            available=False,
            expected_version=expected,
            version_matches_lock=None,
        )

    try:
        res = runner([tool_path, *version_args])
        output_lines = res.stdout.splitlines() or res.stderr.splitlines()
        first_line = output_lines[0] if output_lines else ""
        m = _VERSION_RE.search(first_line)
        version = m.group(0) if m else None
        available = bool(res.returncode == 0 and not res.timed_out)
    except Exception:
        version = None
        available = False

    matches = (version == expected) if (version is not None and expected is not None) else None

    return ToolStatus(
        name=name,
        path=tool_path,
        version=version,
        available=available,
        expected_version=expected,
        version_matches_lock=matches,
    )


def _detect_pip_audit(
    runner: Runner,
    lock: TechLock | None,
    which: Callable[[str], str | None] | None = None,
) -> ToolStatus:
    """Detect pip-audit either as an executable or via `python -m pip_audit`."""
    status = detect_tool("pip-audit", runner=runner, lock=lock, lock_id="pip-audit", which=which)
    if status.available:
        return status

    py_exe = sys.executable or "python"
    which_fn = which if which is not None else shutil.which
    py_path = which_fn(py_exe) or py_exe
    expected = lock.pinned_version("pip-audit") if lock is not None else None

    try:
        res = runner([py_path, "-m", "pip_audit", "--version"])
        output_lines = res.stdout.splitlines() or res.stderr.splitlines()
        first_line = output_lines[0] if output_lines else ""
        m = _VERSION_RE.search(first_line)
        version = m.group(0) if m else None
        available = bool(res.returncode == 0 and not res.timed_out and version is not None)
    except Exception:
        version = None
        available = False

    if available:
        matches = (version == expected) if (version is not None and expected is not None) else None
        return ToolStatus(
            name="pip-audit",
            path=f"{py_path} -m pip_audit",
            version=version,
            available=True,
            expected_version=expected,
            version_matches_lock=matches,
        )

    return status


def _detect_gitleaks(
    runner: Runner,
    lock: TechLock | None,
    which: Callable[[str], str | None] | None = None,
) -> ToolStatus:
    """Detect gitleaks attempting `version` subcommand first, then `--version`."""
    status = detect_tool(
        "gitleaks",
        runner=runner,
        version_args=("version",),
        lock=lock,
        lock_id="gitleaks",
        which=which,
    )
    if status.available:
        return status
    return detect_tool(
        "gitleaks",
        runner=runner,
        version_args=("--version",),
        lock=lock,
        lock_id="gitleaks",
        which=which,
    )


def detect_all(
    runner: Runner,
    lock: TechLock | None = None,
    *,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, ToolStatus]:
    """Detect status of all standard DevSecOps scanning tools."""
    results: dict[str, ToolStatus] = {}
    results["semgrep"] = detect_tool("semgrep", runner=runner, lock=lock, which=which)
    results["gitleaks"] = _detect_gitleaks(runner, lock, which=which)
    results["osv-scanner"] = detect_tool("osv-scanner", runner=runner, lock=lock, which=which)
    results["pip-audit"] = _detect_pip_audit(runner, lock, which=which)
    results["npm"] = detect_tool("npm", runner=runner, lock=lock, which=which)
    return results


def degraded_message(tool: str, hint: str) -> str:
    """Format standard degraded message instructing how to install missing tools."""
    return f"{tool} not available: {hint}. Install it from the tech lock version (see docs/RUNBOOK.md)."
