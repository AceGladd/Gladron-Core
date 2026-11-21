"""Windows API abstractions and JobObject process management choke point."""

from __future__ import annotations

import contextlib
import ctypes
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path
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
    def GetExitCodeProcess(self, hProcess: int, lpExitCode: object) -> int: ...
    def AssignProcessToJobObject(self, hJob: int, hProcess: int) -> int: ...
    def TerminateJobObject(self, hJob: int, uExitCode: int) -> int: ...
    def CloseHandle(self, hObject: int) -> int: ...
    def GetTickCount(self) -> int: ...
    def CreateMutexW(
        self, lpMutexAttributes: object, bInitialOwner: int | bool, lpName: str | None
    ) -> int: ...
    def OpenMutexW(
        self, dwDesiredAccess: int, bInheritHandle: int | bool, lpName: str | None
    ) -> int: ...
    def ReleaseMutex(self, hMutex: int) -> int: ...
    def SetThreadExecutionState(self, esFlags: int) -> int: ...


class _User32(Protocol):
    def GetLastInputInfo(self, plii: object) -> int: ...
    def EnumWindows(self, lpEnumFunc: object, lParam: int) -> int: ...
    def GetWindowTextW(self, hWnd: int, lpString: object, nMaxCount: int) -> int: ...
    def GetWindowTextLengthW(self, hWnd: int) -> int: ...
    def IsWindowVisible(self, hWnd: int) -> int: ...
    def LoadImageW(
        self,
        hInst: object,
        name: object,
        type_: int,
        cx: int,
        cy: int,
        fuLoad: int,
    ) -> int: ...
    def SendMessageW(self, hWnd: int, msg: int, wParam: object, lParam: object) -> int: ...
    def SetForegroundWindow(self, hWnd: int) -> int: ...


class _Dwmapi(Protocol):
    def DwmSetWindowAttribute(
        self, hwnd: int, attribute: int, pvAttribute: object, cbAttribute: int
    ) -> int: ...


JobObjectExtendedLimitInformation: Final[int] = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Final[int] = 0x00002000
PROCESS_SET_QUOTA: Final[int] = 0x0100
PROCESS_TERMINATE: Final[int] = 0x0001

DWMWA_USE_IMMERSIVE_DARK_MODE: Final[int] = 20
DWMWA_CAPTION_COLOR: Final[int] = 35
IMAGE_ICON: Final[int] = 1
LR_LOADFROMFILE: Final[int] = 0x00000010
WM_SETICON: Final[int] = 0x0080
ICON_SMALL: Final[int] = 0
ICON_BIG: Final[int] = 1
SM_CXICON: Final[int] = 32
SM_CXSMICON: Final[int] = 16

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
_DWMAPI_CACHE: ctypes.WinDLL | None = None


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
        dll.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        dll.GetExitCodeProcess.restype = wintypes.BOOL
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
        dll.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        dll.OpenMutexW.restype = wintypes.HANDLE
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
        dll.EnumWindows.argtypes = [wintypes.LPVOID, wintypes.LPARAM]
        dll.EnumWindows.restype = wintypes.BOOL
        dll.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        dll.GetWindowTextW.restype = ctypes.c_int
        dll.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        dll.GetWindowTextLengthW.restype = ctypes.c_int
        dll.IsWindowVisible.argtypes = [wintypes.HWND]
        dll.IsWindowVisible.restype = wintypes.BOOL
        dll.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        dll.LoadImageW.restype = wintypes.HANDLE
        dll.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        dll.SendMessageW.restype = ctypes.c_ssize_t
        dll.SetForegroundWindow.argtypes = [wintypes.HWND]
        dll.SetForegroundWindow.restype = wintypes.BOOL
        _USER32_CACHE = dll
    return _USER32_CACHE


def _dwmapi() -> ctypes.WinDLL:
    if not is_windows():
        raise ExecError("dwmapi requires Windows")
    global _DWMAPI_CACHE
    if _DWMAPI_CACHE is None:
        dll = ctypes.WinDLL("dwmapi", use_last_error=True)
        dll.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        dll.DwmSetWindowAttribute.restype = ctypes.c_long
        _DWMAPI_CACHE = dll
    return _DWMAPI_CACHE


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


def find_top_window(title: str, timeout_s: float, poll_s: float = 0.1) -> int | None:
    """Return the handle of the first visible top-level window with an exact title."""
    if not is_windows():
        raise ExecError("find_top_window requires Windows")

    u32 = _user32()
    deadline = time.monotonic() + max(0.0, timeout_s)
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    found: list[int] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not u32.IsWindowVisible(hwnd):
            return True
        length = int(u32.GetWindowTextLengthW(hwnd))
        buffer = ctypes.create_unicode_buffer(length + 1)
        u32.GetWindowTextW(hwnd, buffer, length + 1)
        if buffer.value == title:
            found.append(int(hwnd))
            return False
        return True

    callback = enum_proc_type(_callback)
    while True:
        found.clear()
        u32.EnumWindows(callback, 0)
        if found:
            return found[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_s)


def set_dark_title_bar(hwnd: int, caption_rgb: tuple[int, int, int] | None) -> bool:
    """Request the immersive dark title bar and optional caption color for a window."""
    if not is_windows():
        raise ExecError("set_dark_title_bar requires Windows")

    try:
        dwm = _dwmapi()
    except OSError:
        return False

    try:
        enabled = wintypes.BOOL(1)
        result = dwm.DwmSetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(enabled),
            ctypes.sizeof(enabled),
        )
        if int(result) != 0:
            return False

        if caption_rgb is not None:
            red, green, blue = caption_rgb
            color = wintypes.DWORD((red & 0xFF) | ((green & 0xFF) << 8) | ((blue & 0xFF) << 16))
            with contextlib.suppress(OSError, AttributeError, ValueError):
                dwm.DwmSetWindowAttribute(
                    wintypes.HWND(hwnd),
                    DWMWA_CAPTION_COLOR,
                    ctypes.byref(color),
                    ctypes.sizeof(color),
                )
    except (OSError, AttributeError, ValueError):
        return False

    return True


def set_window_icon(hwnd: int, ico_path: Path) -> bool:
    """Load small and big icons from an .ico file and assign them to a window."""
    if not is_windows():
        raise ExecError("set_window_icon requires Windows")

    u32 = _user32()
    try:
        small = u32.LoadImageW(
            None,
            str(ico_path),
            IMAGE_ICON,
            SM_CXSMICON,
            SM_CXSMICON,
            LR_LOADFROMFILE,
        )
        big = u32.LoadImageW(
            None,
            str(ico_path),
            IMAGE_ICON,
            SM_CXICON,
            SM_CXICON,
            LR_LOADFROMFILE,
        )
        if not small or not big:
            return False
        u32.SendMessageW(wintypes.HWND(hwnd), WM_SETICON, ICON_SMALL, small)
        u32.SendMessageW(wintypes.HWND(hwnd), WM_SETICON, ICON_BIG, big)
    except (OSError, AttributeError, ValueError):
        return False
    return True


def focus_window(hwnd: int) -> bool:
    """Bring an existing top-level window to the foreground."""
    if not is_windows():
        raise ExecError("focus_window requires Windows")
    u32 = _user32()
    try:
        return bool(u32.SetForegroundWindow(wintypes.HWND(hwnd)))
    except (OSError, AttributeError, ValueError):
        return False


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


_MUTEX_SYNCHRONIZE: Final[int] = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION: Final[int] = 0x1000
_STILL_ACTIVE: Final[int] = 259


def is_named_mutex_held(name: str) -> bool:
    """Return True if a Windows named mutex currently exists / is held."""
    if not _MUTEX_NAME_RE.match(name):
        raise ValueError(f"Invalid mutex name: {name!r}")
    if not is_windows():
        return False
    k32 = cast(_Kernel32, _kernel32())
    handle = int(k32.OpenMutexW(_MUTEX_SYNCHRONIZE, False, name) or 0)
    if not handle:
        return False
    with contextlib.suppress(Exception):
        k32.CloseHandle(handle)
    return True


def is_process_running(pid: int) -> bool:
    """Return True if a Windows process with the given PID is still alive."""
    if pid <= 0 or not is_windows():
        return False
    k32 = cast(_Kernel32, _kernel32())
    handle = int(k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) or 0)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD(0)
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            return False
        return int(exit_code.value) == _STILL_ACTIVE
    finally:
        with contextlib.suppress(Exception):
            k32.CloseHandle(handle)


_ES_CONTINUOUS: Final[int] = 0x80000000
_ES_SYSTEM_REQUIRED: Final[int] = 0x00000001


@contextlib.contextmanager
def prevent_system_sleep() -> Iterator[bool]:
    """Keep Windows awake during long autonomous builds; restores normal sleep on exit."""
    if not is_windows():
        yield False
        return
    k32 = cast(_Kernel32, _kernel32())
    prev = 0
    with contextlib.suppress(Exception):
        prev = int(k32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED) or 0)
    try:
        yield prev != 0
    finally:
        with contextlib.suppress(Exception):
            k32.SetThreadExecutionState(_ES_CONTINUOUS)


