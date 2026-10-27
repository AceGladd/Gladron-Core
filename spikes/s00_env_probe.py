"""Environment probe spike (s00_env_probe).

Probes the host OS, Python runtime, developer tools, disk space, and proxy environment.
"""

from __future__ import annotations

import os
import platform
import shutil
import sys
import time
from pathlib import Path

# Ensure workspace root is in sys.path for direct script execution
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, run_cmd, utc_iso, which, write_result

TOOL_SPECS: list[tuple[str, str]] = [
    ("python", "python"),
    ("py", "py"),
    ("node", "node"),
    ("npm", "npm"),
    ("git", "git"),
    ("uv", "uv"),
    ("curl", "curl"),
    ("openssl", "openssl"),
    ("semgrep", "semgrep"),
    ("gitleaks", "gitleaks"),
    ("osv-scanner", "osv-scanner"),
    ("pip-audit", "pip-audit"),
    ("agy", "agy"),
    ("antigravity", "antigravity"),
    ("ollama", "ollama"),
    ("claude", "claude"),
    ("gemini", "gemini"),
    ("docker", "docker"),
    ("wsl", "wsl"),
    ("edge", "msedge.exe"),
    ("chrome", "chrome"),
]

OPTIONAL_TOOLS: list[str] = ["agy", "semgrep", "gitleaks", "osv-scanner", "uv", "node"]


def _get_long_paths_enabled() -> int | None:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem"
        ) as key:
            val, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
            return int(val)
    except (OSError, ImportError, ValueError):
        return None


def _find_tool_path(tool_name: str, binary_name: str, git_path: str | None) -> str | None:
    found = which(binary_name)
    if not found and tool_name == "edge":
        found = which("msedge") or which("edge")
    if not found and tool_name == "openssl" and git_path:
        candidate = Path(git_path).resolve().parents[1] / "usr" / "bin" / "openssl.exe"
        if candidate.is_file():
            found = str(candidate)
    return found


def _probe_tools() -> dict[str, dict[str, object]]:
    tools: dict[str, dict[str, object]] = {}
    git_path = which("git")

    for tool_name, binary_name in TOOL_SPECS:
        path = _find_tool_path(tool_name, binary_name, git_path)
        if tool_name == "git" and path:
            git_path = path

        version: str | None = None
        if path:
            cmd_out = run_cmd([path, "--version"], timeout_s=15.0)
            raw = (cmd_out.stdout or cmd_out.stderr).replace("\x00", "").strip()
            if raw:
                version = raw.splitlines()[0].strip()

        tool_info: dict[str, object] = {
            "path": path,
            "version": version,
        }

        if tool_name == "git":
            user_name_configured = False
            user_email_configured = False
            if path:
                r_name = run_cmd([path, "config", "--global", "user.name"], timeout_s=15.0)
                user_name_configured = r_name.returncode == 0 and bool(r_name.stdout.strip())
                r_email = run_cmd([path, "config", "--global", "user.email"], timeout_s=15.0)
                user_email_configured = r_email.returncode == 0 and bool(r_email.stdout.strip())

            tool_info["user.name"] = {"configured": user_name_configured}
            tool_info["user.email"] = {"configured": user_email_configured}
            tool_info["configured"] = {
                "user.name": user_name_configured,
                "user.email": user_email_configured,
            }
            tool_info["user_name_configured"] = user_name_configured
            tool_info["user_email_configured"] = user_email_configured

        tools[tool_name] = tool_info

    return tools


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    windows_build = getattr(sys.getwindowsversion(), "build", 0)
    long_paths = _get_long_paths_enabled()
    python_ge_3_11 = sys.version_info >= (3, 11)

    tools = _probe_tools()

    git_info = tools.get("git", {})
    git_exists = bool(git_info.get("path"))

    status = "PASS" if python_ge_3_11 and git_exists else "FAIL"

    notes: list[str] = []
    for opt_tool in OPTIONAL_TOOLS:
        if not tools.get(opt_tool, {}).get("path"):
            notes.append(f"Optional tool missing: {opt_tool}")

    evidence: list[str] = [
        f"Python: {sys.version.split()[0]} (>= 3.11: {python_ge_3_11})",
        f"Git path: {git_info.get('path')}",
    ]

    disk_free_gb = round(shutil.disk_usage(Path.cwd()).free / (1024**3), 2)
    proxy_vars = sorted(
        k
        for k in os.environ
        if k.upper().startswith(("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"))
    )

    data: dict[str, object] = {
        "windows": {
            "platform": platform.platform(),
            "build": windows_build,
            "LongPathsEnabled": long_paths,
        },
        "python": {
            "version": sys.version,
            "executable": sys.executable,
            "version_ge_3_11": python_ge_3_11,
        },
        "tools": tools,
        "disk": disk_free_gb,
        "proxy_env": proxy_vars,
    }

    duration = round(time.perf_counter() - start_time, 3)
    result = SpikeResult(
        id="s00_env_probe",
        title="Host environment probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=duration,
    )

    out_file = write_result(result)
    print(f"s00_env_probe: {status} -> {out_file.as_posix()}")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
