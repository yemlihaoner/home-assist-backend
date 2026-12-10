from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import websockets


async def _register_and_get_token(base_url: str) -> str:
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "home@example.com",
                "password": "StrongPassword123!",
                "display_name": "Home Owner",
            },
        )
        assert resp.status_code == 201
        return str(resp.json()["access_token"])


@pytest.mark.asyncio
async def test_devices_commands_and_realtime_websocket(live_server_url: str) -> None:
    token = await _register_and_get_token(live_server_url)
    headers = {"Authorization": f"Bearer {token}"}
    ws_url = live_server_url.replace("http://", "ws://") + f"/ws/v1/events?token={token}"

    async with httpx.AsyncClient(base_url=live_server_url, headers=headers) as client:
        rooms = (await client.get("/api/v1/rooms")).json()
        assert len(rooms) >= 2

        devices = (await client.get("/api/v1/devices")).json()
        hue_light = next(d for d in devices if d["external_id"] == "hue-ble-living-01")
        samsung_tv = next(d for d in devices if d["external_id"] == "samsung-tv-living-01")

        async with websockets.connect(ws_url) as ws:
            # 1. Turn on & dim Hue BLE light
            cmd_resp = await client.post(
                f"/api/v1/devices/{hue_light['id']}/commands",
                json={"capability": "brightness", "action": "set", "params": {"level": 45}},
            )
            assert cmd_resp.status_code == 200
            updated = cmd_resp.json()["device"]
            assert updated["state"]["power"] is True
            assert updated["state"]["brightness"] == 45

            raw_event = await asyncio.wait_for(ws.recv(), timeout=3.0)
            event = json.loads(raw_event)
            assert event["event"] == "device.state_changed"
            assert event["payload"]["device"]["id"] == hue_light["id"]
            assert event["payload"]["device"]["state"]["brightness"] == 45

            # 2. Change Samsung TV volume and source
            vol_resp = await client.post(
                f"/api/v1/devices/{samsung_tv['id']}/commands",
                json={"capability": "audio_volume", "action": "set", "params": {"volume": 35}},
            )
            assert vol_resp.status_code == 200
            assert vol_resp.json()["device"]["state"]["volume"] == 35

            raw_tv_event = await asyncio.wait_for(ws.recv(), timeout=3.0)
            tv_event = json.loads(raw_tv_event)
            assert tv_event["payload"]["device"]["id"] == samsung_tv["id"]
            assert tv_event["payload"]["device"]["state"]["volume"] == 35

        # 3. Unsupported capability on TV returns 400
        bad_cmd = await client.post(
            f"/api/v1/devices/{samsung_tv['id']}/commands",
            json={"capability": "brightness", "action": "set", "params": {"level": 50}},
        )
        assert bad_cmd.status_code == 400
