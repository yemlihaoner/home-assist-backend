from __future__ import annotations

import httpx
import pytest


@pytest.mark.asyncio
async def test_create_and_execute_movie_night_scene(client: httpx.AsyncClient) -> None:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "scene@example.com",
            "password": "StrongPassword123!",
            "display_name": "Scene User",
        },
    )
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    devices = (await client.get("/api/v1/devices", headers=headers)).json()
    hue = next(d for d in devices if d["external_id"] == "hue-ble-living-01")
    tv = next(d for d in devices if d["external_id"] == "samsung-tv-living-01")

    create_resp = await client.post(
        "/api/v1/scenes",
        headers=headers,
        json={
            "name": "Movie Night",
            "icon": "movie",
            "actions": [
                {
                    "device_id": hue["id"],
                    "capability": "brightness",
                    "action": "set",
                    "params": {"level": 15},
                },
                {
                    "device_id": tv["id"],
                    "capability": "media_source",
                    "action": "select",
                    "params": {"source": "Netflix"},
                },
            ],
        },
    )
    assert create_resp.status_code == 201
    scene_id = create_resp.json()["id"]

    exec_resp = await client.post(f"/api/v1/scenes/{scene_id}/execute", headers=headers)
    assert exec_resp.status_code == 200
    body = exec_resp.json()
    assert body["executed_actions"] == 2

    updated_hue = (await client.get(f"/api/v1/devices/{hue['id']}", headers=headers)).json()
    updated_tv = (await client.get(f"/api/v1/devices/{tv['id']}", headers=headers)).json()
    assert updated_hue["state"]["brightness"] == 15
    assert updated_hue["state"]["power"] is True
    assert updated_tv["state"]["source"] == "Netflix"
    assert updated_tv["state"]["power"] is True
