from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import AdapterRegistry
from app.api.deps import (
    get_adapter_registry,
    get_current_user,
    get_db_session,
    get_event_bus,
)
from app.events import EventBus
from app.models import User
from app.services.alexa_service import handle_alexa_directive

router = APIRouter(prefix="/api/v1/alexa", tags=["alexa"])


@router.post("/directives")
async def alexa_directives(
    body: dict[str, Any],
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> dict[str, Any]:
    return await handle_alexa_directive(session, registry, event_bus, body)
