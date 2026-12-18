from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select

from app.adapters.base import DiscoveredDevice
from app.adapters.phone_relay_adapter import RELAY_PROVIDERS, PhoneRelayHub
from app.models import Device, User
from app.schemas import DeviceResponse
from app.security import decode_token
from app.services.device_service import upsert_discovered_device

router = APIRouter(tags=["realtime"])


async def _handle_relay_register(
    *,
    conn_id: str,
    owner_id: str,
    raw_devices: Any,
    session_factory: Any,
    event_bus: Any,
    relay_hub: PhoneRelayHub,
    send_locked: Any,
) -> bool:
    if not isinstance(raw_devices, list):
        return True

    registered_keys: list[tuple[str, str]] = []
    synced_mappings: list[dict[str, str]] = []

    async with session_factory() as session:
        user = await session.get(User, owner_id)
        if not user or not user.is_active:
            return False
        for item in raw_devices:
            if not isinstance(item, dict):
                continue
            provider = str(item.get("provider") or "").strip()
            external_id = str(item.get("external_id") or "").strip()
            name = str(item.get("name") or "").strip()
            device_type = str(item.get("device_type") or "").strip()
            if provider not in RELAY_PROVIDERS or not external_id or not name or not device_type:
                continue

            capabilities = [str(c) for c in (item.get("capabilities") or [])]
            state_dict = dict(item.get("state") or {})
            metadata = dict(item.get("metadata") or item.get("metadata_json") or {})
            room_name = item.get("room_name")
            if not room_name:
                room_name = "Living Room" if device_type == "tv" else "Home"

            discovered = DiscoveredDevice(
                provider=provider,
                external_id=external_id,
                name=name,
                device_type=device_type,
                room_name=str(room_name),
                online=bool(item.get("online", True)),
                capabilities=capabilities,
                state=state_dict,
                metadata=metadata,
            )
            device = await upsert_discovered_device(
                session,
                event_bus,
                discovered,
                owner_id=owner_id,
                publish_events=False,
            )
            if state_dict:
                device.state = state_dict
            device.online = bool(item.get("online", True))
            device.updated_at = datetime.now(UTC)

            registered_keys.append((provider, external_id))
            synced_mappings.append(
                {
                    "provider": provider,
                    "external_id": external_id,
                    "hub_device_id": device.id,
                }
            )
        await session.commit()

    relay_hub.update_connection_devices(conn_id, registered_keys)
    await send_locked(
        {
            "event": "relay.ack",
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": {
                "registered": len(registered_keys),
                "mappings": synced_mappings,
            },
        }
    )
    return True


async def _handle_relay_state_update(
    *,
    owner_id: str,
    message: dict[str, Any],
    session_factory: Any,
    event_bus: Any,
) -> bool:
    provider = str(message.get("provider") or "").strip()
    external_id = str(message.get("external_id") or "").strip()
    state_dict = message.get("state")
    if provider not in RELAY_PROVIDERS or not external_id or not isinstance(state_dict, dict):
        return True

    async with session_factory() as session:
        user = await session.get(User, owner_id)
        if not user or not user.is_active:
            return False
        stmt = select(Device).where(
            Device.owner_id == owner_id,
            Device.provider == provider,
            Device.external_id == external_id,
        )
        device = await session.scalar(stmt)
        if not device:
            return True
        device.state = dict(state_dict)
        if "online" in message:
            device.online = bool(message["online"])
        device.updated_at = datetime.now(UTC)
        await session.commit()
        await session.refresh(device)
        serialized = DeviceResponse.model_validate(device).model_dump(mode="json")

    await event_bus.publish(
        "device.state_changed",
        {"source": "phone_relay", "device": serialized},
        owner_id=owner_id,
    )
    return True


@router.websocket("/ws/v1/events")
async def events_websocket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
) -> None:
    settings = websocket.app.state.settings
    session_factory = websocket.app.state.session_factory
    event_bus = websocket.app.state.event_bus
    relay_hub: PhoneRelayHub = websocket.app.state.phone_relay_hub

    # Accept token either via query param (?token=...) or Authorization header
    raw_token = token
    if not raw_token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header[7:].strip()

    if not raw_token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        payload = decode_token(raw_token, settings, expected_type="access")
        user_id = str(payload["sub"])
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    async with session_factory() as session:
        user = await session.get(User, user_id)
        if not user or not user.is_active:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()
    conn_id = str(uuid.uuid4())
    send_lock = asyncio.Lock()

    async def send_locked(data: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(data)

    queue = event_bus.subscribe(user_id)
    relay_hub.register_connection(conn_id, send_locked, owner_id=user_id)

    async def writer_loop() -> None:
        while True:
            event_payload = await queue.get()
            await send_locked(event_payload)

    async def reader_loop() -> None:
        while True:
            incoming = await websocket.receive_json()
            if not isinstance(incoming, dict):
                continue
            msg_type = str(incoming.get("type") or "").strip()
            if msg_type == "relay.register_devices":
                still_active = await _handle_relay_register(
                    conn_id=conn_id,
                    owner_id=user_id,
                    raw_devices=incoming.get("devices"),
                    session_factory=session_factory,
                    event_bus=event_bus,
                    relay_hub=relay_hub,
                    send_locked=send_locked,
                )
                if not still_active:
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                    return
            elif msg_type == "relay.state_update":
                still_active = await _handle_relay_state_update(
                    owner_id=user_id,
                    message=incoming,
                    session_factory=session_factory,
                    event_bus=event_bus,
                )
                if not still_active:
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                    return
            elif msg_type == "relay.command_result":
                request_id = str(incoming.get("request_id") or "").strip()
                if request_id:
                    relay_hub.resolve_command_result(
                        request_id,
                        ok=bool(incoming.get("ok", False)),
                        state=incoming.get("state")
                        if isinstance(incoming.get("state"), dict)
                        else None,
                        error=str(incoming["error"]) if incoming.get("error") else None,
                        conn_id=conn_id,
                    )
            elif msg_type == "ping":
                await send_locked(
                    {
                        "event": "pong",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "payload": {},
                    }
                )

    writer_task = asyncio.create_task(writer_loop())
    reader_task = asyncio.create_task(reader_loop())
    try:
        done, pending = await asyncio.wait(
            {writer_task, reader_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for task in done:
            with contextlib.suppress(WebSocketDisconnect, asyncio.CancelledError):
                task.result()
    except WebSocketDisconnect:
        pass
    finally:
        relay_hub.unregister_connection(conn_id)
        event_bus.unsubscribe(queue)
