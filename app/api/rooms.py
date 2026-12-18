from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db_session
from app.models import Room, User
from app.schemas import RoomCreateRequest, RoomResponse
from app.services.device_service import get_owned_room

router = APIRouter(prefix="/api/v1/rooms", tags=["rooms"])


@router.get("", response_model=list[RoomResponse])
async def list_rooms(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[RoomResponse]:
    rooms = (
        await session.scalars(select(Room).where(Room.owner_id == user.id).order_by(Room.name))
    ).all()
    return [RoomResponse.model_validate(r) for r in rooms]


@router.post("", response_model=RoomResponse, status_code=status.HTTP_201_CREATED)
async def create_room(
    body: RoomCreateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> RoomResponse:
    name = body.name.strip()
    existing = await session.scalar(select(Room).where(Room.owner_id == user.id, Room.name == name))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A room with this name already exists.",
        )
    room = Room(owner_id=user.id, name=name, icon=body.icon.strip())
    session.add(room)
    await session.commit()
    await session.refresh(room)
    return RoomResponse.model_validate(room)


@router.get("/{room_id}", response_model=RoomResponse)
async def get_room(
    room_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> RoomResponse:
    return RoomResponse.model_validate(await get_owned_room(session, user.id, room_id))


@router.delete("/{room_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_room(
    room_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    room = await get_owned_room(session, user.id, room_id)
    await session.delete(room)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
