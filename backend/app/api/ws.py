"""WebSocket event streaming router (master spec section 3 and 6.3)."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress

from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect

from app.core.auth import TicketStore
from app.core.event_log import BusItem, EventBus

logger = logging.getLogger("gladron.ws")


def build_ws_router(ticket_store: TicketStore, event_bus: EventBus) -> APIRouter:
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

        await websocket.accept()

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[BusItem] = asyncio.Queue()

        def on_bus_item(item: BusItem) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, item)

        unsubscribe = event_bus.subscribe(on_bus_item)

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

        try:
            backlog = event_bus.recent(last_seq)
            backlog_sorted = sorted(backlog, key=lambda it: it.seq)
            for item in backlog_sorted:
                sent_seqs.add(item.seq)
                envelope = item.record.to_envelope(item.seq)
                await websocket.send_text(json.dumps(envelope, ensure_ascii=False))

            while not receive_task.done():
                get_task = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    [get_task, receive_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if get_task in done:
                    item = get_task.result()
                    if item.seq in sent_seqs:
                        continue
                    sent_seqs.add(item.seq)
                    envelope = item.record.to_envelope(item.seq)
                    await websocket.send_text(json.dumps(envelope, ensure_ascii=False))
                else:
                    get_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await get_task
                    break
        except WebSocketDisconnect:
            logger.debug("WebSocket streaming disconnected")
        except Exception as exc:
            logger.debug("WebSocket streaming error: %s", exc)
        finally:
            unsubscribe()
            receive_task.cancel()
            with suppress(asyncio.CancelledError):
                await receive_task

    return router
