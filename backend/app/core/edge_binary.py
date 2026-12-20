"""Thin Python control-plane wrapper for the compiled Rust `gladron-edge.exe` binary."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from app.core.errors import ExecError
from app.core.safe_exec import DEFAULT_ENV_ALLOWLIST, ExecResult, safe_run

EDGE_BINARY_NAME: Final[str] = "gladron-edge.exe" if os.name == "nt" else "gladron-edge"
DEFAULT_EDGE_TIMEOUT_S: Final[float] = 15.0

_EDGE_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    *DEFAULT_ENV_ALLOWLIST,
    "GLADRON_INTERNAL_AUDIT",
    "DEVBRAIN_HOOK_DISABLED",
    "GLADRON_HOOK_TRACE_ID",
)


def resolve_edge_binary(configured: Path | None = None) -> Path | None:
    """Locate `gladron-edge.exe` from an explicit path, `%LOCALAPPDATA%`, ProgramData, repo build, or PATH."""
    candidates: list[Path] = []
    if configured is not None:
        candidates.append(configured)

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(Path(local_app) / "Gladron" / "bin" / EDGE_BINARY_NAME)
    if os.name == "nt":
        candidates.append(Path(r"C:\ProgramData\Gladron\bin") / EDGE_BINARY_NAME)

    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(repo_root / "target" / "release" / EDGE_BINARY_NAME)
    candidates.append(repo_root / "target" / "debug" / EDGE_BINARY_NAME)

    for cand in candidates:
        if cand.is_file():
            return cand

    which_hit = shutil.which(EDGE_BINARY_NAME)
    return Path(which_hit) if which_hit else None


def _run_edge_json(
    args: Sequence[str],
    *,
    cwd: Path,
    binary: Path | None = None,
    stdin_text: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    timeout_s: float = DEFAULT_EDGE_TIMEOUT_S,
) -> dict[str, object]:
    exe = resolve_edge_binary(binary)
    if exe is None:
        raise ExecError(f"{EDGE_BINARY_NAME} not found on host.")
    res: ExecResult = safe_run(
        [str(exe), *args],
        cwd=cwd,
        timeout_s=timeout_s,
        env_allowlist=_EDGE_ENV_ALLOWLIST,
        extra_env=extra_env,
        stdin_text=stdin_text,
    )
    if res.timed_out:
        raise ExecError(f"{EDGE_BINARY_NAME} timed out after {timeout_s:.1f}s.")
    cleaned = res.stdout.strip()
    if not cleaned:
        raise ExecError(f"{EDGE_BINARY_NAME} returned empty output (rc={res.returncode}).")
    try:
        parsed: object = json.loads(cleaned)
    except ValueError as exc:
        raise ExecError(f"{EDGE_BINARY_NAME} returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ExecError(f"{EDGE_BINARY_NAME} JSON payload must be an object.")
    return parsed


def run_edge_doctor(
    repo_root: Path,
    *,
    binary: Path | None = None,
    timeout_s: float = DEFAULT_EDGE_TIMEOUT_S,
) -> dict[str, object]:
    """Run `gladron-edge doctor --repo-root <path> --fast` and return parsed JSON."""
    return _run_edge_json(
        ["doctor", "--repo-root", str(repo_root), "--fast"],
        cwd=repo_root,
        binary=binary,
        timeout_s=timeout_s,
    )


def run_edge_hook(
    *,
    client: str,
    event: str,
    repo_root: Path,
    payload: Mapping[str, object] | None = None,
    binary: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    timeout_s: float = DEFAULT_EDGE_TIMEOUT_S,
) -> ExecResult:
    """Invoke `gladron-edge hook --client <c> --event <e>` and return raw ExecResult."""
    exe = resolve_edge_binary(binary)
    if exe is None:
        raise ExecError(f"{EDGE_BINARY_NAME} not found on host.")
    stdin_text = json.dumps(dict(payload or {}))
    return safe_run(
        [str(exe), "hook", "--client", client, "--event", event, "--repo-root", str(repo_root)],
        cwd=repo_root,
        timeout_s=timeout_s,
        env_allowlist=_EDGE_ENV_ALLOWLIST,
        extra_env=extra_env,
        stdin_text=stdin_text,
    )


def run_edge_filter(
    *,
    cmd_label: str,
    raw_output: str,
    repo_root: Path,
    binary: Path | None = None,
    timeout_s: float = DEFAULT_EDGE_TIMEOUT_S,
) -> str:
    """Run `gladron-edge filter --cmd <label>` on stdin and return filtered/externalized stdout."""
    exe = resolve_edge_binary(binary)
    if exe is None:
        raise ExecError(f"{EDGE_BINARY_NAME} not found on host.")
    res = safe_run(
        [str(exe), "filter", "--cmd", cmd_label, "--repo-root", str(repo_root)],
        cwd=repo_root,
        timeout_s=timeout_s,
        env_allowlist=_EDGE_ENV_ALLOWLIST,
        stdin_text=raw_output,
    )
    if res.returncode != 0 or res.timed_out:
        raise ExecError(f"{EDGE_BINARY_NAME} filter failed (rc={res.returncode}).")
    return res.stdout


def run_edge_exclude(
    repo_root: Path,
    paths: Sequence[str],
    *,
    binary: Path | None = None,
    timeout_s: float = DEFAULT_EDGE_TIMEOUT_S,
) -> dict[str, object]:
    """Update `<git-common-dir>/info/exclude` managed block via `gladron-edge exclude`."""
    return _run_edge_json(
        ["exclude", "--repo-root", str(repo_root), "--paths-json", json.dumps(list(paths))],
        cwd=repo_root,
        binary=binary,
        timeout_s=timeout_s,
    )


def run_edge_junction(
    *,
    link: Path,
    target: Path,
    repo_root: Path | None = None,
    binary: Path | None = None,
    timeout_s: float = DEFAULT_EDGE_TIMEOUT_S,
) -> dict[str, object]:
    """Create an admin-free Windows NTFS directory junction via `gladron-edge junction`."""
    args = ["junction", "--link", str(link), "--target", str(target)]
    if repo_root is not None:
        args.extend(["--repo-root", str(repo_root)])
    return _run_edge_json(args, cwd=repo_root or target, binary=binary, timeout_s=timeout_s)


def run_edge_install(
    dest_dir: Path | None = None,
    *,
    binary: Path | None = None,
    timeout_s: float = DEFAULT_EDGE_TIMEOUT_S,
) -> dict[str, object]:
    """Copy `gladron-edge.exe` atomically to a space-free install directory."""
    args = ["install"]
    if dest_dir is not None:
        args.extend(["--dest", str(dest_dir)])
    return _run_edge_json(args, cwd=Path.cwd(), binary=binary, timeout_s=timeout_s)
