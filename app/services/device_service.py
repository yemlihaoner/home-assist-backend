from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import DeviceAdapter, DiscoveredDevice
from app.adapters.registry import AdapterNotFoundError, AdapterRegistry
from app.events import EventBus
from app.models import Device, Room, Scene
from app.schemas import DeviceResponse, SceneExecuteResponse
from app.tenancy import owner_context


def _not_found(kind: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{kind} not found.")


async def get_owned_device(session: AsyncSession, owner_id: str, device_id: str) -> Device:
    """Fetch a device owned by ``owner_id``; other users' devices are indistinguishable from 404."""
    device = await session.scalar(
        select(Device).where(Device.id == device_id, Device.owner_id == owner_id)
    )
    if device is None:
        raise _not_found("Device")
    return device


async def get_owned_room(session: AsyncSession, owner_id: str, room_id: str) -> Room:
    room = await session.scalar(select(Room).where(Room.id == room_id, Room.owner_id == owner_id))
    if room is None:
        raise _not_found("Room")
    return room


async def get_owned_scene(session: AsyncSession, owner_id: str, scene_id: str) -> Scene:
    scene = await session.scalar(
        select(Scene).where(Scene.id == scene_id, Scene.owner_id == owner_id)
    )
    if scene is None:
        raise _not_found("Scene")
    return scene


async def ensure_room(session: AsyncSession, owner_id: str, name: str, icon: str = "home") -> Room:
    existing = await session.scalar(
        select(Room).where(Room.owner_id == owner_id, Room.name == name)
    )
    if existing:
        return existing
    room = Room(owner_id=owner_id, name=name, icon=icon)
    session.add(room)
    await session.flush()
    return room


async def upsert_discovered_device(
    session: AsyncSession,
    event_bus: EventBus,
    item: Any,
    *,
    owner_id: str,
    publish_events: bool = True,
) -> Device:
    if not owner_id:
        raise ValueError("owner_id is required to upsert a device.")
    room_id: str | None = None
    if item.room_name:
        icon = "bed" if "bed" in item.room_name.lower() else "weekend"
        room = await ensure_room(session, owner_id, item.room_name, icon=icon)
        room_id = room.id

    stmt = select(Device).where(
        Device.owner_id == owner_id,
        Device.provider == item.provider,
        Device.external_id == item.external_id,
    )
    existing = await session.scalar(stmt)
    if existing:
        existing.name = item.name
        existing.online = item.online
        existing.capabilities = list(item.capabilities)
        existing.metadata_json = copy.deepcopy(item.metadata)
        if existing.room_id is None and room_id is not None:
            existing.room_id = room_id
        device = existing
    else:
        # Deep-copy adapter-provided structures so catalog objects shared across users
        # (e.g. the mock adapter) are never aliased between tenants.
        device = Device(
            owner_id=owner_id,
            provider=item.provider,
            external_id=item.external_id,
            name=item.name,
            device_type=item.device_type,
            room_id=room_id,
            online=item.online,
            capabilities=list(item.capabilities),
            state=copy.deepcopy(item.state),
            metadata_json=copy.deepcopy(item.metadata),
        )
        session.add(device)
        await session.flush()
        if publish_events:
            await event_bus.publish(
                "device.discovered",
                DeviceResponse.model_validate(device).model_dump(mode="json"),
                owner_id=owner_id,
            )
    return device


async def _upsert_all(
    session: AsyncSession,
    event_bus: EventBus,
    discovered: list[DiscoveredDevice],
    *,
    owner_id: str,
    publish_events: bool,
) -> list[Device]:
    synced: list[Device] = []
    for item in discovered:
        synced.append(
            await upsert_discovered_device(
                session,
                event_bus,
                item,
                owner_id=owner_id,
                publish_events=publish_events,
            )
        )
    await session.commit()
    for dev in synced:
        await session.refresh(dev)
    return synced


async def sync_discovered_devices(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    *,
    owner_id: str,
    publish_events: bool = True,
) -> list[Device]:
    """Run discovery on all adapters and assign every discovered device to ``owner_id``."""
    with owner_context(owner_id):
        discovered = await registry.discover_all()
    return await _upsert_all(
        session, event_bus, discovered, owner_id=owner_id, publish_events=publish_events
    )


async def seed_mock_devices_for_user(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    *,
    owner_id: str,
) -> list[Device]:
    """Seed the deterministic mock catalog for a single user (no-op if mock adapter disabled)."""
    try:
        adapter: DeviceAdapter = registry.get("mock")
    except AdapterNotFoundError:
        return []
    discovered = await adapter.discover()
    return await _upsert_all(
        session, event_bus, discovered, owner_id=owner_id, publish_events=False
    )


async def execute_device_command(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    *,
    owner_id: str,
    device_id: str,
    capability: str,
    action: str,
    params: dict[str, Any],
    source: str = "api",
) -> Device:
    device = await get_owned_device(session, owner_id, device_id)
    if capability not in device.capabilities:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Device '{device.name}' does not support capability '{capability}'.",
        )

    try:
        with owner_context(owner_id):
            updated_state = await registry.execute_command(
                provider_name=device.provider,
                external_id=device.external_id,
                current_state=dict(device.state or {}),
                capability=capability,
                action=action,
                params=params,
                owner_id=owner_id,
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
        owner_id=owner_id,
    )
    return device


async def validate_scene_actions(
    session: AsyncSession, owner_id: str, actions: list[dict[str, Any]]
) -> None:
    """Reject scene actions referencing devices the user does not own (reported as 404)."""
    device_ids = {str(a.get("device_id")) for a in actions}
    if not device_ids:
        return
    owned = set(
        (
            await session.scalars(
                select(Device.id).where(Device.owner_id == owner_id, Device.id.in_(device_ids))
            )
        ).all()
    )
    missing = device_ids - owned
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Scene references a device that was not found.",
        )


async def execute_scene(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    *,
    owner_id: str,
    scene_id: str,
) -> SceneExecuteResponse:
    scene = await get_owned_scene(session, owner_id, scene_id)
    # Re-validate at execution time in case devices were removed/reassigned since creation.
    await validate_scene_actions(session, owner_id, list(scene.actions))

    updated_devices: list[DeviceResponse] = []
    for action_item in scene.actions:
        device = await execute_device_command(
            session,
            registry,
            event_bus,
            owner_id=owner_id,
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
        owner_id=owner_id,
    )
    return SceneExecuteResponse(
        scene_id=scene.id,
        executed_actions=len(updated_devices),
        updated_devices=updated_devices,
    )
