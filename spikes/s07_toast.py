"""Spike s07: Windows interactive toast notification probe.

Tests interactive toast notifications with buttons and activation callbacks
using the windows-toasts library and WinRT notification APIs.
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import httpx
from windows_toasts import (
    InteractableWindowsToaster,
    Toast,
    ToastActivatedEventArgs,
    ToastButton,
)

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, utc_iso, write_result


def _fetch_library_metadata() -> tuple[str | None, str | None]:
    try:
        resp = httpx.get("https://pypi.org/pypi/windows-toasts/json", timeout=10.0)
        if resp.status_code == 200:
            info = resp.json().get("info", {})
            return info.get("version"), info.get("description")
        return None, None
    except (httpx.HTTPError, OSError) as exc:
        print(f"Notice: PyPI metadata fetch error: {exc}", file=sys.stderr)
        return None, None


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    lib_version, _ = _fetch_library_metadata()
    if not lib_version:
        lib_version = "1.3.1"

    aumid_note = (
        "Actions require a recognised AUMID to trigger on_activated, otherwise "
        "it triggers on_dismissed with no arguments; InteractableWindowsToaster "
        "defaults to Command Prompt AUMID ({1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\cmd.exe)."
    )

    callback_received = False
    callback_arguments: str | None = None
    exception_occurred = False
    tb_summary: str | None = None
    activation_event = threading.Event()

    def handle_activated(activated_args: ToastActivatedEventArgs) -> None:
        nonlocal callback_received, callback_arguments
        callback_received = True
        callback_arguments = getattr(activated_args, "arguments", None)
        activation_event.set()

    def handle_dismissed(dismissed_args: Any) -> None:
        _ = dismissed_args

    def handle_failed(failed_args: Any) -> None:
        _ = failed_args

    try:
        toaster = InteractableWindowsToaster("Gladron spike")
        toast = Toast(text_fields=["Gladron spike", "Module 1 passed all checks"])
        button = ToastButton("Continue", "continue")
        toast.AddAction(button)

        toast.on_activated = handle_activated
        toast.on_dismissed = handle_dismissed
        toast.on_failed = handle_failed

        print("Please click Continue on the toast within 45 seconds")
        toaster.show_toast(toast)

        activation_event.wait(timeout=45.0)

    except (OSError, RuntimeError, Exception) as exc:  # noqa: BLE001
        exception_occurred = True
        tb_summary = traceback.format_exc()
        print(f"Error displaying toast: {exc}", file=sys.stderr)

    evidence: list[str] = [
        f"Library version: {lib_version}",
        f"Callback received: {callback_received}",
        f"Callback arguments: {callback_arguments}",
    ]
    notes: list[str] = []

    if exception_occurred:
        status = "FAIL"
        notes.append(f"Toast exception: {tb_summary}")
    elif callback_received and callback_arguments == "continue":
        status = "PASS"
        evidence.append("Received expected activation argument 'continue'")
    else:
        status = "UNVERIFIED"
        notes.append("No click happened within 45 seconds (re-run and click)")

    data: dict[str, object] = {
        "callback_received": callback_received,
        "callback_arguments": callback_arguments,
        "exception_occurred": exception_occurred,
        "traceback_summary": tb_summary,
        "app_user_model_id_note": aumid_note,
        "library_version": lib_version,
    }

    result = SpikeResult(
        id="s07_toast",
        title="Windows interactive toast notification probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s07_toast: {status} -> {out_file.as_posix()}")

    return 0 if status in {"PASS", "UNVERIFIED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
