"""Spike s09: Windows Job Object process tree termination probe.

Tests:
1. Scenario 1: TerminateJobObject on a job kills both child and grandchild.
2. Scenario 2: CloseHandle with KILL_ON_JOB_CLOSE kills both child and grandchild.
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, kill_tree, run_cmd, utc_iso, write_result

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong), ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong), ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong), ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]

kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateJobObject.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

CHILD_SCRIPT: str = (
    "import subprocess, sys, time\n"
    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
    "print(gc.pid, flush=True)\n"
    "time.sleep(600)\n"
)


def create_job() -> int:
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        err = ctypes.get_last_error()
        raise OSError(err, f"CreateJobObjectW failed: winerror={err}")
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    success = kernel32.SetInformationJobObject(
        handle,
        JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not success:
        err = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise OSError(err, f"SetInformationJobObject failed: winerror={err}")
    return int(handle)


def assign_pid(job: int, pid: int) -> None:
    h_proc = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    if not h_proc:
        err = ctypes.get_last_error()
        raise OSError(err, f"OpenProcess failed for pid {pid}: winerror={err}")
    try:
        success = kernel32.AssignProcessToJobObject(job, h_proc)
        if not success:
            err = ctypes.get_last_error()
            raise OSError(err, f"AssignProcessToJobObject failed for pid {pid}: winerror={err}")
    finally:
        kernel32.CloseHandle(h_proc)


def terminate_job(job: int) -> None:
    success = kernel32.TerminateJobObject(job, 1)
    if not success:
        err = ctypes.get_last_error()
        raise OSError(err, f"TerminateJobObject failed: winerror={err}")


def close_handle(handle: int) -> None:
    success = kernel32.CloseHandle(handle)
    if not success:
        err = ctypes.get_last_error()
        raise OSError(err, f"CloseHandle failed: winerror={err}")


def pid_alive(pid: int) -> bool:
    res = run_cmd(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout_s=10)
    return f'"{pid}"' in res.stdout


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    spawned_pids: list[int] = []

    s1_pass = False
    s2_pass = False

    race_ms1: float = 0.0
    race_ms2: float = 0.0

    child1_pid: int = 0
    gc1_pid: int = 0
    child1_dead = False
    gc1_dead = False

    child2_pid: int = 0
    gc2_pid: int = 0
    child2_dead = False
    gc2_dead = False

    job1: int | None = None
    job2: int | None = None

    try:
        # Scenario 1: TerminateJobObject
        job1 = create_job()
        t0 = time.perf_counter()
        proc1 = subprocess.Popen(
            [sys.executable, "-c", CHILD_SCRIPT],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        child1_pid = proc1.pid
        spawned_pids.append(child1_pid)
        assign_pid(job1, child1_pid)
        race_ms1 = round((time.perf_counter() - t0) * 1000, 3)

        assert proc1.stdout is not None
        gc1_pid_str = proc1.stdout.readline().strip()
        gc1_pid = int(gc1_pid_str)
        spawned_pids.append(gc1_pid)

        time.sleep(1.0)
        terminate_job(job1)
        time.sleep(2.0)

        child1_dead = not pid_alive(child1_pid)
        gc1_dead = not pid_alive(gc1_pid)
        s1_pass = child1_dead and gc1_dead

        close_handle(job1)
        job1 = None

        # Scenario 2: CloseHandle with KILL_ON_JOB_CLOSE
        job2 = create_job()
        t0 = time.perf_counter()
        proc2 = subprocess.Popen(
            [sys.executable, "-c", CHILD_SCRIPT],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        child2_pid = proc2.pid
        spawned_pids.append(child2_pid)
        assign_pid(job2, child2_pid)
        race_ms2 = round((time.perf_counter() - t0) * 1000, 3)

        assert proc2.stdout is not None
        gc2_pid_str = proc2.stdout.readline().strip()
        gc2_pid = int(gc2_pid_str)
        spawned_pids.append(gc2_pid)

        time.sleep(1.0)
        close_handle(job2)
        job2 = None
        time.sleep(2.0)

        child2_dead = not pid_alive(child2_pid)
        gc2_dead = not pid_alive(gc2_pid)
        s2_pass = child2_dead and gc2_dead

    finally:
        # Close any lingering job handles
        if job1 is not None:
            try:
                close_handle(job1)
            except OSError as exc:
                print(f"Notice: closing job1 handle failed: {exc}", file=sys.stderr)
        if job2 is not None:
            try:
                close_handle(job2)
            except OSError as exc:
                print(f"Notice: closing job2 handle failed: {exc}", file=sys.stderr)

        # Clean up any leftover processes by PID
        for p in spawned_pids:
            try:
                if p > 0 and pid_alive(p):
                    kill_tree(p)
            except Exception as exc:  # noqa: BLE001
                print(f"Notice: cleanup leftover PID {p} failed: {exc}", file=sys.stderr)

    status = "PASS" if (s1_pass and s2_pass) else "FAIL"

    evidence: list[str] = [
        f"Scenario 1 (TerminateJobObject): child_pid={child1_pid} dead={child1_dead}, gc_pid={gc1_pid} dead={gc1_dead}, race_window={race_ms1}ms",
        f"Scenario 2 (CloseHandle): child_pid={child2_pid} dead={child2_dead}, gc_pid={gc2_pid} dead={gc2_dead}, race_window={race_ms2}ms",
    ]

    notes: list[str] = []
    if not s1_pass:
        notes.append("Scenario 1 failed to kill both child and grandchild.")
    if not s2_pass:
        notes.append("Scenario 2 failed to kill both child and grandchild.")

    data: dict[str, object] = {
        "scenario1_terminate": {
            "child_pid": child1_pid,
            "grandchild_pid": gc1_pid,
            "race_window_ms": race_ms1,
            "child_dead": child1_dead,
            "grandchild_dead": gc1_dead,
            "passed": s1_pass,
        },
        "scenario2_close_handle": {
            "child_pid": child2_pid,
            "grandchild_pid": gc2_pid,
            "race_window_ms": race_ms2,
            "child_dead": child2_dead,
            "grandchild_dead": gc2_dead,
            "passed": s2_pass,
        },
        "race_note": (
            "Grandchildren spawned before assignment escape the job; "
            "the real implementation must assign immediately and use CREATE_NEW_PROCESS_GROUP; "
            "suggest CREATE_SUSPENDED as a UNVERIFIED improvement."
        ),
    }

    result = SpikeResult(
        id="s09_jobobject",
        title="Windows Job Object process tree termination probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s09_jobobject: {status} -> {out_file.as_posix()} (s1_pass={s1_pass}, s2_pass={s2_pass})")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
