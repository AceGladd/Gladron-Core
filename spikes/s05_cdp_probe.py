"""Spike s05: CDP (Chrome DevTools Protocol) probe for Antigravity.

Checks whether TCP 127.0.0.1:9222 accepts connections.
If open: gathers browser version and target pages from /json/version and /json.
If closed: records UNVERIFIED with instructions to launch Antigravity with --remote-debugging-port=9222.
Provides --launch [--yes] to find and launch Antigravity detached with CDP enabled.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, mask_secrets, utc_iso, write_result


def check_port_open(host: str = "127.0.0.1", port: int = 9222, timeout_s: float = 2.0) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout_s)
    try:
        s.connect((host, port))
        return True
    except (OSError, TimeoutError):
        return False
    finally:
        s.close()


def find_antigravity_executable() -> Path | None:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if not local_app_data:
        return None
    programs_dir = Path(local_app_data) / "Programs"
    if not programs_dir.is_dir():
        return None

    # Search for an executable containing 'antigravity' (case-insensitive), excluding uninstallers
    for root, _, files in os.walk(programs_dir):
        for f in files:
            lower = f.lower()
            if "antigravity" in lower and lower.endswith(".exe") and "uninstall" not in lower:
                return Path(root) / f
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="CDP probe for Antigravity")
    parser.add_argument(
        "--launch",
        action="store_true",
        help="Search for Antigravity executable and print launch command",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm launch without interactive prompt",
    )
    args = parser.parse_args()

    started_at = utc_iso()
    start_time = time.perf_counter()

    exe_path = find_antigravity_executable()

    if args.launch:
        if not exe_path:
            print("Antigravity executable not found in %LOCALAPPDATA%\\Programs")
            return 1
        launch_cmd = [str(exe_path), "--remote-debugging-port=9222"]
        print(f"Found Antigravity executable: {exe_path}")
        print(f"Launch command: {' '.join(launch_cmd)}")
        if args.yes:
            # Launch detached, never kill existing
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            subprocess.Popen(launch_cmd, creationflags=creationflags, close_fds=True)
            print("Antigravity launched detached.")
        else:
            print("Pass --yes to actually launch Antigravity.")
        return 0

    # 1. Check TCP 127.0.0.1:9222
    is_open = check_port_open(host="127.0.0.1", port=9222, timeout_s=2.0)
    browser_version: str | None = None
    targets_data: list[dict[str, str]] = []
    status: str
    evidence: list[str] = []
    notes: list[str] = []

    if is_open:
        try:
            client = httpx.Client(timeout=5.0)
            v_res = client.get("http://127.0.0.1:9222/json/version")
            if v_res.status_code == 200:
                v_json = v_res.json()
                browser_version = v_json.get("Browser")
                evidence.append(f"Browser version: {browser_version}")

            t_res = client.get("http://127.0.0.1:9222/json")
            if t_res.status_code == 200:
                t_json = t_res.json()
                if isinstance(t_json, list):
                    for t in t_json:
                        if isinstance(t, dict):
                            targets_data.append({
                                "type": str(t.get("type", "")),
                                "title": mask_secrets(str(t.get("title", ""))),
                                "url": mask_secrets(str(t.get("url", ""))),
                            })
                evidence.append(f"Discovered {len(targets_data)} CDP targets")

            status = "PASS"
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            status = "FAIL"
            notes.append(f"CDP endpoint error: {exc}")
    else:
        status = "UNVERIFIED"
        notes.append(
            "Close Antigravity completely, start it with --remote-debugging-port=9222, then re-run this script"
        )
        if exe_path:
            notes.append(f"Found installed Antigravity at: {exe_path}")

    data: dict[str, object] = {
        "port_9222_open": is_open,
        "browser_version": browser_version,
        "targets": targets_data,
        "antigravity_executable": str(exe_path) if exe_path else None,
    }

    result = SpikeResult(
        id="s05_cdp_probe",
        title="Antigravity CDP (Chrome DevTools Protocol) probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s05_cdp_probe: {status} -> {out_file.as_posix()}")

    return 0 if status in {"PASS", "UNVERIFIED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
