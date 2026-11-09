"""Windows API abstractions and JobObject process management choke point."""

from __future__ import annotations

import contextlib
import ctypes
import re
import sys
from typing import Final, Protocol, cast

from app.core.errors import ExecError


def is_windows() -> bool:
    return sys.platform == "win32"


_MUTEX_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^(Local|Global)\\[A-Za-z0-9_.-]{1,100}$"
)


class _Kernel32(Protocol):
    def CreateJobObjectW(self, lpJobAttributes: object, lpName: object) -> int: ...
    def SetInformationJobObject(
        self,
        hJob: int,
        JobObjectInformationClass: int,
        lpJobObjectInformation: object,
        cbJobObjectInformationLength: int,
    ) -> int: ...
    def OpenProcess(self, dwDesiredAccess: int, bInheritHandle: int, dwProcessId: int) -> int: ...
    def AssignProcessToJobObject(self, hJob: int, hProcess: int) -> int: ...
    def TerminateJobObject(self, hJob: int, uExitCode: int) -> int: ...
    def CloseHandle(self, hObject: int) -> int: ...
    def GetTickCount(self) -> int: ...
    def CreateMutexW(
        self, lpMutexAttributes: object, bInitialOwner: int | bool, lpName: str | None
    ) -> int: ...
    def ReleaseMutex(self, hMutex: int) -> int: ...


class _User32(Protocol):
    def GetLastInputInfo(self, plii: object) -> int: ...


JobObjectExtendedLimitInformation: Final[int] = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Final[int] = 0x00002000
PROCESS_SET_QUOTA: Final[int] = 0x0100
PROCESS_TERMINATE: Final[int] = 0x0001

if sys.platform == "win32":
    import ctypes.wintypes as wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("dwTime", wintypes.DWORD),
        ]


_KERNEL32_CACHE: ctypes.WinDLL | None = None
_USER32_CACHE: ctypes.WinDLL | None = None


def _kernel32() -> ctypes.WinDLL:
    if not is_windows():
        raise ExecError("kernel32 requires Windows")
    global _KERNEL32_CACHE
    if _KERNEL32_CACHE is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        dll.CreateJobObjectW.restype = wintypes.HANDLE
        dll.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        dll.SetInformationJobObject.restype = wintypes.BOOL
        dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        dll.OpenProcess.restype = wintypes.HANDLE
        dll.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        dll.AssignProcessToJobObject.restype = wintypes.BOOL
        dll.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        dll.TerminateJobObject.restype = wintypes.BOOL
        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL
        dll.GetTickCount.argtypes = []
        dll.GetTickCount.restype = wintypes.DWORD
        dll.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        dll.CreateMutexW.restype = wintypes.HANDLE
        dll.ReleaseMutex.argtypes = [wintypes.HANDLE]
        dll.ReleaseMutex.restype = wintypes.BOOL
        _KERNEL32_CACHE = dll
    return _KERNEL32_CACHE


def _user32() -> ctypes.WinDLL:
    if not is_windows():
        raise ExecError("user32 requires Windows")
    global _USER32_CACHE
    if _USER32_CACHE is None:
        dll = ctypes.WinDLL("user32", use_last_error=True)
        dll.GetLastInputInfo.argtypes = [wintypes.LPVOID]
        dll.GetLastInputInfo.restype = wintypes.BOOL
        _USER32_CACHE = dll
    return _USER32_CACHE


class JobObject:
    def __init__(self, *, kill_on_close: bool = True) -> None:
        self._handle: int = 0
        self._closed: bool = True

        if not is_windows():
            raise ExecError("Job objects require Windows")

        k32 = cast(_Kernel32, _kernel32())
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            err = ctypes.get_last_error()
            raise ExecError(
                f"CreateJobObjectW failed: winerror={err}",
                details={"api": "CreateJobObjectW", "winerror": err},
            )

        self._handle = handle
        self._closed = False

        if kill_on_close:
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            success = k32.SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not success:
                err = ctypes.get_last_error()
                k32.CloseHandle(handle)
                self._closed = True
                raise ExecError(
                    f"SetInformationJobObject failed: winerror={err}",
                    details={"api": "SetInformationJobObject", "winerror": err},
                )

    @property
    def closed(self) -> bool:
        return self._closed

    def assign_pid(self, pid: int) -> None:
        if self._closed:
            raise ExecError("Cannot assign process to closed JobObject")

        k32 = cast(_Kernel32, _kernel32())
        h_proc = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, pid)
        if not h_proc:
            err = ctypes.get_last_error()
            raise ExecError(
                f"OpenProcess failed for pid {pid}: winerror={err}",
                details={"api": "OpenProcess", "winerror": err},
            )

        try:
            success = k32.AssignProcessToJobObject(self._handle, h_proc)
            if not success:
                err = ctypes.get_last_error()
                raise ExecError(
                    f"AssignProcessToJobObject failed for pid {pid}: winerror={err}",
                    details={"api": "AssignProcessToJobObject", "winerror": err},
                )
        finally:
            k32.CloseHandle(h_proc)

    def terminate(self, exit_code: int = 1) -> None:
        if self._closed:
            raise ExecError("Cannot terminate closed JobObject")

        k32 = cast(_Kernel32, _kernel32())
        success = k32.TerminateJobObject(self._handle, exit_code)
        if not success:
            err = ctypes.get_last_error()
            raise ExecError(
                f"TerminateJobObject failed: winerror={err}",
                details={"api": "TerminateJobObject", "winerror": err},
            )

    def close(self) -> None:
        if self._closed or not self._handle:
            return
        self._closed = True
        k32 = cast(_Kernel32, _kernel32())
        success = k32.CloseHandle(self._handle)
        if not success:
            err = ctypes.get_last_error()
            raise ExecError(
                f"CloseHandle failed: winerror={err}",
                details={"api": "CloseHandle", "winerror": err},
            )

    def __enter__(self) -> JobObject:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(ExecError):
            self.close()


def get_idle_seconds() -> float:
    if not is_windows():
        raise ExecError("get_idle_seconds requires Windows")

    k32 = cast(_Kernel32, _kernel32())
    u32 = cast(_User32, _user32())
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    success = u32.GetLastInputInfo(ctypes.byref(lii))
    if not success:
        err = ctypes.get_last_error()
        raise ExecError(
            f"GetLastInputInfo failed: winerror={err}",
            details={"api": "GetLastInputInfo", "winerror": err},
        )
    tick = int(k32.GetTickCount())
    dw_time = int(lii.dwTime)
    idle_ms = (tick - dw_time) & 0xFFFFFFFF
    return float(idle_ms) / 1000.0


class NamedMutex:
    """Windows named mutex for single-instance application locking."""

    def __init__(self, name: str) -> None:
        if not _MUTEX_NAME_RE.match(name):
            raise ValueError(f"Invalid mutex name: {name!r}")
        if not is_windows():
            raise OSError("named mutex requires Windows")
        self._name: str = name
        self._handle: int = 0
        self._acquired: bool = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> bool:
        if not is_windows():
            raise OSError("named mutex requires Windows")
        if self._acquired:
            return True
        k32 = cast(_Kernel32, _kernel32())
        raw_handle = k32.CreateMutexW(None, True, self._name)
        handle = int(raw_handle or 0)
        if not handle:
            err = ctypes.get_last_error()
            raise OSError(f"CreateMutexW failed: winerror={err}")
        err = ctypes.get_last_error()
        if err == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        self._handle = handle
        self._acquired = True
        return True

    def release(self) -> None:
        if not self._acquired or not self._handle:
            return
        handle = self._handle
        self._handle = 0
        self._acquired = False
        if is_windows():
            k32 = cast(_Kernel32, _kernel32())
            with contextlib.suppress(Exception):
                k32.ReleaseMutex(handle)
            with contextlib.suppress(Exception):
                k32.CloseHandle(handle)

    def __enter__(self) -> NamedMutex:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        self.release()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.release()

