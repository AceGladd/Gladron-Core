"""Application launcher, single-instance mutex, browser window, and system tray lifecycle.

Residual risk note:
The authentication token is passed to the application window within the URL fragment
(`http://127.0.0.1:<port>/#token=<token>`). It is never transmitted across the network,
never logged to application logs or console output, and never persisted to disk.
However, because command line arguments of running processes can be viewed by other
processes running under the same Windows user session (e.g. via Task Manager, Process
Explorer, or PowerShell Get-CimInstance), this residual risk of local process inspection
is accepted and documented in docs/SECURITY.md (by milestone M12.7).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import subprocess  # nosec B404
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

import uvicorn
from PIL import Image

from app.__main__ import assert_loopback
from app.api.chats import cancel_chat_jobs
from app.bootstrap import create_production_app
from app.core.config import default_data_dir, ensure_data_dirs, load_settings
from app.core.enums import RunState
from app.core.errors import ExecError, GladronError, ValidationFailure
from app.core.logging_setup import configure_logging
from app.core.redactor import get_redactor
from app.core.state_machine import is_terminal
from app.core.winapi import (
    NamedMutex,
    find_top_window,
    focus_window,
    set_dark_title_bar,
    set_window_icon,
)
from app.db.models_core import Project
from app.notify.tray import TrayController, make_icon_image

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from fastapi import FastAPI

    from app.bootstrap import Runtime
    from app.core.config import DataDirs, Settings

logger = logging.getLogger(__name__)

MUTEX_NAME: Final[str] = r"Local\GladronCoreSingleInstance"
WINDOW_TITLE: Final[str] = "Gladron Core"
APP_ICON_NAME: Final[str] = "gladron.ico"
CAPTION_RGB: Final[tuple[int, int, int]] = (16, 20, 28)
WINDOW_STYLE_TIMEOUT_S: Final[float] = 10.0


def find_app_browser(
    env: Mapping[str, str],
    which: Callable[[str], str | None] = shutil.which,
    exists: Callable[[Path], bool] = Path.exists,
) -> Path | None:
    """Find installed Edge or Chrome browser executable for standalone app window mode.

    Search priority:
    1. Edge on PATH
    2. %ProgramFiles(x86)%\\Microsoft\\Edge\\Application\\msedge.exe
    3. %ProgramFiles%\\Microsoft\\Edge\\Application\\msedge.exe
    4. Chrome on PATH
    5. %ProgramFiles%\\Google\\Chrome\\Application\\chrome.exe
    6. %LocalAppData%\\Google\\Chrome\\Application\\chrome.exe
    """
    # 1. Edge on PATH
    found = which("msedge")
    if found:
        return Path(found)

    # 2. Edge in Program Files (x86) and Program Files
    pf86 = env.get("ProgramFiles(x86)") or env.get("PROGRAMFILES(X86)")
    if pf86:
        p = Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if exists(p):
            return p

    pf = env.get("ProgramFiles") or env.get("PROGRAMFILES")
    if pf:
        p = Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if exists(p):
            return p

    # 3. Chrome on PATH
    found_chrome = which("chrome")
    if found_chrome:
        return Path(found_chrome)

    # 4. Chrome in Program Files
    if pf:
        p = Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe"
        if exists(p):
            return p

    # 5. Chrome in LocalAppData
    local_app = env.get("LocalAppData") or env.get("LOCALAPPDATA")
    if local_app:
        p = Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"
        if exists(p):
            return p

    return None


def build_window_command(browser: Path, url: str, profile_dir: Path) -> list[str]:
    """Build Chromium app mode command line arguments."""
    if not url.startswith("http://127.0.0.1:"):
        raise ValidationFailure(f"URL must start with 'http://127.0.0.1:': {url!r}")
    return [
        str(browser),
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--window-size=1440,900",
    ]


def build_panel_url(port: int, token: str, path: str = "/") -> str:
    """Construct local web panel URL with auth token placed strictly in fragment."""
    clean_path = path if path.startswith("/") else f"/{path}"
    return f"http://127.0.0.1:{port}{clean_path}#token={token}"


def default_spawn(command: Sequence[str]) -> None:
    """Launch detached child process with redirected null streams."""
    subprocess.Popen(  # nosec B404,B603
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        shell=False,
    )


def open_panel(
    url: str,
    *,
    env: Mapping[str, str],
    profile_dir: Path,
    spawn: Callable[[Sequence[str]], None] = default_spawn,
    open_default: Callable[[str], bool] = webbrowser.open,
) -> str:
    """Open panel in dedicated browser app-window, or fallback to default browser."""
    browser = find_app_browser(env)
    if browser is None:
        open_default(url)
        return "default-browser"
    cmd = build_window_command(browser, url, profile_dir)
    spawn(cmd)
    return "app-window"


def _find_logo_png() -> Path | None:
    """Locate the custom Gladron Core PNG logo if present on disk."""
    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / "gladron_core_logo.png",
        repo_root / "frontend" / "public" / "gladron_core_logo.png",
        repo_root / "frontend" / "public" / "assets" / "gladron_core_logo.png",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _build_logo_icon_image(logo_path: Path) -> Image.Image:
    """Load the Gladron PNG logo centered on a transparent square RGBA canvas."""
    with Image.open(logo_path) as raw:
        rgba = raw.convert("RGBA")
        side = max(rgba.width, rgba.height, 256)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        fitted = rgba.copy()
        fitted.thumbnail((side, side), resampling)
        offset = ((side - fitted.width) // 2, (side - fitted.height) // 2)
        canvas.paste(fitted, offset, fitted)
        return canvas


def ensure_app_icon(data_dir: Path) -> Path:
    """Generate the multi-size application icon once inside the data directory."""
    target = data_dir / APP_ICON_NAME
    logo_path = _find_logo_png()
    if target.is_file():
        if logo_path is None:
            return target
        try:
            if target.stat().st_mtime >= logo_path.stat().st_mtime:
                return target
        except OSError:
            return target
    data_dir.mkdir(parents=True, exist_ok=True)
    image = _build_logo_icon_image(logo_path) if logo_path is not None else make_icon_image("green", size=256)
    temp = target.with_name(target.name + ".tmp")
    image.save(temp, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (256, 256)])
    temp.replace(target)
    return target


def start_window_styling(
    data_dir: Path,
    *,
    icon_path: Path | None = None,
    timeout_s: float = WINDOW_STYLE_TIMEOUT_S,
    find_window: Callable[[str, float], int | None] = find_top_window,
    apply_dark: Callable[[int, tuple[int, int, int] | None], bool] = set_dark_title_bar,
    apply_icon: Callable[[int, Path], bool] = set_window_icon,
    thread_factory: Callable[..., threading.Thread] = threading.Thread,
) -> threading.Thread:
    """Wait for the app window in the background, then darken it and set its icon."""

    def _worker() -> None:
        try:
            ico_path = icon_path if icon_path is not None else ensure_app_icon(data_dir)
            hwnd = find_window(WINDOW_TITLE, timeout_s)
            if hwnd is None:
                logger.debug("window styling skipped: no %r window found", WINDOW_TITLE)
                return
            if not apply_dark(hwnd, CAPTION_RGB):
                logger.debug("dark title bar unavailable for hwnd=%s", hwnd)
            if not apply_icon(hwnd, ico_path):
                logger.debug("window icon assignment failed for hwnd=%s", hwnd)
        except Exception as exc:
            logger.debug("window styling failed: %s", exc)

    thread = thread_factory(target=_worker, name="GladronWindowStyler", daemon=True)
    thread.start()
    return thread


def _write_console(message: str) -> None:
    """Write to stderr when a console exists; otherwise log the message."""
    stream = sys.stderr
    if stream is not None:
        stream.write(message)
        stream.flush()
    else:
        logger.info("%s", message.rstrip("\n"))


def _focus_existing_window() -> bool:
    try:
        hwnd = find_top_window(WINDOW_TITLE, timeout_s=1.0)
    except (ExecError, OSError, AttributeError):
        return False
    if hwnd is None:
        return False
    try:
        return focus_window(hwnd)
    except (ExecError, OSError, AttributeError):
        return False


class ShutdownCoordinator:
    """Executes registered teardown steps in strict order exactly once."""

    def __init__(self, steps: Sequence[tuple[str, Callable[[], None]]]) -> None:
        self._steps = list(steps)
        self._executed = False
        self._lock = threading.Lock()

    def run(self) -> list[str]:
        """Execute all shutdown steps, returning names of any steps that raised errors."""
        with self._lock:
            if self._executed:
                return []
            self._executed = True

        failed_steps: list[str] = []
        for name, step_fn in self._steps:
            try:
                step_fn()
            except (GladronError, OSError, RuntimeError) as exc:
                logger.warning(
                    "Shutdown step %s failed (%s): %s",
                    name,
                    exc.__class__.__name__,
                    exc,
                )
                failed_steps.append(name)
        return failed_steps


def _make_mutex(
    factory: Callable[[str], NamedMutex] | Callable[[], NamedMutex] | None,
    name: str,
) -> NamedMutex:
    if factory is None:
        return NamedMutex(name)
    try:
        return factory(name)  # type: ignore[call-arg]  # type check workaround
    except TypeError:
        return factory()  # type: ignore[call-arg]  # type check workaround


def _get_server_port(server: uvicorn.Server, default_port: int) -> int:
    with contextlib.suppress(Exception):
        if server.servers and server.servers[0].sockets:
            return int(server.servers[0].sockets[0].getsockname()[1])
    return default_port


def _check_health(port: int) -> bool:
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=1.0) as resp:  # noqa: S310 # nosec B310
            return bool(resp.status == 200)
    except Exception:
        return False


def resolve_mutex_name(env: Mapping[str, str] | None = None) -> str:
    """Resolve the single-instance mutex name, honoring isolated env overrides."""
    source_env = env if env is not None else os.environ
    explicit = source_env.get("GLADRON_SINGLE_INSTANCE_MUTEX", "").strip()
    if explicit:
        return explicit
    data_dir = source_env.get("GLADRON_DATA_DIR", "").strip()
    if data_dir:
        digest = hashlib.sha256(str(Path(data_dir)).casefold().encode("utf-8")).hexdigest()[:12]
        return f"{MUTEX_NAME}_{digest}"
    return MUTEX_NAME


def _run_impl(
    argv: Sequence[str] | None = None,
    *,
    runtime_factory: Callable[[Settings, DataDirs], tuple[Runtime, FastAPI]] | None = None,
    mutex_factory: Callable[..., NamedMutex] | None = None,
    tray_factory: Callable[..., TrayController] | None = None,
    spawn: Callable[[Sequence[str]], None] = default_spawn,
    open_default: Callable[[str], bool] = webbrowser.open,
    sleep: Callable[[float], None] = time.sleep,
    exit_event: threading.Event | None = None,
    window_styler: Callable[[Path], object] = start_window_styling,
) -> int:
    """Launch Gladron Core with single-instance mutex, server thread, and tray icon."""
    parser = argparse.ArgumentParser(description="Gladron Core application launcher")
    parser.add_argument("--no-window", action="store_true", default=False)
    parser.add_argument("--no-browser", action="store_true", default=False)
    parser.add_argument("--no-tray", action="store_true", default=False)
    parser.add_argument("--emit-ready-json", action="store_true", default=False)
    parser.add_argument("--exit-on-stdin-eof", action="store_true", default=False)
    parser.add_argument("--stdin-control", action="store_true", default=False)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(args=list(argv) if argv is not None else None)

    # 1. Single instance mutex check
    mutex = _make_mutex(mutex_factory, resolve_mutex_name())
    if not mutex.acquire():
        focused = _focus_existing_window()
        logger.info(
            "Gladron is already running; focused existing window: %s", focused
        )
        return 0

    # 2. Configuration & directories
    settings = load_settings()
    dirs = ensure_data_dirs(default_data_dir())
    configure_logging(dirs.logs, console=sys.stderr is not None)
    assert_loopback(settings.api_host)
    port = args.port if args.port is not None else settings.api_port
    if port == 0:
        # Resolve ephemeral loopback port before constructing HostGuardMiddleware.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
            probe_sock.bind(("127.0.0.1", 0))
            port = int(probe_sock.getsockname()[1])
    if port > 0 and port != settings.api_port:
        settings = settings.model_copy(update={"api_port": port})

    # 3. Create production app & runtime
    app_factory = runtime_factory or create_production_app
    runtime, app = app_factory(settings, dirs)
    token = runtime.token_auth.token

    # 4. Start uvicorn in daemon thread
    config = uvicorn.Config(
        app=app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        log_config=None,
        timeout_graceful_shutdown=3,
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(
        target=server.run,
        name="UvicornServer",
        daemon=True,
    )
    server_thread.start()

    # 5. Register shutdown steps in canonical order
    tray_instance: TrayController | None = None

    def _tray_stop() -> None:
        if tray_instance is not None:
            tray_instance.stop()

    def _server_exit() -> None:
        ws_shutdown = getattr(getattr(app, "state", None), "ws_shutdown", None)
        if ws_shutdown is not None and hasattr(ws_shutdown, "trigger") and callable(
            ws_shutdown.trigger
        ):
            with contextlib.suppress(Exception):
                ws_shutdown.trigger()
        tech_radar = getattr(getattr(app, "state", None), "tech_radar", None)
        if tech_radar is not None and hasattr(tech_radar, "request_cancel") and callable(
            tech_radar.request_cancel
        ):
            with contextlib.suppress(Exception):
                tech_radar.request_cancel()
        with contextlib.suppress(Exception):
            cancel_chat_jobs()
        server.should_exit = True
        if server_thread.is_alive():
            server_thread.join(timeout=8.0)

    @runtime_checkable
    class _StoppableOrchestrator(Protocol):
        async def stop_all(self) -> None: ...

    def _stop_orchestrator_safe(orchestrator: _StoppableOrchestrator) -> None:
        running_loops: list[asyncio.AbstractEventLoop] = []
        runners_dict = getattr(orchestrator, "_runners", None)
        if isinstance(runners_dict, dict):
            for runner in list(runners_dict.values()):
                task = getattr(runner, "_task", None)
                if task is not None and hasattr(task, "get_loop"):
                    task_loop = task.get_loop()
                    if (
                        isinstance(task_loop, asyncio.AbstractEventLoop)
                        and task_loop.is_running()
                        and task_loop not in running_loops
                    ):
                        running_loops.append(task_loop)

        if len(running_loops) == 1:
            fut = asyncio.run_coroutine_threadsafe(orchestrator.stop_all(), running_loops[0])
            fut.result(timeout=5.0)
            return

        try:
            current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop is not None and current_loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(orchestrator.stop_all(), current_loop)
            fut.result(timeout=5.0)
        else:
            asyncio.run(orchestrator.stop_all())

    def _runtime_shutdown() -> None:
        lifespan_done = bool(getattr(getattr(app, "state", None), "_lifespan_shutdown_done", False))
        try:
            if hasattr(runtime, "shutdown") and callable(runtime.shutdown):
                runtime.shutdown()
            elif not lifespan_done:
                orch = getattr(runtime, "orchestrator", None)
                if isinstance(orch, _StoppableOrchestrator):
                    try:
                        _stop_orchestrator_safe(orch)
                    except (GladronError, OSError, RuntimeError, TimeoutError) as exc:
                        logger.warning(
                            "Shutdown error in orchestrator stop (%s): %s",
                            exc.__class__.__name__,
                            exc,
                        )
                if hasattr(runtime, "services") and hasattr(runtime.services, "event_log"):
                    el = runtime.services.event_log
                    if hasattr(el, "flush") and callable(el.flush):
                        try:
                            el.flush()
                        except (GladronError, OSError, RuntimeError) as exc:
                            logger.warning(
                                "Shutdown error in event log flush (%s): %s",
                                exc.__class__.__name__,
                                exc,
                            )
        finally:
            if not lifespan_done:
                flight_recorder = getattr(app.state, "flight_recorder", None)
                if flight_recorder is not None:
                    with contextlib.suppress(Exception):
                        flight_recorder.write_shutdown_report(reason="launcher_shutdown")

    def _mutex_release() -> None:
        mutex.release()

    coordinator = ShutdownCoordinator(
        [
            ("tray stop", _tray_stop),
            ("server exit", _server_exit),
            ("runtime shutdown", _runtime_shutdown),
            ("mutex release", _mutex_release),
        ]
    )

    # 5b. Start stdin shutdown watcher before health polling so early shutdown signals
    # during boot are handled promptly instead of stalling until health timeout.
    sig_event = exit_event if exit_event is not None else threading.Event()
    exit_on_eof = bool(args.exit_on_stdin_eof)
    watch_stdin = exit_on_eof or bool(getattr(args, "stdin_control", False))
    if watch_stdin:

        def _watch_stdin() -> None:
            try:
                stream = sys.stdin
                if stream is None:
                    return
                while not sig_event.is_set():
                    line = stream.readline()
                    if not line:
                        if exit_on_eof:
                            sig_event.set()
                        return
                    if line.strip().lower() == "shutdown":
                        sig_event.set()
                        return
            except (OSError, ValueError) as exc:
                logger.debug("Stdin watcher stopped: %s", exc)
                if exit_on_eof:
                    sig_event.set()

        threading.Thread(
            target=_watch_stdin,
            name="StdinShutdownWatcher",
            daemon=True,
        ).start()

    # 6. Wait until /api/health responds (poll <= 15s)
    actual_port = port
    start_poll = time.monotonic()
    healthy = False
    while (time.monotonic() - start_poll) <= 15.0:
        if sig_event.is_set():
            logger.info("Shutdown requested during startup; aborting health wait")
            coordinator.run()
            server_thread.join(timeout=10.0)
            return 0
        actual_port = _get_server_port(server, actual_port)
        if _check_health(actual_port):
            healthy = True
            break
        sleep(0.1)

    if not healthy:
        coordinator.run()
        server_thread.join(timeout=10.0)
        return 4

    panel_url = build_panel_url(actual_port, token, "/")
    if args.emit_ready_json:
        ready_line = json.dumps(
            {
                "event": "gladron.ready",
                "panel_url": panel_url,
                "health_url": f"http://127.0.0.1:{actual_port}/api/health",
                "port": actual_port,
            }
        )
        if sys.stdout is not None:
            sys.stdout.write(ready_line + "\n")
            sys.stdout.flush()

    # 7. Open application window unless --no-window or --no-browser
    if not (args.no_window or args.no_browser):
        mode = open_panel(
            panel_url,
            env=os.environ,
            profile_dir=dirs.root / "browser_profile",
            spawn=spawn,
            open_default=open_default,
        )
        if mode == "app-window":
            window_styler(dirs.root)

    # 8. Start system tray or wait on signal event
    if not args.no_tray:

        def _read_states() -> list[RunState]:
            if hasattr(runtime, "session_factory"):
                with runtime.session_factory() as session:
                    return [p.run_state for p in session.query(Project).all()]
            return []

        def _pause_all() -> None:
            if hasattr(runtime, "session_factory") and hasattr(runtime, "services"):
                with runtime.session_factory() as session:
                    for p in session.query(Project).all():
                        cancel_chat_jobs(p.id)
                        if not is_terminal(p.run_state) and p.run_state != RunState.PAUSED:
                            try:
                                runtime.services.fsm.transition(
                                    p.id,
                                    RunState.PAUSED,
                                    expected_version=p.run_version,
                                    reason="tray_pause_all",
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Tray pause failed (%s): %s",
                                    exc.__class__.__name__,
                                    exc,
                                )

        def _stop_all() -> None:
            if hasattr(runtime, "session_factory") and hasattr(runtime, "services"):
                with runtime.session_factory() as session:
                    for p in session.query(Project).all():
                        cancel_chat_jobs(p.id)
                        if not is_terminal(p.run_state):
                            try:
                                runtime.services.fsm.transition(
                                    p.id,
                                    RunState.ABORTED,
                                    expected_version=p.run_version,
                                    reason="emergency_stop",
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Emergency stop failed (%s): %s",
                                    exc.__class__.__name__,
                                    exc,
                                )

        def _open_mini(path: str = "/mini") -> None:
            mini_url = build_panel_url(actual_port, token, path)
            open_panel(
                mini_url,
                env=os.environ,
                profile_dir=dirs.root / "browser_profile",
                spawn=spawn,
                open_default=open_default,
            )

        def _tray_quit() -> None:
            coordinator.run()

        tray_constructor = tray_factory or TrayController
        tray_instance = tray_constructor(
            open_panel=_open_mini,
            pause_all=_pause_all,
            stop_all=_stop_all,
            quit=_tray_quit,
            read_states=_read_states,
        )
        tray_instance.run()
    else:

        def _sig_handler(signum: int, frame: object) -> None:
            sig_event.set()

        old_sigint = signal.signal(signal.SIGINT, _sig_handler)
        old_sigbreak = None
        if hasattr(signal, "SIGBREAK"):
            with contextlib.suppress(ValueError, OSError):
                old_sigbreak = signal.signal(signal.SIGBREAK, _sig_handler)
        try:
            sig_event.wait()
        finally:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGINT, old_sigint)
            if old_sigbreak is not None and hasattr(signal, "SIGBREAK"):
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(signal.SIGBREAK, old_sigbreak)

    # 9. Clean shutdown and join thread
    coordinator.run()
    server_thread.join(timeout=10.0)
    return 0



def _write_launcher_crash(traceback_text: str) -> Path | None:
    """Persist a redacted traceback for silent pythonw launches."""
    try:
        dirs = ensure_data_dirs(default_data_dir())
        path = dirs.logs / "launcher-crash.txt"
        path.write_text(
            get_redactor().redact(traceback_text),
            encoding="utf-8",
            newline="\n",
        )
        return path
    except Exception:
        return None


def run(
    argv: Sequence[str] | None = None,
    *,
    runtime_factory: Callable[[Settings, DataDirs], tuple[Runtime, FastAPI]] | None = None,
    mutex_factory: Callable[..., NamedMutex] | None = None,
    tray_factory: Callable[..., TrayController] | None = None,
    spawn: Callable[[Sequence[str]], None] = default_spawn,
    open_default: Callable[[str], bool] = webbrowser.open,
    sleep: Callable[[float], None] = time.sleep,
    exit_event: threading.Event | None = None,
    window_styler: Callable[[Path], object] = start_window_styling,
) -> int:
    """Run the launcher, persisting any unexpected crash instead of dying silently."""
    try:
        return _run_impl(
            argv,
            runtime_factory=runtime_factory,
            mutex_factory=mutex_factory,
            tray_factory=tray_factory,
            spawn=spawn,
            open_default=open_default,
            sleep=sleep,
            exit_event=exit_event,
            window_styler=window_styler,
        )
    except Exception:
        traceback_text = traceback.format_exc()
        crash_path = _write_launcher_crash(traceback_text)
        if sys.stderr is not None:
            sys.stderr.write(traceback_text)
            sys.stderr.flush()
        logger.error("Launcher crashed. Details: %s", crash_path)
        _write_console(f"Gladron crashed. Details: {crash_path}\n")
        return 5


if __name__ == "__main__":
    raise SystemExit(run())

