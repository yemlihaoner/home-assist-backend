from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.adapters.base import DeviceAdapter, DiscoveredDevice

RELAY_PROVIDERS = frozenset({"phone_ble", "phone_samsung_tv"})

SendJsonCallback = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class _RelayConnection:
    conn_id: str
    owner_id: str
    send_json: SendJsonCallback
    device_keys: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class _PendingCommand:
    conn_id: str
    future: asyncio.Future[dict[str, Any]]


class PhoneRelayHub:
    """In-memory coordinator relaying Hub commands over active mobile WebSockets."""

    def __init__(self, command_timeout_seconds: float = 8.0) -> None:
        self._timeout = command_timeout_seconds
        self._connections: dict[str, _RelayConnection] = {}
        self._pending: dict[str, _PendingCommand] = {}

    def connection_count_for(self, owner_id: str) -> int:
        return sum(1 for c in self._connections.values() if c.owner_id == owner_id)

    def registered_device_count_for(self, owner_id: str) -> int:
        keys: set[tuple[str, str]] = set()
        for conn in self._connections.values():
            if conn.owner_id == owner_id:
                keys.update(conn.device_keys)
        return len(keys)

    def register_connection(
        self, conn_id: str, send_json: SendJsonCallback, *, owner_id: str
    ) -> None:
        if not owner_id:
            raise ValueError("owner_id is required for phone relay connections.")
        self._connections[conn_id] = _RelayConnection(
            conn_id=conn_id, owner_id=owner_id, send_json=send_json
        )

    def unregister_connection(self, conn_id: str) -> None:
        self._connections.pop(conn_id, None)
        for request_id, pending in list(self._pending.items()):
            if pending.conn_id == conn_id:
                self._pending.pop(request_id, None)
                if not pending.future.done():
                    pending.future.set_exception(
                        RuntimeError("Phone relay disconnected before completing command.")
                    )

    def update_connection_devices(self, conn_id: str, device_keys: list[tuple[str, str]]) -> None:
        conn = self._connections.get(conn_id)
        if conn is not None:
            conn.device_keys = set(device_keys)

    def _select_connection(
        self, provider: str, external_id: str, owner_id: str
    ) -> _RelayConnection | None:
        target = (provider, external_id)
        owned = [c for c in self._connections.values() if c.owner_id == owner_id]
        for conn in reversed(owned):
            if target in conn.device_keys:
                return conn
        if owned:
            return owned[-1]
        return None

    async def dispatch_command(
        self,
        *,
        provider: str,
        external_id: str,
        current_state: dict[str, Any],
        capability: str,
        action: str,
        params: dict[str, Any],
        owner_id: str,
    ) -> dict[str, Any]:
        if not owner_id:
            raise ValueError("owner_id is required to dispatch a phone relay command.")
        conn = self._select_connection(provider, external_id, owner_id)
        if conn is None:
            raise RuntimeError(
                "No phone relay is currently connected. Open the Home Assist mobile app "
                "so the Hub can relay commands to local BLE/LAN devices."
            )

        request_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[request_id] = _PendingCommand(conn_id=conn.conn_id, future=future)

        try:
            await conn.send_json(
                {
                    "event": "relay.command",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "payload": {
                        "request_id": request_id,
                        "provider": provider,
                        "external_id": external_id,
                        "capability": capability,
                        "action": action,
                        "params": params,
                        "current_state": current_state,
                    },
                }
            )
            return await asyncio.wait_for(future, timeout=self._timeout)
        except TimeoutError as exc:
            raise RuntimeError(
                f"Phone relay timed out after {self._timeout:.1f}s executing {capability}.{action}."
            ) from exc
        finally:
            self._pending.pop(request_id, None)

    def resolve_command_result(
        self,
        request_id: str,
        *,
        conn_id: str,
        ok: bool,
        state: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> bool:
        pending = self._pending.get(request_id)
        if pending is None:
            return False
        # Only the connection the command was sent to may resolve it.
        if pending.conn_id != conn_id:
            return False
        self._pending.pop(request_id, None)
        if pending.future.done():
            return False
        if ok:
            pending.future.set_result(dict(state or {}))
        else:
            pending.future.set_exception(RuntimeError(error or "Phone relay command failed."))
        return True


class PhoneRelayAdapter(DeviceAdapter):
    """DeviceAdapter that dispatches commands to a connected mobile app over WebSocket."""

    owner_scoped = True

    def __init__(self, provider_name: str, relay_hub: PhoneRelayHub) -> None:
        self.provider_name = provider_name
        self._relay_hub = relay_hub

    async def discover(self) -> list[DiscoveredDevice]:
        return []

    async def execute_command(
        self,
        external_id: str,
        current_state: dict[str, Any],
        capability: str,
        action: str,
        params: dict[str, Any],
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        if not owner_id:
            raise RuntimeError("Phone relay commands require an owning user.")
        return await self._relay_hub.dispatch_command(
            provider=self.provider_name,
            external_id=external_id,
            current_state=current_state,
            capability=capability,
            action=action,
            params=params,
            owner_id=owner_id,
        )
