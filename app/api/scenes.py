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
from app.services.device_service import execute_scene, get_owned_scene, validate_scene_actions

router = APIRouter(prefix="/api/v1/scenes", tags=["scenes"])


@router.get("", response_model=list[SceneResponse])
async def list_scenes(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[SceneResponse]:
    scenes = (
        await session.scalars(select(Scene).where(Scene.owner_id == user.id).order_by(Scene.name))
    ).all()
    return [SceneResponse.model_validate(s) for s in scenes]


@router.post("", response_model=SceneResponse, status_code=status.HTTP_201_CREATED)
async def create_scene(
    body: SceneCreateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> SceneResponse:
    name = body.name.strip()
    existing = await session.scalar(
        select(Scene).where(Scene.owner_id == user.id, Scene.name == name)
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A scene with this name already exists.",
        )
    actions = [a.model_dump() for a in body.actions]
    await validate_scene_actions(session, user.id, actions)
    scene = Scene(
        owner_id=user.id,
        name=name,
        icon=body.icon.strip(),
        actions=actions,
    )
    session.add(scene)
    await session.commit()
    await session.refresh(scene)
    return SceneResponse.model_validate(scene)


@router.post("/{scene_id}/execute", response_model=SceneExecuteResponse)
async def run_scene(
    scene_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> SceneExecuteResponse:
    return await execute_scene(session, registry, event_bus, owner_id=user.id, scene_id=scene_id)


@router.delete("/{scene_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_scene(
    scene_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    scene = await get_owned_scene(session, user.id, scene_id)
    await session.delete(scene)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
