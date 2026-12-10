from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import AdapterRegistry
from app.api.deps import (
    get_adapter_registry,
    get_current_user,
    get_db_session,
    get_event_bus,
)
from app.events import EventBus
from app.models import Scene, User
from app.schemas import SceneCreateRequest, SceneExecuteResponse, SceneResponse
from app.services.device_service import execute_scene

router = APIRouter(prefix="/api/v1/scenes", tags=["scenes"])


@router.get("", response_model=list[SceneResponse])
async def list_scenes(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[SceneResponse]:
    scenes = (await session.scalars(select(Scene).order_by(Scene.name))).all()
    return [SceneResponse.model_validate(s) for s in scenes]


@router.post("", response_model=SceneResponse, status_code=status.HTTP_201_CREATED)
async def create_scene(
    body: SceneCreateRequest,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> SceneResponse:
    existing = await session.scalar(select(Scene).where(Scene.name == body.name.strip()))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A scene with this name already exists.",
        )
    scene = Scene(
        name=body.name.strip(),
        icon=body.icon.strip(),
        actions=[a.model_dump() for a in body.actions],
    )
    session.add(scene)
    await session.commit()
    await session.refresh(scene)
    return SceneResponse.model_validate(scene)


@router.post("/{scene_id}/execute", response_model=SceneExecuteResponse)
async def run_scene(
    scene_id: str,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> SceneExecuteResponse:
    return await execute_scene(session, registry, event_bus, scene_id=scene_id)


@router.delete("/{scene_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_scene(
    scene_id: str,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    scene = await session.get(Scene, scene_id)
    if not scene:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scene not found.")
    await session.delete(scene)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
