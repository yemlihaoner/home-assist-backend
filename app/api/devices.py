from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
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
    SamsungTvAddRequest,
)
from app.services.device_service import (
    execute_device_command,
    sync_discovered_devices,
    upsert_discovered_device,
)

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


@router.get("", response_model=list[DeviceResponse])
async def list_devices(
    room_id: str | None = None,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[DeviceResponse]:
    stmt = select(Device).order_by(Device.name)
    if room_id:
        stmt = stmt.where(Device.room_id == room_id)
    devices = (await session.scalars(stmt)).all()
    return [DeviceResponse.model_validate(d) for d in devices]


@router.post("/discover", response_model=list[DeviceResponse])
async def discover_devices(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> list[DeviceResponse]:
    devices = await sync_discovered_devices(session, registry, event_bus)
    return [DeviceResponse.model_validate(d) for d in devices]


@router.post(
    "/samsung-tv",
    response_model=DeviceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_samsung_tv(
    body: SamsungTvAddRequest,
    _: User = Depends(get_current_user),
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
        discovered = await adapter.register_tv(
            host=body.host,
            mac=body.mac,
            name=body.name,
            room_name=body.room_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    device = await upsert_discovered_device(session, event_bus, discovered)
    await session.commit()
    await session.refresh(device)
    return DeviceResponse.model_validate(device)


@router.get("/{device_id}", response_model=DeviceResponse)
async def get_device(
    device_id: str,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> DeviceResponse:
    device = await session.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found.")
    return DeviceResponse.model_validate(device)


@router.post("/{device_id}/commands", response_model=DeviceCommandResponse)
async def send_command(
    device_id: str,
    body: DeviceCommandRequest,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> DeviceCommandResponse:
    device = await execute_device_command(
        session,
        registry,
        event_bus,
        device_id=device_id,
        capability=body.capability,
        action=body.action,
        params=body.params,
        source="mobile_api",
    )
    return DeviceCommandResponse(device=DeviceResponse.model_validate(device), accepted=True)
