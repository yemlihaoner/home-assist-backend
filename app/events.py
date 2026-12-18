from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any


class EventBus:
    """In-process async pub/sub bus broadcasting normalized hub events to WebSockets.

    Multi-tenant: every event carries an ``owner_id`` and is delivered only to queues
    subscribed by that same user.
    """

    def __init__(self) -> None:
        self._subscribers: dict[asyncio.Queue[dict[str, Any]], str] = {}

    def subscribe(self, owner_id: str) -> asyncio.Queue[dict[str, Any]]:
        if not owner_id:
            raise ValueError("owner_id is required to subscribe to hub events.")
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers[queue] = owner_id
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.pop(queue, None)

    async def publish(
        self, event_name: str, payload: dict[str, Any], *, owner_id: str
    ) -> dict[str, Any]:
        if not owner_id:
            raise ValueError("owner_id is required to publish hub events.")
        message = {
            "event": event_name,
            "timestamp": datetime.now(UTC).isoformat(),
            "owner_id": owner_id,
            "payload": payload,
        }
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for queue, subscriber_owner in list(self._subscribers.items()):
            if subscriber_owner != owner_id:
                continue
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                stale.append(queue)
        for queue in stale:
            self._subscribers.pop(queue, None)
        return message
