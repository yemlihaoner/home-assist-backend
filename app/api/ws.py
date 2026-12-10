from __future__ import annotations

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect, status

from app.models import User
from app.security import decode_token

router = APIRouter(tags=["realtime"])


@router.websocket("/ws/v1/events")
async def events_websocket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
) -> None:
    settings = websocket.app.state.settings
    session_factory = websocket.app.state.session_factory
    event_bus = websocket.app.state.event_bus

    # Accept token either via query param (?token=...) or Authorization header
    raw_token = token
    if not raw_token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header[7:].strip()

    if not raw_token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        payload = decode_token(raw_token, settings, expected_type="access")
        user_id = str(payload["sub"])
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    async with session_factory() as session:
        user = await session.get(User, user_id)
        if not user or not user.is_active:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()
    queue = event_bus.subscribe()
    try:
        while True:
            event_payload = await queue.get()
            await websocket.send_json(event_payload)
    except WebSocketDisconnect:
        pass
    finally:
        event_bus.unsubscribe(queue)
