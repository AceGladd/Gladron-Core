"""System tray controller, dynamic state watcher, and status icon rendering."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Final, Literal, cast

import pystray
from PIL import Image, ImageDraw

from app.core.enums import RunState

logger = logging.getLogger(__name__)

TrayColor = Literal["green", "yellow", "red", "grey"]

RED_STATES: Final[frozenset[RunState]] = frozenset(
    {
        RunState.HALTED_MAX_ATTEMPTS,
        RunState.HALTED_STALLED,
        RunState.HALTED_POLICY,
        RunState.BLOCKED_INFRA,
    }
)
YELLOW_STATES: Final[frozenset[RunState]] = frozenset(
    {
        RunState.VERIFYING,
        RunState.DIAGNOSING,
        RunState.AWAITING_DECISION,
        RunState.AWAITING_APPROVAL,
        RunState.PAUSED,
        RunState.INCEPTION,
    }
)
GREEN_STATES: Final[frozenset[RunState]] = frozenset(
    {
        RunState.PREPARING,
        RunState.DISPATCHED,
        RunState.WORKING,
    }
)

COLOR_MAP: Final[Mapping[TrayColor, tuple[int, int, int, int]]] = {
    "green": (16, 185, 129, 255),
    "yellow": (245, 158, 11, 255),
    "red": (244, 63, 94, 255),
    "grey": (156, 163, 175, 255),
}


def aggregate_color(states: Iterable[RunState]) -> TrayColor:
    """Aggregate project states into a single traffic-light tray color."""
    state_list = list(states)
    if not state_list:
        return "grey"
    state_set = set(state_list)
    if any(s in RED_STATES for s in state_set):
        return "red"
    if any(s in YELLOW_STATES for s in state_set):
        return "yellow"
    if any(s in GREEN_STATES for s in state_set):
        return "green"
    return "grey"


def make_icon_image(color: TrayColor, size: int = 64) -> Image.Image:
    """Create a filled circle status icon image with a transparent background."""
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    # Circle with 2px margin maintains transparent corners while fully coloring center
    draw.ellipse([2, 2, size - 3, size - 3], fill=COLOR_MAP[color])
    return image


class StateWatcher:
    """Background polling thread that monitors project state changes and updates color."""

    def __init__(
        self,
        read_states: Callable[[], Sequence[RunState]],
        on_change: Callable[[TrayColor], None],
        *,
        interval_s: float = 2.0,
        stop: threading.Event | None = None,
    ) -> None:
        self._read_states = read_states
        self._on_change = on_change
        self._interval_s = interval_s
        self._stop = stop if stop is not None else threading.Event()
        self._last_color: TrayColor | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def run_once(self) -> TrayColor:
        """Poll current states and trigger on_change callback if color changed."""
        states = self._read_states()
        color = aggregate_color(states)
        with self._lock:
            if color != self._last_color:
                self._last_color = color
                self._on_change(color)
        return color

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.warning(
                    "StateWatcher poll error (%s): %s",
                    exc.__class__.__name__,
                    exc,
                )
            if self._stop.wait(timeout=self._interval_s):
                break

    def start(self) -> threading.Thread:
        """Start background polling thread."""
        self._stop.clear()
        t = threading.Thread(target=self._loop, name="StateWatcher", daemon=True)
        self._thread = t
        t.start()
        return t

    def stop(self) -> None:
        """Stop background polling thread and join."""
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


class TrayController:
    """System tray icon controller with two-step emergency stop and live state watcher."""

    def __init__(
        self,
        *,
        open_panel: Callable[[str], None],
        pause_all: Callable[[], None],
        stop_all: Callable[[], None],
        quit: Callable[[], None],
        read_states: Callable[[], Sequence[RunState]],
        icon_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._open_panel = open_panel
        self._pause_all = pause_all
        self._stop_all = stop_all
        self._quit = quit
        self._read_states = read_states
        self._icon_factory = icon_factory
        self._clock = clock

        self._emergency_armed_at: float | None = None
        self._icon: Any | None = None
        self._current_color: TrayColor = "grey"
        self._watcher = StateWatcher(self._read_states, self.update_color)
        self._menu = self._build_menu()

    @property
    def menu(self) -> pystray.Menu:
        return self._menu

    @property
    def items(self) -> Sequence[Any]:
        return cast(Sequence[Any], self._menu.items)

    def _safe_call(self, name: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as exc:
            logger.warning(
                "Tray callback %s failed (%s): %s",
                name,
                exc.__class__.__name__,
                exc,
            )

    def _on_open_panel(self, *args: object) -> None:
        self._safe_call("open_panel", lambda: self._open_panel("/mini"))

    def on_left_click(self) -> None:
        """Execute default left-click action directly."""
        self._on_open_panel()

    def _on_pause_all(self, *args: object) -> None:
        self._safe_call("pause_all", self._pause_all)

    def _emergency_stop_text(self, item: object = None) -> str:
        if self._emergency_armed_at is not None:
            elapsed = self._clock() - self._emergency_armed_at
            if 0.0 <= elapsed <= 5.0:
                return "Click again within 5 s to STOP ALL"
            self._emergency_armed_at = None
        return "Emergency stop all"

    def _on_emergency_stop(self, *args: object) -> None:
        now = self._clock()
        if self._emergency_armed_at is not None:
            elapsed = now - self._emergency_armed_at
            if 0.0 <= elapsed <= 5.0:
                self._emergency_armed_at = None
                self._safe_call("stop_all", self._stop_all)
                self._refresh_menu()
                return
        self._emergency_armed_at = now
        self._refresh_menu()

    def _refresh_menu(self) -> None:
        if self._icon is not None and hasattr(self._icon, "update_menu"):
            with contextlib.suppress(Exception):
                self._icon.update_menu()

    def _on_quit(self, *args: object) -> None:
        self._safe_call("quit", self._quit)

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem("Open panel", self._on_open_panel, default=True),
            pystray.MenuItem("Pause all", self._on_pause_all),
            pystray.MenuItem(self._emergency_stop_text, self._on_emergency_stop),
            pystray.MenuItem("Quit", self._on_quit),
        )

    def update_color(self, color: TrayColor) -> None:
        """Update current tray icon image to match given color."""
        self._current_color = color
        if self._icon is not None and hasattr(self._icon, "icon"):
            try:
                self._icon.icon = make_icon_image(color)
            except Exception as exc:
                logger.warning(
                    "Failed updating tray icon image (%s): %s",
                    exc.__class__.__name__,
                    exc,
                )

    def run(self) -> None:
        """Start tray icon and run blocking event loop."""
        initial_color = aggregate_color(self._read_states())
        self._current_color = initial_color
        initial_image = make_icon_image(initial_color)
        factory = self._icon_factory or pystray.Icon
        self._icon = factory(
            "gladron",
            initial_image,
            "Gladron Core",
            menu=self._menu,
        )
        self._watcher.start()
        if hasattr(self._icon, "run"):
            self._icon.run()

    def stop(self) -> None:
        """Stop watcher thread and tray icon."""
        self._watcher.stop()
        if self._icon is not None and hasattr(self._icon, "stop"):
            try:
                self._icon.stop()
            except Exception as exc:
                logger.warning(
                    "Failed stopping tray icon (%s): %s",
                    exc.__class__.__name__,
                    exc,
                )
