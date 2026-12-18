"""WebSocket event streaming router (master spec section 3 and 6.3)."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from contextlib import suppress

from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect

from app.core.auth import TicketStore
from app.core.event_log import BusItem, EventBus
from app.core.ids import to_iso_z, utcnow

logger = logging.getLogger("gladron.ws")


class WsShutdownController:
    """Thread-safe signal that closes active `/ws/stream` connections on shutdown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shutting_down = False
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    def is_shutting_down(self) -> bool:
        """Return True once shutdown has been triggered."""
        with self._lock:
            return self._shutting_down

    def register(
        self,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[asyncio.Event, Callable[[], None]]:
        """Register an active WebSocket loop and return `(event, unregister)`."""
        event = asyncio.Event()
        entry = (loop, event)
        with self._lock:
            if self._shutting_down:
                event.set()
            else:
                self._waiters.add(entry)

        def _unregister() -> None:
            with self._lock:
                self._waiters.discard(entry)

        return event, _unregister

    def trigger(self) -> None:
        """Wake all registered WebSocket connections so they close cleanly."""
        with self._lock:
            self._shutting_down = True
            snapshot = list(self._waiters)
        for loop, event in snapshot:
            if not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)


def build_ws_router(
    ticket_store: TicketStore,
    event_bus: EventBus,
    *,
    heartbeat_interval_s: float = 20.0,
    shutdown_controller: WsShutdownController | None = None,
) -> APIRouter:
    """Build router for WebSocket event streaming."""
    router = APIRouter(tags=["events"])

    @router.websocket("/ws/stream")
    async def ws_stream(websocket: WebSocket) -> None:
        ticket = websocket.query_params.get("ticket")
        if not ticket:
            await websocket.close(code=1008)
            return

        last_seq_str = websocket.query_params.get("last_seq", "0")
        try:
            last_seq = int(last_seq_str)
            if last_seq < 0:
                raise ValueError
        except (ValueError, TypeError):
            await websocket.close(code=1008)
            return

        if not ticket_store.consume(ticket):
            await websocket.close(code=1008)
            return

        controller = shutdown_controller
        if controller is None:
            app_state_ctrl = getattr(
                getattr(websocket.app, "state", None), "ws_shutdown", None
            )
            if isinstance(app_state_ctrl, WsShutdownController):
                controller = app_state_ctrl

        if controller is not None and controller.is_shutting_down():
            await websocket.close(code=1001)
            return

        await websocket.accept()

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[BusItem] = asyncio.Queue()

        def on_bus_item(item: BusItem) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, item)

        unsubscribe = event_bus.subscribe(on_bus_item)

        shutdown_event: asyncio.Event | None = None
        unregister_shutdown: Callable[[], None] | None = None
        shutdown_task: asyncio.Task[bool] | None = None
        if controller is not None:
            shutdown_event, unregister_shutdown = controller.register(loop)
            shutdown_task = asyncio.create_task(shutdown_event.wait())

        sent_seqs: set[int] = set()

        async def receive_loop() -> None:
            try:
                while True:
                    await websocket.receive_text()
            except WebSocketDisconnect:
                logger.debug("WebSocket client disconnected")
            except Exception as exc:
                logger.debug("WebSocket receive error: %s", exc)

        receive_task = asyncio.create_task(receive_loop())
        pending_get: asyncio.Task[BusItem] | None = None
        ping_interval = heartbeat_interval_s if heartbeat_interval_s > 0 else 20.0

        try:
            backlog = event_bus.recent(last_seq)
            backlog_sorted = sorted(backlog, key=lambda it: it.seq)
            for item in backlog_sorted:
                sent_seqs.add(item.seq)
                envelope = item.record.to_envelope(item.seq)
                await websocket.send_text(json.dumps(envelope, ensure_ascii=False))

            while not receive_task.done():
                if shutdown_event is not None and shutdown_event.is_set():
                    with suppress(Exception):
                        await websocket.close(code=1001)
                    break
                if pending_get is None:
                    pending_get = asyncio.create_task(queue.get())
                wait_tasks: list[asyncio.Task[object]] = [pending_get, receive_task]
                if shutdown_task is not None:
                    wait_tasks.append(shutdown_task)
                done, _ = await asyncio.wait(
                    wait_tasks,
                    timeout=ping_interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_task is not None and shutdown_task in done:
                    with suppress(Exception):
                        await websocket.close(code=1001)
                    break
                if not done:
                    await websocket.send_text(
                        json.dumps(
                            {"type": "ping", "ts": to_iso_z(utcnow())},
                            ensure_ascii=False,
                        )
                    )
                    continue
                if pending_get in done:
                    item = pending_get.result()
                    pending_get = None
                    if item.seq in sent_seqs:
                        continue
                    sent_seqs.add(item.seq)
                    envelope = item.record.to_envelope(item.seq)
                    await websocket.send_text(json.dumps(envelope, ensure_ascii=False))
                if receive_task in done:
                    break
        except WebSocketDisconnect:
            logger.debug("WebSocket streaming disconnected")
        except Exception as exc:
            logger.debug("WebSocket streaming error: %s", exc)
        finally:
            unsubscribe()
            if unregister_shutdown is not None:
                unregister_shutdown()
            if shutdown_task is not None and not shutdown_task.done():
                shutdown_task.cancel()
                with suppress(asyncio.CancelledError):
                    await shutdown_task
            if pending_get is not None and not pending_get.done():
                pending_get.cancel()
                with suppress(asyncio.CancelledError):
                    await pending_get
            receive_task.cancel()
            with suppress(asyncio.CancelledError):
                await receive_task

    return router
