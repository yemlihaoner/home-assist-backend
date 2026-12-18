from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import AdapterNotFoundError, AdapterRegistry
from app.adapters.samsung_tv_adapter import SamsungTvAdapter
from app.api.deps import (
    get_adapter_registry,
    get_current_user,
    get_db_session,
    get_event_bus,
)
from app.events import EventBus
from app.models import Device, User
from app.schemas import (
    DeviceCommandRequest,
    DeviceCommandResponse,
    DeviceResponse,
    DeviceUpdateRequest,
    SamsungTvAddRequest,
)
from app.services.device_service import (
    execute_device_command,
    get_owned_device,
    get_owned_room,
    sync_discovered_devices,
    upsert_discovered_device,
)
from app.tenancy import owner_context

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


@router.get("", response_model=list[DeviceResponse])
async def list_devices(
    room_id: str | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[DeviceResponse]:
    stmt = select(Device).where(Device.owner_id == user.id).order_by(Device.name)
    if room_id:
        stmt = stmt.where(Device.room_id == room_id)
    devices = (await session.scalars(stmt)).all()
    return [DeviceResponse.model_validate(d) for d in devices]


@router.post("/discover", response_model=list[DeviceResponse])
async def discover_devices(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> list[DeviceResponse]:
    devices = await sync_discovered_devices(session, registry, event_bus, owner_id=user.id)
    return [DeviceResponse.model_validate(d) for d in devices]


@router.post(
    "/samsung-tv",
    response_model=DeviceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_samsung_tv(
    body: SamsungTvAddRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> DeviceResponse:
    try:
        adapter = registry.get("samsung_tv")
    except AdapterNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Samsung TV adapter is not enabled on this hub.",
        ) from exc
    if not isinstance(adapter, SamsungTvAdapter):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Registered samsung_tv adapter does not support pairing.",
        )

    try:
        with owner_context(user.id):
            discovered = await adapter.register_tv(
                host=body.host,
                mac=body.mac,
                name=body.name,
                room_name=body.room_name,
            )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    device = await upsert_discovered_device(session, event_bus, discovered, owner_id=user.id)
    await session.commit()
    await session.refresh(device)
    return DeviceResponse.model_validate(device)


@router.get("/{device_id}", response_model=DeviceResponse)
async def get_device(
    device_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> DeviceResponse:
    device = await get_owned_device(session, user.id, device_id)
    return DeviceResponse.model_validate(device)


@router.patch("/{device_id}", response_model=DeviceResponse)
async def update_device(
    device_id: str,
    body: DeviceUpdateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> DeviceResponse:
    device = await get_owned_device(session, user.id, device_id)
    fields = body.model_fields_set
    if "name" in fields and body.name is not None:
        device.name = body.name.strip()
    if "room_id" in fields:
        if body.room_id is None:
            device.room_id = None
        else:
            room = await get_owned_room(session, user.id, body.room_id)
            device.room_id = room.id
    await session.commit()
    await session.refresh(device)
    return DeviceResponse.model_validate(device)


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(
    device_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    device = await get_owned_device(session, user.id, device_id)
    await session.delete(device)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{device_id}/commands", response_model=DeviceCommandResponse)
async def send_command(
    device_id: str,
    body: DeviceCommandRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> DeviceCommandResponse:
    device = await execute_device_command(
        session,
        registry,
        event_bus,
        owner_id=user.id,
        device_id=device_id,
        capability=body.capability,
        action=body.action,
        params=body.params,
        source="mobile_api",
    )
    return DeviceCommandResponse(device=DeviceResponse.model_validate(device), accepted=True)
