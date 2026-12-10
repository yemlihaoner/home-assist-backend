from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db_session
from app.models import Room, User
from app.schemas import RoomCreateRequest, RoomResponse

router = APIRouter(prefix="/api/v1/rooms", tags=["rooms"])


@router.get("", response_model=list[RoomResponse])
async def list_rooms(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[RoomResponse]:
    rooms = (await session.scalars(select(Room).order_by(Room.name))).all()
    return [RoomResponse.model_validate(r) for r in rooms]


@router.post("", response_model=RoomResponse, status_code=status.HTTP_201_CREATED)
async def create_room(
    body: RoomCreateRequest,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> RoomResponse:
    existing = await session.scalar(select(Room).where(Room.name == body.name.strip()))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A room with this name already exists.",
        )
    room = Room(name=body.name.strip(), icon=body.icon.strip())
    session.add(room)
    await session.commit()
    await session.refresh(room)
    return RoomResponse.model_validate(room)
