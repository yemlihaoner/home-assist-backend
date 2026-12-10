from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any


class EventBus:
    """In-process async pub/sub bus broadcasting normalized hub events to WebSockets."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def publish(self, event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        message = {
            "event": event_name,
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                stale.append(queue)
        for queue in stale:
            self._subscribers.discard(queue)
        return message
