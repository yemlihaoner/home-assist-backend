from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.phone_relay_adapter import PhoneRelayHub
from app.adapters.registry import AdapterRegistry
from app.api.deps import (
    get_adapter_registry,
    get_app_settings,
    get_current_user,
    get_db_session,
    get_event_bus,
    get_phone_relay_hub,
)
from app.config import Settings
from app.events import EventBus
from app.models import Device, IntegrationCredential, Scene, User
from app.schemas import AlexaStatusResponse
from app.services.alexa_service import filter_discoverable_devices, handle_alexa_directive

router = APIRouter(prefix="/api/v1/alexa", tags=["alexa"])


@router.post("/directives")
async def alexa_directives(
    body: dict[str, Any],
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    return await handle_alexa_directive(
        session,
        registry,
        event_bus,
        body,
        owner_id=user.id,
        settings=settings,
    )


@router.get("/status", response_model=AlexaStatusResponse)
async def alexa_status(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    relay_hub: PhoneRelayHub = Depends(get_phone_relay_hub),
    settings: Settings = Depends(get_app_settings),
) -> AlexaStatusResponse:
    all_devices = list(
        (await session.scalars(select(Device).where(Device.owner_id == user.id))).all()
    )
    discoverable = filter_discoverable_devices(all_devices)
    scenes = list((await session.scalars(select(Scene).where(Scene.owner_id == user.id))).all())
    grant = await session.scalar(
        select(IntegrationCredential).where(
            IntegrationCredential.owner_id == user.id,
            IntegrationCredential.provider == "alexa:grant",
        )
    )
    conn_count = relay_hub.connection_count_for(user.id)
    return AlexaStatusResponse(
        relay_connected=conn_count > 0,
        relay_connections=conn_count,
        relay_device_count=relay_hub.registered_device_count_for(user.id),
        discoverable_devices=len(discoverable),
        discoverable_scenes=len(scenes),
        accept_grant_linked=grant is not None,
        alexa_client_id=settings.alexa_client_id,
    )
