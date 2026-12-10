from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import AdapterNotFoundError, AdapterRegistry
from app.events import EventBus
from app.models import Device, Room, Scene
from app.schemas import DeviceResponse, SceneExecuteResponse


async def ensure_room(session: AsyncSession, name: str, icon: str = "home") -> Room:
    existing = await session.scalar(select(Room).where(Room.name == name))
    if existing:
        return existing
    room = Room(name=name, icon=icon)
    session.add(room)
    await session.flush()
    return room


async def upsert_discovered_device(
    session: AsyncSession,
    event_bus: EventBus,
    item: Any,
    *,
    publish_events: bool = True,
) -> Device:
    room_id: str | None = None
    if item.room_name:
        icon = "bed" if "bed" in item.room_name.lower() else "weekend"
        room = await ensure_room(session, item.room_name, icon=icon)
        room_id = room.id

    stmt = select(Device).where(
        Device.provider == item.provider,
        Device.external_id == item.external_id,
    )
    existing = await session.scalar(stmt)
    if existing:
        existing.name = item.name
        existing.online = item.online
        existing.capabilities = item.capabilities
        existing.metadata_json = item.metadata
        if existing.room_id is None and room_id is not None:
            existing.room_id = room_id
        device = existing
    else:
        device = Device(
            provider=item.provider,
            external_id=item.external_id,
            name=item.name,
            device_type=item.device_type,
            room_id=room_id,
            online=item.online,
            capabilities=item.capabilities,
            state=item.state,
            metadata_json=item.metadata,
        )
        session.add(device)
        await session.flush()
        if publish_events:
            await event_bus.publish(
                "device.discovered",
                DeviceResponse.model_validate(device).model_dump(mode="json"),
            )
    return device


async def sync_discovered_devices(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    publish_events: bool = True,
) -> list[Device]:
    discovered = await registry.discover_all()
    synced: list[Device] = []

    for item in discovered:
        synced.append(
            await upsert_discovered_device(
                session,
                event_bus,
                item,
                publish_events=publish_events,
            )
        )

    await session.commit()
    for dev in synced:
        await session.refresh(dev)
    return synced


async def execute_device_command(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    *,
    device_id: str,
    capability: str,
    action: str,
    params: dict[str, Any],
    source: str = "api",
) -> Device:
    device = await session.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found.")
    if capability not in device.capabilities:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Device '{device.name}' does not support capability '{capability}'.",
        )

    try:
        updated_state = await registry.execute_command(
            provider_name=device.provider,
            external_id=device.external_id,
            current_state=dict(device.state or {}),
            capability=capability,
            action=action,
            params=params,
        )
    except (AdapterNotFoundError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    device.state = updated_state
    device.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(device)

    await event_bus.publish(
        "device.state_changed",
        {
            "source": source,
            "device": DeviceResponse.model_validate(device).model_dump(mode="json"),
        },
    )
    return device


async def execute_scene(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    *,
    scene_id: str,
) -> SceneExecuteResponse:
    scene = await session.get(Scene, scene_id)
    if not scene:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scene not found.")

    updated_devices: list[DeviceResponse] = []
    for action_item in scene.actions:
        device = await execute_device_command(
            session,
            registry,
            event_bus,
            device_id=action_item["device_id"],
            capability=action_item["capability"],
            action=action_item["action"],
            params=action_item.get("params", {}),
            source=f"scene:{scene.id}",
        )
        updated_devices.append(DeviceResponse.model_validate(device))

    await event_bus.publish(
        "scene.executed",
        {"scene_id": scene.id, "name": scene.name, "executed_actions": len(updated_devices)},
    )
    return SceneExecuteResponse(
        scene_id=scene.id,
        executed_actions=len(updated_devices),
        updated_devices=updated_devices,
    )
