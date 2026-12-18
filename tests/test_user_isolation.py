from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import websockets
from fastapi.routing import APIRoute
from sqlalchemy import select, update
from websockets.exceptions import ConnectionClosed, InvalidStatus

from alexa_lambda.handler import lambda_handler
from app.adapters.hue_ble_adapter import (
    HUE_ADVERTISING_SERVICE_UUID,
    HUE_BRIGHTNESS_CHAR_UUID,
    HUE_POWER_CHAR_UUID,
    BleScannedDevice,
    HueBleAdapter,
    percent_to_hue_brightness,
)
from app.adapters.phone_relay_adapter import PhoneRelayHub
from app.adapters.samsung_tv_adapter import SamsungTvAdapter, SamsungTvInfo
from app.api.deps import get_current_user
from app.config import Settings
from app.main import create_app
from app.models import IntegrationCredential, User
from app.security import create_token
from tests.test_passkeys import _VirtualAuthenticator


async def _register(
    client: httpx.AsyncClient, email: str, display_name: str = "User"
) -> tuple[str, dict[str, str], str]:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "StrongPassword123!",
            "display_name": display_name,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    token = str(body["access_token"])
    return token, {"Authorization": f"Bearer {token}"}, str(body["user"]["id"])


async def _assert_no_ws_message(ws: Any, timeout: float = 0.25) -> None:
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
    except TimeoutError:
        return
    raise AssertionError(f"Expected no WebSocket message, but received: {raw}")


@pytest.mark.asyncio
async def test_unauthenticated_and_inactive_users_rejected(
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'authz.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            for method, path in [
                ("GET", "/api/v1/auth/me"),
                ("GET", "/api/v1/rooms"),
                ("POST", "/api/v1/rooms"),
                ("GET", "/api/v1/rooms/nonexistent"),
                ("DELETE", "/api/v1/rooms/nonexistent"),
                ("GET", "/api/v1/devices"),
                ("POST", "/api/v1/devices/discover"),
                ("GET", "/api/v1/devices/nonexistent"),
                ("PATCH", "/api/v1/devices/nonexistent"),
                ("DELETE", "/api/v1/devices/nonexistent"),
                ("POST", "/api/v1/devices/nonexistent/commands"),
                ("GET", "/api/v1/scenes"),
                ("POST", "/api/v1/scenes"),
                ("POST", "/api/v1/scenes/nonexistent/execute"),
                ("DELETE", "/api/v1/scenes/nonexistent"),
                ("GET", "/api/v1/alexa/status"),
                ("POST", "/api/v1/alexa/directives"),
            ]:
                resp = await ac.request(method, path)
                assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"

            _, headers, user_id = await _register(ac, "inactive@example.com")
            # Refresh token must not be accepted as an access token
            refresh = create_token(
                subject=user_id,
                token_type="refresh",
                settings=settings,
                expires_delta=timedelta(minutes=5),
            )
            assert (
                await ac.get("/api/v1/devices", headers={"Authorization": f"Bearer {refresh}"})
            ).status_code == 401

            # Deactivating user immediately invalidates existing access tokens
            async with app.state.session_factory() as session:
                await session.execute(
                    update(User).where(User.id == user_id).values(is_active=False)
                )
                await session.commit()

            assert (await ac.get("/api/v1/devices", headers=headers)).status_code == 401
            assert (await ac.get("/api/v1/auth/me", headers=headers)).status_code == 401


@pytest.mark.asyncio
async def test_devices_rooms_and_scenes_strictly_isolated(client: httpx.AsyncClient) -> None:
    _, headers_a, _ = await _register(client, "alice@example.com", "Alice")
    _, headers_b, _ = await _register(client, "bob@example.com", "Bob")

    # 1. Both users receive independent seeded mock catalogs with distinct IDs
    devices_a = (await client.get("/api/v1/devices", headers=headers_a)).json()
    devices_b = (await client.get("/api/v1/devices", headers=headers_b)).json()
    assert len(devices_a) == 3
    assert len(devices_b) == 3
    assert {d["id"] for d in devices_a}.isdisjoint({d["id"] for d in devices_b})

    hue_a = next(d for d in devices_a if d["external_id"] == "hue-ble-living-01")
    hue_b = next(d for d in devices_b if d["external_id"] == "hue-ble-living-01")

    # Mutating Alice's device must not affect Bob's device
    cmd_a = await client.post(
        f"/api/v1/devices/{hue_a['id']}/commands",
        headers=headers_a,
        json={"capability": "brightness", "action": "set", "params": {"level": 12}},
    )
    assert cmd_a.status_code == 200
    hue_b_after = (await client.get(f"/api/v1/devices/{hue_b['id']}", headers=headers_b)).json()
    assert hue_b_after["state"]["brightness"] == 80
    assert hue_b_after["state"]["power"] is False

    # 2. Bob cannot read, update, delete, or control Alice's device (all 404)
    assert (
        await client.get(f"/api/v1/devices/{hue_a['id']}", headers=headers_b)
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/v1/devices/{hue_a['id']}",
            headers=headers_b,
            json={"name": "Pwned"},
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/devices/{hue_a['id']}/commands",
            headers=headers_b,
            json={"capability": "power", "action": "turn_off", "params": {}},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/devices/{hue_a['id']}", headers=headers_b)
    ).status_code == 404

    # Blank device name rejected
    assert (
        await client.patch(
            f"/api/v1/devices/{hue_a['id']}",
            headers=headers_a,
            json={"name": "   "},
        )
    ).status_code == 422

    # 3. Rooms: duplicate names allowed across users, cross-user access returns 404
    room_a_resp = await client.post(
        "/api/v1/rooms", headers=headers_a, json={"name": "Office", "icon": "desk"}
    )
    room_b_resp = await client.post(
        "/api/v1/rooms", headers=headers_b, json={"name": "Office", "icon": "desk"}
    )
    assert room_a_resp.status_code == 201
    assert room_b_resp.status_code == 201
    room_a_id = room_a_resp.json()["id"]
    assert room_a_id != room_b_resp.json()["id"]

    assert (await client.get(f"/api/v1/rooms/{room_a_id}", headers=headers_b)).status_code == 404
    assert (await client.delete(f"/api/v1/rooms/{room_a_id}", headers=headers_b)).status_code == 404

    # Bob cannot assign his device into Alice's room or list devices by Alice's room_id
    assert (
        await client.patch(
            f"/api/v1/devices/{hue_b['id']}",
            headers=headers_b,
            json={"room_id": room_a_id},
        )
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/devices?room_id={room_a_id}", headers=headers_b)
    ).json() == []

    # Alice can move her device into her room, then delete the room (device.room_id becomes None)
    moved = await client.patch(
        f"/api/v1/devices/{hue_a['id']}",
        headers=headers_a,
        json={"room_id": room_a_id, "name": "Alice Desk Light"},
    )
    assert moved.status_code == 200
    assert moved.json()["room_id"] == room_a_id
    assert moved.json()["name"] == "Alice Desk Light"

    assert (await client.delete(f"/api/v1/rooms/{room_a_id}", headers=headers_a)).status_code == 204
    hue_a_after_del = (await client.get(f"/api/v1/devices/{hue_a['id']}", headers=headers_a)).json()
    assert hue_a_after_del["room_id"] is None

    # 4. Scenes: cannot reference another user's device (alone or mixed), cannot see/execute/delete another's scene
    bad_scene = await client.post(
        "/api/v1/scenes",
        headers=headers_b,
        json={
            "name": "Hijack",
            "actions": [
                {
                    "device_id": hue_a["id"],
                    "capability": "power",
                    "action": "turn_off",
                    "params": {},
                }
            ],
        },
    )
    assert bad_scene.status_code == 404

    mixed_scene = await client.post(
        "/api/v1/scenes",
        headers=headers_b,
        json={
            "name": "Mixed Hijack",
            "actions": [
                {
                    "device_id": hue_b["id"],
                    "capability": "power",
                    "action": "turn_on",
                    "params": {},
                },
                {
                    "device_id": hue_a["id"],
                    "capability": "power",
                    "action": "turn_off",
                    "params": {},
                },
            ],
        },
    )
    assert mixed_scene.status_code == 404
    assert (await client.get("/api/v1/scenes", headers=headers_b)).json() == []

    # Deleting Alice's device must not affect Bob's device sharing the same external_id
    other_a = next(d for d in devices_a if d["external_id"] == "hue-ble-bedroom-01")
    other_b = next(d for d in devices_b if d["external_id"] == "hue-ble-bedroom-01")
    assert (
        await client.delete(f"/api/v1/devices/{other_a['id']}", headers=headers_a)
    ).status_code == 204
    assert (
        await client.get(f"/api/v1/devices/{other_b['id']}", headers=headers_b)
    ).status_code == 200

    scene_a = await client.post(
        "/api/v1/scenes",
        headers=headers_a,
        json={
            "name": "Night Mode",
            "actions": [
                {
                    "device_id": hue_a["id"],
                    "capability": "power",
                    "action": "turn_off",
                    "params": {},
                }
            ],
        },
    )
    assert scene_a.status_code == 201
    scene_a_id = scene_a.json()["id"]

    # Same scene name allowed for Bob
    scene_b = await client.post(
        "/api/v1/scenes",
        headers=headers_b,
        json={"name": "Night Mode", "actions": []},
    )
    assert scene_b.status_code == 201
    assert [s["id"] for s in (await client.get("/api/v1/scenes", headers=headers_b)).json()] == [
        scene_b.json()["id"]
    ]

    assert (
        await client.post(f"/api/v1/scenes/{scene_a_id}/execute", headers=headers_b)
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/scenes/{scene_a_id}", headers=headers_b)
    ).status_code == 404


@pytest.mark.asyncio
async def test_websocket_events_and_phone_relay_isolation(live_server_url: str) -> None:
    ws_base = live_server_url.replace("http://", "ws://")

    # Missing/invalid WS token rejected before accept
    with pytest.raises((InvalidStatus, websockets.exceptions.WebSocketException)):
        async with websockets.connect(f"{ws_base}/ws/v1/events"):
            pass

    async with httpx.AsyncClient(base_url=live_server_url) as client:
        token_a, headers_a, _ = await _register(client, "ws-alice@example.com", "Alice")
        token_b, headers_b, _ = await _register(client, "ws-bob@example.com", "Bob")

        hue_a = next(
            d
            for d in (await client.get("/api/v1/devices", headers=headers_a)).json()
            if d["external_id"] == "hue-ble-living-01"
        )

        async with (
            websockets.connect(f"{ws_base}/ws/v1/events?token={token_a}") as ws_a,
            websockets.connect(f"{ws_base}/ws/v1/events?token={token_b}") as ws_b,
        ):
            # 1. EventBus: Alice's device change is delivered only to Alice
            await client.post(
                f"/api/v1/devices/{hue_a['id']}/commands",
                headers=headers_a,
                json={"capability": "power", "action": "turn_on", "params": {}},
            )
            ev_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
            assert ev_a["event"] == "device.state_changed"
            assert ev_a["payload"]["device"]["id"] == hue_a["id"]
            await _assert_no_ws_message(ws_b)

            # 2. Both register a phone_ble bulb with the SAME external_id
            shared_ext = "AA:BB:CC:DD:EE:99"
            reg_msg = json.dumps(
                {
                    "type": "relay.register_devices",
                    "devices": [
                        {
                            "provider": "phone_ble",
                            "external_id": shared_ext,
                            "name": "Shared MAC Bulb",
                            "device_type": "light",
                            "online": True,
                            "capabilities": ["power", "brightness"],
                            "state": {"power": False, "brightness": 50},
                        }
                    ],
                }
            )
            await ws_a.send(reg_msg)
            await ws_b.send(reg_msg)
            ack_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
            ack_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=3.0))
            bulb_a_id = ack_a["payload"]["mappings"][0]["hub_device_id"]
            bulb_b_id = ack_b["payload"]["mappings"][0]["hub_device_id"]
            assert bulb_a_id != bulb_b_id

            # 3. Command to Alice's bulb goes only to Alice's WS; Bob cannot spoof result
            cmd_task = asyncio.create_task(
                client.post(
                    f"/api/v1/devices/{bulb_a_id}/commands",
                    headers=headers_a,
                    json={"capability": "brightness", "action": "set", "params": {"level": 77}},
                )
            )
            relayed_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
            assert relayed_a["event"] == "relay.command"
            req_id = relayed_a["payload"]["request_id"]
            await _assert_no_ws_message(ws_b)

            # Bob attempts to spoof relay.command_result with Alice's request_id
            await ws_b.send(
                json.dumps(
                    {
                        "type": "relay.command_result",
                        "request_id": req_id,
                        "ok": True,
                        "state": {"power": True, "brightness": 1},
                    }
                )
            )
            await asyncio.sleep(0.1)
            assert not cmd_task.done(), "Bob's spoofed relay result must be ignored"

            # Alice resolves her own command
            await ws_a.send(
                json.dumps(
                    {
                        "type": "relay.command_result",
                        "request_id": req_id,
                        "ok": True,
                        "state": {"power": True, "brightness": 77},
                    }
                )
            )
            cmd_resp = await asyncio.wait_for(cmd_task, timeout=3.0)
            assert cmd_resp.status_code == 200
            assert cmd_resp.json()["device"]["state"]["brightness"] == 77
            # Drain Alice's device.state_changed
            _ = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
            await _assert_no_ws_message(ws_b)

            # 4. Bob's relay.state_update for the shared external_id only updates Bob's device
            await ws_b.send(
                json.dumps(
                    {
                        "type": "relay.state_update",
                        "provider": "phone_ble",
                        "external_id": shared_ext,
                        "state": {"power": True, "brightness": 9},
                    }
                )
            )
            ev_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=3.0))
            assert ev_b["payload"]["device"]["id"] == bulb_b_id
            assert ev_b["payload"]["device"]["state"]["brightness"] == 9
            await _assert_no_ws_message(ws_a)

            bulb_a_state = (
                await client.get(f"/api/v1/devices/{bulb_a_id}", headers=headers_a)
            ).json()["state"]
            assert bulb_a_state["brightness"] == 77

        # 5. If only Bob is connected, Alice's relay command must fail (502), never hit Bob
        async with websockets.connect(f"{ws_base}/ws/v1/events?token={token_b}") as ws_b_only:
            await asyncio.sleep(0.1)
            offline = await client.post(
                f"/api/v1/devices/{bulb_a_id}/commands",
                headers=headers_a,
                json={"capability": "power", "action": "turn_off", "params": {}},
            )
            assert offline.status_code == 502
            await _assert_no_ws_message(ws_b_only)


@pytest.mark.asyncio
async def test_alexa_directives_and_status_isolation(live_server_url: str) -> None:
    ws_base = live_server_url.replace("http://", "ws://")
    async with httpx.AsyncClient(base_url=live_server_url) as client:
        token_a, headers_a, _ = await _register(client, "alexa-a@example.com", "Alice")
        _, headers_b, _ = await _register(client, "alexa-b@example.com", "Bob")

        hue_a = next(
            d
            for d in (await client.get("/api/v1/devices", headers=headers_a)).json()
            if d["external_id"] == "hue-ble-living-01"
        )
        scene_a = (
            await client.post(
                "/api/v1/scenes",
                headers=headers_a,
                json={
                    "name": "Alice Evening",
                    "actions": [
                        {
                            "device_id": hue_a["id"],
                            "capability": "power",
                            "action": "turn_on",
                            "params": {},
                        }
                    ],
                },
            )
        ).json()

        async with websockets.connect(f"{ws_base}/ws/v1/events?token={token_a}") as ws_a:
            await ws_a.send(
                json.dumps(
                    {
                        "type": "relay.register_devices",
                        "devices": [
                            {
                                "provider": "phone_ble",
                                "external_id": "11:22:33:44:55:66",
                                "name": "Alice Relay Lamp",
                                "device_type": "light",
                                "capabilities": ["power"],
                                "state": {"power": False},
                            }
                        ],
                    }
                )
            )
            await asyncio.wait_for(ws_a.recv(), timeout=3.0)

            # AcceptGrant for Alice only
            grant = await client.post(
                "/api/v1/alexa/directives",
                headers=headers_a,
                json={
                    "directive": {
                        "header": {
                            "namespace": "Alexa.Authorization",
                            "name": "AcceptGrant",
                            "payloadVersion": "3",
                            "messageId": "g-1",
                        },
                        "payload": {"grant": {"code": "ALICE-CODE"}},
                    }
                },
            )
            assert grant.json()["event"]["header"]["name"] == "AcceptGrant.Response"

            st_a = (await client.get("/api/v1/alexa/status", headers=headers_a)).json()
            st_b = (await client.get("/api/v1/alexa/status", headers=headers_b)).json()
            assert st_a["accept_grant_linked"] is True
            assert st_a["relay_connected"] is True
            assert st_a["relay_connections"] == 1
            assert st_a["relay_device_count"] == 1
            assert st_a["discoverable_scenes"] == 1

            assert st_b["accept_grant_linked"] is False
            assert st_b["relay_connected"] is False
            assert st_b["relay_connections"] == 0
            assert st_b["relay_device_count"] == 0
            assert st_b["discoverable_scenes"] == 0

            # Discovery for Bob does not expose Alice's endpoints
            disc_b = (
                await client.post(
                    "/api/v1/alexa/directives",
                    headers=headers_b,
                    json={
                        "directive": {
                            "header": {
                                "namespace": "Alexa.Discovery",
                                "name": "Discover",
                                "payloadVersion": "3",
                                "messageId": "d-b",
                            },
                            "payload": {},
                        }
                    },
                )
            ).json()
            ep_ids_b = {ep["endpointId"] for ep in disc_b["event"]["payload"]["endpoints"]}
            assert hue_a["id"] not in ep_ids_b
            assert f"scene:{scene_a['id']}" not in ep_ids_b

            # Cross-user ReportState, TurnOn, DecreaseColorTemperature, SetColor, Scene Activate
            for directive_payload in [
                {
                    "header": {
                        "namespace": "Alexa",
                        "name": "ReportState",
                        "correlationToken": "1",
                    },
                    "endpoint": {"endpointId": hue_a["id"]},
                    "payload": {},
                },
                {
                    "header": {
                        "namespace": "Alexa.PowerController",
                        "name": "TurnOn",
                        "correlationToken": "2",
                    },
                    "endpoint": {"endpointId": hue_a["id"]},
                    "payload": {},
                },
                {
                    "header": {
                        "namespace": "Alexa.ColorTemperatureController",
                        "name": "DecreaseColorTemperature",
                        "correlationToken": "3",
                    },
                    "endpoint": {"endpointId": hue_a["id"]},
                    "payload": {},
                },
                {
                    "header": {
                        "namespace": "Alexa.ColorController",
                        "name": "SetColor",
                        "correlationToken": "4",
                    },
                    "endpoint": {"endpointId": hue_a["id"]},
                    "payload": {"color": {"hue": 120.0, "saturation": 1.0, "brightness": 0.5}},
                },
                {
                    "header": {
                        "namespace": "Alexa.SceneController",
                        "name": "Activate",
                        "correlationToken": "5",
                    },
                    "endpoint": {"endpointId": f"scene:{scene_a['id']}"},
                    "payload": {},
                },
            ]:
                resp = (
                    await client.post(
                        "/api/v1/alexa/directives",
                        headers=headers_b,
                        json={"directive": directive_payload},
                    )
                ).json()
                assert resp["event"]["header"]["name"] == "ErrorResponse"
                assert resp["event"]["payload"]["type"] == "NO_SUCH_ENDPOINT"

            # Alice's device was never turned on
            hue_a_now = (
                await client.get(f"/api/v1/devices/{hue_a['id']}", headers=headers_a)
            ).json()
            assert hue_a_now["state"]["power"] is False


class _TokenTrackingSamsungTransport:
    def __init__(self, host: str) -> None:
        self.host = host
        self.received_tokens: list[str | None] = []
        self._counter = 0

    async def ssdp_discover(self, timeout: float) -> list[str]:
        return []

    async def probe_info(self, host: str, timeout: float) -> SamsungTvInfo | None:
        if host != self.host:
            return None
        return SamsungTvInfo(host=host, name="Samsung TV", power_on=True, token_auth_support=True)

    async def send_wol(self, mac: str, host: str | None = None) -> None:
        return None

    async def send_ws_payloads(
        self,
        *,
        host: str,
        payloads: list[dict[str, Any]],
        app_name: str,
        token: str | None,
        use_tls: bool,
        timeout: float,
    ) -> str | None:
        self.received_tokens.append(token)
        if token:
            return token
        self._counter += 1
        return f"issued-token-{self._counter}"


@pytest.mark.asyncio
async def test_samsung_tv_credentials_and_cache_isolated_per_user(tmp_path: Path) -> None:
    host = "192.168.1.99"
    transport = _TokenTrackingSamsungTransport(host)
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'tv_iso.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=True,
    )
    app = create_app(settings)
    adapter = app.state.adapter_registry.get("samsung_tv")
    assert isinstance(adapter, SamsungTvAdapter)
    adapter._transport = transport

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            _, headers_a, user_a_id = await _register(ac, "tv-a@example.com")
            _, headers_b, user_b_id = await _register(ac, "tv-b@example.com")

            tv_a = (
                await ac.post("/api/v1/devices/samsung-tv", headers=headers_a, json={"host": host})
            ).json()
            assert transport.received_tokens[-1] is None  # Alice paired fresh -> issued-token-1

            # Bob discovering must NOT see Alice's manually added TV
            disc_b = (await ac.post("/api/v1/devices/discover", headers=headers_b)).json()
            assert disc_b == []

            # Bob pairing the same IP must NOT receive Alice's cached/persisted token
            tv_b = (
                await ac.post("/api/v1/devices/samsung-tv", headers=headers_b, json={"host": host})
            ).json()
            assert tv_b["id"] != tv_a["id"]
            assert transport.received_tokens[-1] is None  # Bob paired fresh -> issued-token-2

            # Each user's subsequent command sends only their own token
            await ac.post(
                f"/api/v1/devices/{tv_a['id']}/commands",
                headers=headers_a,
                json={"capability": "power", "action": "turn_off", "params": {}},
            )
            assert transport.received_tokens[-1] == "issued-token-1"

            await ac.post(
                f"/api/v1/devices/{tv_b['id']}/commands",
                headers=headers_b,
                json={"capability": "power", "action": "turn_off", "params": {}},
            )
            assert transport.received_tokens[-1] == "issued-token-2"

            # Cross-user REST access to Samsung TV IDs must return 404
            assert (
                await ac.get(f"/api/v1/devices/{tv_a['id']}", headers=headers_b)
            ).status_code == 404
            assert (
                await ac.patch(
                    f"/api/v1/devices/{tv_a['id']}", headers=headers_b, json={"name": "Hijacked TV"}
                )
            ).status_code == 404
            assert (
                await ac.post(
                    f"/api/v1/devices/{tv_a['id']}/commands",
                    headers=headers_b,
                    json={"capability": "power", "action": "turn_on", "params": {}},
                )
            ).status_code == 404
            assert (
                await ac.delete(f"/api/v1/devices/{tv_a['id']}", headers=headers_b)
            ).status_code == 404

            async with app.state.session_factory() as session:
                creds = list((await session.scalars(select(IntegrationCredential))).all())
                assert {c.owner_id for c in creds} == {user_a_id, user_b_id}


def _collect_dep_callables(dependant: Any) -> set[Any]:
    found: set[Any] = set()
    if dependant is None:
        return found
    if dependant.call is not None:
        found.add(dependant.call)
    for sub in dependant.dependencies:
        found.update(_collect_dep_callables(sub))
    return found


def _iter_api_routes(routes: Any, prefix: str = "") -> list[tuple[str, APIRoute]]:
    found: list[tuple[str, APIRoute]] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append((prefix + route.path, route))
        else:
            nested_router = getattr(route, "original_router", None)
            if nested_router is not None:
                ctx = getattr(route, "include_context", None)
                nested_prefix = prefix + (getattr(ctx, "prefix", "") or "")
                found.extend(_iter_api_routes(nested_router.routes, nested_prefix))
    return found


_PUBLIC_HTTP_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/.well-known/assetlinks.json"),
        ("GET", "/.well-known/apple-app-site-association"),
        ("POST", "/api/v1/auth/register"),
        ("POST", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/refresh"),
        ("POST", "/api/v1/auth/passkeys/login/options"),
        ("POST", "/api/v1/auth/passkeys/login/verify"),
        ("GET", "/api/v1/oauth/authorize"),
        ("POST", "/api/v1/oauth/authorize/submit"),
        ("POST", "/api/v1/oauth/token"),
        ("GET", "/openapi.json"),
        ("GET", "/docs"),
        ("GET", "/docs/oauth2-redirect"),
        ("GET", "/redoc"),
    }
)


@pytest.mark.asyncio
async def test_all_routes_enforce_access_control_and_auth_token_boundaries(
    tmp_path: Path,
) -> None:
    """Introspect every registered route and verify no protected feature lacks get_current_user."""
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'route_audit.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=True,
        alexa_client_id="test-alexa-client",
        alexa_client_secret="test-alexa-secret",
    )
    app = create_app(settings)

    protected_routes: list[tuple[str, str]] = []
    for full_path, route in _iter_api_routes(app.routes):
        deps = _collect_dep_callables(route.dependant)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            key = (method, full_path)
            if key in _PUBLIC_HTTP_ROUTES:
                continue
            assert get_current_user in deps, (
                f"Route {method} {full_path} is neither allowlisted public nor protected by get_current_user!"
            )
            protected_routes.append(key)

    # Sanity check that all protected feature families were discovered
    assert ("POST", "/api/v1/auth/passkeys/register/options") in protected_routes
    assert ("POST", "/api/v1/auth/passkeys/register/verify") in protected_routes
    assert ("GET", "/api/v1/auth/passkeys") in protected_routes
    assert ("DELETE", "/api/v1/auth/passkeys/{passkey_id}") in protected_routes
    assert ("POST", "/api/v1/oauth/authorize") in protected_routes
    assert ("POST", "/api/v1/devices/samsung-tv") in protected_routes

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            # 1. Every protected route must return 401 when unauthenticated
            for method, path_template in protected_routes:
                concrete_path = (
                    path_template.replace("{room_id}", "nonexistent")
                    .replace("{device_id}", "nonexistent")
                    .replace("{scene_id}", "nonexistent")
                    .replace("{passkey_id}", "nonexistent")
                )
                resp = await ac.request(method, concrete_path)
                assert resp.status_code == 401, (
                    f"{method} {concrete_path} returned {resp.status_code} without auth"
                )

            # 2. Token type confusion, expired tokens, and inactive user across all auth/OAuth paths
            reg = await ac.post(
                "/api/v1/auth/register",
                json={
                    "email": "boundary@example.com",
                    "password": "StrongPassword123!",
                    "display_name": "Boundary",
                },
            )
            assert reg.status_code == 201
            access_token = reg.json()["access_token"]
            refresh_token = reg.json()["refresh_token"]
            user_id = reg.json()["user"]["id"]
            headers = {"Authorization": f"Bearer {access_token}"}

            # Access token must not be accepted at /auth/refresh
            assert (
                await ac.post("/api/v1/auth/refresh", json={"refresh_token": access_token})
            ).status_code == 401

            # Expired access token must be rejected
            expired = create_token(
                subject=user_id,
                token_type="access",
                settings=settings,
                expires_delta=timedelta(seconds=-5),
            )
            assert (
                await ac.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"})
            ).status_code == 401

            # Mint an OAuth authorization code while still active
            authz = await ac.post(
                "/api/v1/oauth/authorize",
                headers=headers,
                json={
                    "client_id": "test-alexa-client",
                    "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
                },
            )
            assert authz.status_code == 200
            oauth_code = authz.json()["code"]

            # Wrong client_secret at /oauth/token must fail with 401
            assert (
                await ac.post(
                    "/api/v1/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "client_id": "test-alexa-client",
                        "client_secret": "wrong-secret",
                        "code": oauth_code,
                        "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
                    },
                )
            ).status_code == 401

            # Deactivate user -> every auth, refresh, and OAuth path must reject with 401
            async with app.state.session_factory() as session:
                await session.execute(
                    update(User).where(User.id == user_id).values(is_active=False)
                )
                await session.commit()

            assert (
                await ac.post(
                    "/api/v1/auth/login",
                    json={"email": "boundary@example.com", "password": "StrongPassword123!"},
                )
            ).status_code == 401
            assert (
                await ac.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})
            ).status_code == 401
            assert (
                await ac.post(
                    "/api/v1/oauth/authorize/submit",
                    data={
                        "email": "boundary@example.com",
                        "password": "StrongPassword123!",
                        "client_id": "test-alexa-client",
                        "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
                    },
                    follow_redirects=False,
                )
            ).status_code == 401
            assert (
                await ac.post(
                    "/api/v1/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "client_id": "test-alexa-client",
                        "client_secret": "test-alexa-secret",
                        "code": oauth_code,
                        "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
                    },
                )
            ).status_code == 401
            assert (
                await ac.post(
                    "/api/v1/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "client_id": "test-alexa-client",
                        "client_secret": "test-alexa-secret",
                        "refresh_token": refresh_token,
                    },
                )
            ).status_code == 401


@pytest.mark.asyncio
async def test_passkeys_strictly_isolated_across_users_and_inactive_accounts(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'pk_iso.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
        webauthn_rp_id="localhost",
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            _, headers_a, user_a_id = await _register(ac, "pk-alice@example.com", "Alice")
            _, headers_b, _ = await _register(ac, "pk-bob@example.com", "Bob")
            _, headers_c, _ = await _register(ac, "pk-charlie@example.com", "Charlie")

            auth_a = _VirtualAuthenticator(rp_id="localhost")
            auth_b = _VirtualAuthenticator(rp_id="localhost")

            # 1. Alice starts passkey registration; Bob tries to hijack Alice's challenge -> 403
            opts_a = (
                await ac.post("/api/v1/auth/passkeys/register/options", headers=headers_a)
            ).json()
            hijack = await ac.post(
                "/api/v1/auth/passkeys/register/verify",
                headers=headers_b,
                json={
                    "challenge_id": opts_a["challenge_id"],
                    "credential": auth_b.create_registration_credential(
                        challenge=opts_a["options"]["challenge"]
                    ),
                    "device_name": "Bob Evil Key",
                },
            )
            assert hijack.status_code == 403

            # Alice's challenge was NOT consumed by Bob's failed hijack, so Alice can still finish
            reg_a = await ac.post(
                "/api/v1/auth/passkeys/register/verify",
                headers=headers_a,
                json={
                    "challenge_id": opts_a["challenge_id"],
                    "credential": auth_a.create_registration_credential(
                        challenge=opts_a["options"]["challenge"]
                    ),
                    "device_name": "Alice Phone",
                },
            )
            assert reg_a.status_code == 201
            pk_a_id = reg_a.json()["id"]

            # Register Bob's own passkey
            opts_b = (
                await ac.post("/api/v1/auth/passkeys/register/options", headers=headers_b)
            ).json()
            reg_b = await ac.post(
                "/api/v1/auth/passkeys/register/verify",
                headers=headers_b,
                json={
                    "challenge_id": opts_b["challenge_id"],
                    "credential": auth_b.create_registration_credential(
                        challenge=opts_b["options"]["challenge"]
                    ),
                    "device_name": "Bob Phone",
                },
            )
            assert reg_b.status_code == 201
            pk_b_id = reg_b.json()["id"]

            # 2. /me passkey_count and GET /passkeys are isolated per user
            assert (await ac.get("/api/v1/auth/me", headers=headers_a)).json()["passkey_count"] == 1
            assert (await ac.get("/api/v1/auth/me", headers=headers_b)).json()["passkey_count"] == 1
            assert (await ac.get("/api/v1/auth/me", headers=headers_c)).json()["passkey_count"] == 0

            list_a = (await ac.get("/api/v1/auth/passkeys", headers=headers_a)).json()
            list_b = (await ac.get("/api/v1/auth/passkeys", headers=headers_b)).json()
            list_c = (await ac.get("/api/v1/auth/passkeys", headers=headers_c)).json()
            assert [p["id"] for p in list_a] == [pk_a_id]
            assert [p["id"] for p in list_b] == [pk_b_id]
            assert list_c == []

            # 3. Bob cannot delete Alice's passkey (404), and Alice's passkey remains intact
            assert (
                await ac.delete(f"/api/v1/auth/passkeys/{pk_a_id}", headers=headers_b)
            ).status_code == 404
            assert len((await ac.get("/api/v1/auth/passkeys", headers=headers_a)).json()) == 1

            # 4. Flow confusion: registration challenge cannot be used for login and vice versa
            reg_only_opts = (
                await ac.post("/api/v1/auth/passkeys/register/options", headers=headers_a)
            ).json()
            wrong_flow_login = await ac.post(
                "/api/v1/auth/passkeys/login/verify",
                json={
                    "challenge_id": reg_only_opts["challenge_id"],
                    "credential": auth_a.create_authentication_credential(
                        challenge=reg_only_opts["options"]["challenge"]
                    ),
                },
            )
            assert wrong_flow_login.status_code == 400

            login_only_opts = (await ac.post("/api/v1/auth/passkeys/login/options")).json()
            wrong_flow_reg = await ac.post(
                "/api/v1/auth/passkeys/register/verify",
                headers=headers_a,
                json={
                    "challenge_id": login_only_opts["challenge_id"],
                    "credential": auth_a.create_registration_credential(
                        challenge=login_only_opts["options"]["challenge"]
                    ),
                },
            )
            assert wrong_flow_reg.status_code == 400

            # 5. Email-targeted login challenge for Alice rejects Bob's passkey (401)
            login_for_a = (
                await ac.post(
                    "/api/v1/auth/passkeys/login/options",
                    json={"email": "pk-alice@example.com"},
                )
            ).json()
            cross_login = await ac.post(
                "/api/v1/auth/passkeys/login/verify",
                json={
                    "challenge_id": login_for_a["challenge_id"],
                    "credential": auth_b.create_authentication_credential(
                        challenge=login_for_a["options"]["challenge"]
                    ),
                },
            )
            assert cross_login.status_code == 401

            # 6. Email-targeted login challenge for Charlie (0 passkeys) ALSO rejects Bob's passkey
            login_for_c = (
                await ac.post(
                    "/api/v1/auth/passkeys/login/options",
                    json={"email": "pk-charlie@example.com"},
                )
            ).json()
            cross_login_no_pk = await ac.post(
                "/api/v1/auth/passkeys/login/verify",
                json={
                    "challenge_id": login_for_c["challenge_id"],
                    "credential": auth_b.create_authentication_credential(
                        challenge=login_for_c["options"]["challenge"]
                    ),
                },
            )
            assert cross_login_no_pk.status_code == 401

            # 7. Deactivating Alice blocks both email-targeted and discoverable passkey login
            async with app.state.session_factory() as session:
                await session.execute(
                    update(User).where(User.id == user_a_id).values(is_active=False)
                )
                await session.commit()

            inactive_opts = (
                await ac.post(
                    "/api/v1/auth/passkeys/login/options",
                    json={"email": "pk-alice@example.com"},
                )
            ).json()
            assert not inactive_opts["options"].get("allowCredentials")
            inactive_targeted = await ac.post(
                "/api/v1/auth/passkeys/login/verify",
                json={
                    "challenge_id": inactive_opts["challenge_id"],
                    "credential": auth_a.create_authentication_credential(
                        challenge=inactive_opts["options"]["challenge"]
                    ),
                },
            )
            assert inactive_targeted.status_code == 401

            disc_opts = (await ac.post("/api/v1/auth/passkeys/login/options")).json()
            inactive_disc = await ac.post(
                "/api/v1/auth/passkeys/login/verify",
                json={
                    "challenge_id": disc_opts["challenge_id"],
                    "credential": auth_a.create_authentication_credential(
                        challenge=disc_opts["options"]["challenge"]
                    ),
                },
            )
            assert inactive_disc.status_code == 401


class _IsolatedFakeBleSession:
    def __init__(self, chars: dict[str, bytes]) -> None:
        self._chars = chars

    def characteristic_uuids(self) -> set[str]:
        return set(self._chars.keys())

    async def read_char(self, uuid: str) -> bytes:
        return self._chars[uuid.lower()]

    async def write_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        self._chars[uuid.lower()] = data


class _IsolatedFakeBleTransport:
    def __init__(self, addr: str) -> None:
        self.addr = addr
        self.chars: dict[str, bytes] = {
            HUE_POWER_CHAR_UUID: b"\x01",
            HUE_BRIGHTNESS_CHAR_UUID: percent_to_hue_brightness(60),
        }

    async def scan(self, timeout: float) -> list[BleScannedDevice]:
        return [
            BleScannedDevice(
                address=self.addr,
                name="Hue Desk Bulb",
                rssi=-48,
                service_uuids=[HUE_ADVERTISING_SERVICE_UUID],
            )
        ]

    @asynccontextmanager
    async def connect(self, address: str, timeout: float) -> AsyncIterator[_IsolatedFakeBleSession]:
        yield _IsolatedFakeBleSession(self.chars)


@pytest.mark.asyncio
async def test_hue_ble_devices_isolated_per_user(tmp_path: Path) -> None:
    addr = "C4:8E:8F:AA:BB:CC"
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'hue_iso.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
    )
    app = create_app(settings)
    app.state.adapter_registry.register(HueBleAdapter(transport=_IsolatedFakeBleTransport(addr)))

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            _, headers_a, _ = await _register(ac, "hue-a@example.com", "Alice")
            _, headers_b, _ = await _register(ac, "hue-b@example.com", "Bob")

            disc_a = (await ac.post("/api/v1/devices/discover", headers=headers_a)).json()
            disc_b = (await ac.post("/api/v1/devices/discover", headers=headers_b)).json()
            assert len(disc_a) == 1
            assert len(disc_b) == 1
            bulb_a = disc_a[0]
            bulb_b = disc_b[0]
            assert bulb_a["id"] != bulb_b["id"]

            # Bob cannot read, modify, command, or delete Alice's Hue BLE device
            assert (
                await ac.get(f"/api/v1/devices/{bulb_a['id']}", headers=headers_b)
            ).status_code == 404
            assert (
                await ac.patch(
                    f"/api/v1/devices/{bulb_a['id']}", headers=headers_b, json={"name": "Stolen"}
                )
            ).status_code == 404
            assert (
                await ac.post(
                    f"/api/v1/devices/{bulb_a['id']}/commands",
                    headers=headers_b,
                    json={"capability": "power", "action": "turn_off", "params": {}},
                )
            ).status_code == 404
            assert (
                await ac.delete(f"/api/v1/devices/{bulb_a['id']}", headers=headers_b)
            ).status_code == 404

            # Alice updating her bulb state does not mutate Bob's DB row
            cmd_a = await ac.post(
                f"/api/v1/devices/{bulb_a['id']}/commands",
                headers=headers_a,
                json={"capability": "brightness", "action": "set", "params": {"level": 20}},
            )
            assert cmd_a.status_code == 200
            bob_now = (await ac.get(f"/api/v1/devices/{bulb_b['id']}", headers=headers_b)).json()
            assert bob_now["state"]["brightness"] == 60


def _start_live_app(app: Any) -> tuple[uvicorn.Server, threading.Thread, str]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    config = uvicorn.Config(app=app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            if httpx.get(f"{base_url}/health", timeout=0.5).status_code == 200:
                return server, thread, base_url
        except Exception:
            time.sleep(0.05)
    server.should_exit = True
    raise RuntimeError("Live test server failed to start.")


@pytest.mark.asyncio
async def test_websocket_auth_event_types_and_mid_session_deactivation(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'ws_authz.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=True,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
    )
    app = create_app(settings)
    server, thread, base_url = _start_live_app(app)
    ws_base = base_url.replace("http://", "ws://")

    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            token_a, headers_a, user_a_id = await _register(client, "ws-sec-a@example.com", "Alice")
            token_b, headers_b, _ = await _register(client, "ws-sec-b@example.com", "Bob")

            # 1. Invalid, expired, refresh, and bad-header WS tokens are all rejected
            expired = create_token(
                subject=user_a_id,
                token_type="access",
                settings=settings,
                expires_delta=timedelta(seconds=-10),
            )
            refresh = create_token(
                subject=user_a_id,
                token_type="refresh",
                settings=settings,
                expires_delta=timedelta(minutes=5),
            )
            for bad_url, extra_headers in [
                (f"{ws_base}/ws/v1/events?token=not-a-jwt", None),
                (f"{ws_base}/ws/v1/events?token={expired}", None),
                (f"{ws_base}/ws/v1/events?token={refresh}", None),
                (f"{ws_base}/ws/v1/events", {"Authorization": "Bearer invalid-token"}),
                (f"{ws_base}/ws/v1/events", {"Authorization": f"Bearer {refresh}"}),
            ]:
                with pytest.raises((InvalidStatus, websockets.exceptions.WebSocketException)):
                    async with websockets.connect(bad_url, additional_headers=extra_headers):
                        pass

            # 2. Valid Authorization: Bearer header works for WS, and scene.executed + device.discovered are isolated
            hue_a = next(
                d
                for d in (await client.get("/api/v1/devices", headers=headers_a)).json()
                if d["external_id"] == "hue-ble-living-01"
            )
            scene_a = (
                await client.post(
                    "/api/v1/scenes",
                    headers=headers_a,
                    json={
                        "name": "WS Scene",
                        "actions": [
                            {
                                "device_id": hue_a["id"],
                                "capability": "power",
                                "action": "turn_on",
                                "params": {},
                            }
                        ],
                    },
                )
            ).json()

            async with (
                websockets.connect(
                    f"{ws_base}/ws/v1/events",
                    additional_headers={"Authorization": f"Bearer {token_a}"},
                ) as ws_a,
                websockets.connect(f"{ws_base}/ws/v1/events?token={token_b}") as ws_b,
            ):
                # Scene execution emits device.state_changed + scene.executed ONLY to Alice
                exec_resp = await client.post(
                    f"/api/v1/scenes/{scene_a['id']}/execute", headers=headers_a
                )
                assert exec_resp.status_code == 200
                events_a = [
                    json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))["event"],
                    json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))["event"],
                ]
                assert "device.state_changed" in events_a
                assert "scene.executed" in events_a
                await _assert_no_ws_message(ws_b)

                # Delete one mock device and re-discover -> device.discovered goes ONLY to Alice
                assert (
                    await client.delete(f"/api/v1/devices/{hue_a['id']}", headers=headers_a)
                ).status_code == 204
                disc_resp = await client.post("/api/v1/devices/discover", headers=headers_a)
                assert disc_resp.status_code == 200
                disc_ev = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
                assert disc_ev["event"] == "device.discovered"
                assert disc_ev["payload"]["external_id"] == "hue-ble-living-01"
                await _assert_no_ws_message(ws_b)

                # Non-relay providers (e.g. mock, samsung_tv) are ignored by relay.register_devices
                await ws_a.send(
                    json.dumps(
                        {
                            "type": "relay.register_devices",
                            "devices": [
                                {
                                    "provider": "mock",
                                    "external_id": "forged-mock-01",
                                    "name": "Forged Mock",
                                    "device_type": "light",
                                    "capabilities": ["power"],
                                    "state": {"power": True},
                                },
                                {
                                    "provider": "phone_ble",
                                    "external_id": "DE:AD:BE:EF:00:01",
                                    "name": "Legit BLE Bulb",
                                    "device_type": "light",
                                    "capabilities": ["power", "brightness"],
                                    "state": {"power": False, "brightness": 50},
                                },
                            ],
                        }
                    )
                )
                ack = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
                assert ack["event"] == "relay.ack"
                assert ack["payload"]["registered"] == 1
                ble_id = ack["payload"]["mappings"][0]["hub_device_id"]

                # 3. Deactivate Alice mid-session -> relay.state_update must fail & close WS (1008)
                async with app.state.session_factory() as session:
                    await session.execute(
                        update(User).where(User.id == user_a_id).values(is_active=False)
                    )
                    await session.commit()

                await ws_a.send(
                    json.dumps(
                        {
                            "type": "relay.state_update",
                            "provider": "phone_ble",
                            "external_id": "DE:AD:BE:EF:00:01",
                            "state": {"power": True, "brightness": 99},
                        }
                    )
                )
                with pytest.raises(ConnectionClosed) as exc_info:
                    await asyncio.wait_for(ws_a.recv(), timeout=3.0)
                assert exc_info.value.rcvd is not None
                assert exc_info.value.rcvd.code == 1008

                # Re-activate briefly to verify device state was NOT mutated while inactive
                async with app.state.session_factory() as session:
                    await session.execute(
                        update(User).where(User.id == user_a_id).values(is_active=True)
                    )
                    await session.commit()
                ble_after = (
                    await client.get(f"/api/v1/devices/{ble_id}", headers=headers_a)
                ).json()
                assert ble_after["state"]["brightness"] == 50
                assert ble_after["state"]["power"] is False

            # 4. Deactivated user cannot open a new WebSocket connection
            async with app.state.session_factory() as session:
                await session.execute(
                    update(User).where(User.id == user_a_id).values(is_active=False)
                )
                await session.commit()
            with pytest.raises((InvalidStatus, websockets.exceptions.WebSocketException)):
                async with websockets.connect(f"{ws_base}/ws/v1/events?token={token_a}"):
                    pass

        # 5. PhoneRelayHub defensive owner check
        hub = PhoneRelayHub()
        with pytest.raises(ValueError, match="owner_id"):
            await hub.dispatch_command(
                provider="phone_ble",
                external_id="AA:BB",
                current_state={},
                capability="power",
                action="turn_on",
                params={},
                owner_id="",
            )
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.asyncio
async def test_alexa_oauth_and_lambda_multi_user_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two users link Alexa via OAuth; Lambda directives and mock deduplication stay strictly isolated."""
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'alexa_iso.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=True,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
        alexa_client_id="test-alexa-client",
        alexa_client_secret="test-alexa-secret",
    )
    app = create_app(settings)
    server, thread, base_url = _start_live_app(app)
    ws_base = base_url.replace("http://", "ws://")
    monkeypatch.setenv("HOME_ASSIST_BASE_URL", base_url)

    async def _link_alexa(ac: httpx.AsyncClient, headers: dict[str, str]) -> str:
        authz = await ac.post(
            "/api/v1/oauth/authorize",
            headers=headers,
            json={
                "client_id": "test-alexa-client",
                "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
            },
        )
        assert authz.status_code == 200
        tok = await ac.post(
            "/api/v1/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "test-alexa-client",
                "client_secret": "test-alexa-secret",
                "code": authz.json()["code"],
                "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
            },
        )
        assert tok.status_code == 200
        return str(tok.json()["access_token"])

    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            token_a, headers_a, user_a_id = await _register(client, "lam-a@example.com", "Alice")
            _, headers_b, _ = await _register(client, "lam-b@example.com", "Bob")

            alexa_token_a = await _link_alexa(client, headers_a)
            alexa_token_b = await _link_alexa(client, headers_b)

            devs_a = (await client.get("/api/v1/devices", headers=headers_a)).json()
            hue_a = next(d for d in devs_a if d["external_id"] == "hue-ble-living-01")
            tv_a = next(d for d in devs_a if d["external_id"] == "samsung-tv-living-01")

            # Alice registers a real phone_ble light -> hides Alice's mock lights, NOT Bob's
            async with websockets.connect(f"{ws_base}/ws/v1/events?token={token_a}") as ws_a:
                await ws_a.send(
                    json.dumps(
                        {
                            "type": "relay.register_devices",
                            "devices": [
                                {
                                    "provider": "phone_ble",
                                    "external_id": "AA:11:22:33:44:55",
                                    "name": "Alice Real Lamp",
                                    "device_type": "light",
                                    "capabilities": ["power", "brightness"],
                                    "state": {"power": False, "brightness": 40},
                                }
                            ],
                        }
                    )
                )
                await asyncio.wait_for(ws_a.recv(), timeout=3.0)

                disc_a = await asyncio.to_thread(
                    lambda_handler,
                    {
                        "directive": {
                            "header": {
                                "namespace": "Alexa.Discovery",
                                "name": "Discover",
                                "payloadVersion": "3",
                                "messageId": "da",
                            },
                            "payload": {"scope": {"type": "BearerToken", "token": alexa_token_a}},
                        }
                    },
                    None,
                )
                disc_b = await asyncio.to_thread(
                    lambda_handler,
                    {
                        "directive": {
                            "header": {
                                "namespace": "Alexa.Discovery",
                                "name": "Discover",
                                "payloadVersion": "3",
                                "messageId": "db",
                            },
                            "payload": {"scope": {"type": "BearerToken", "token": alexa_token_b}},
                        }
                    },
                    None,
                )
                names_a = {ep["friendlyName"] for ep in disc_a["event"]["payload"]["endpoints"]}
                names_b = {ep["friendlyName"] for ep in disc_b["event"]["payload"]["endpoints"]}
                assert "Alice Real Lamp" in names_a
                assert "Living Room Hue Light" not in names_a  # mock hidden for Alice
                assert "Alice Real Lamp" not in names_b
                assert "Living Room Hue Light" in names_b  # mock STILL visible for Bob

            # Bob attempts every remaining Alexa directive family against Alice's devices via Lambda
            cross_directives = [
                ("Alexa.BrightnessController", "SetBrightness", hue_a["id"], {"brightness": 90}),
                (
                    "Alexa.BrightnessController",
                    "AdjustBrightness",
                    hue_a["id"],
                    {"brightnessDelta": 10},
                ),
                (
                    "Alexa.ColorTemperatureController",
                    "SetColorTemperature",
                    hue_a["id"],
                    {"colorTemperatureInKelvin": 4000},
                ),
                (
                    "Alexa.ColorTemperatureController",
                    "IncreaseColorTemperature",
                    hue_a["id"],
                    {},
                ),
                ("Alexa.Speaker", "SetVolume", tv_a["id"], {"volume": 80}),
                ("Alexa.Speaker", "AdjustVolume", tv_a["id"], {"volume": 5}),
                ("Alexa.Speaker", "SetMute", tv_a["id"], {"mute": True}),
                # Capability oracle check: unsupported capability on Alice's light still returns NO_SUCH_ENDPOINT
                ("Alexa.Speaker", "SetVolume", hue_a["id"], {"volume": 50}),
                ("Alexa.InputController", "SelectInput", tv_a["id"], {"input": "HDMI 2"}),
                ("Alexa.Launcher", "LaunchTarget", tv_a["id"], {"name": "Netflix"}),
            ]
            for idx, (ns, name, ep_id, payload) in enumerate(cross_directives):
                resp = await asyncio.to_thread(
                    lambda_handler,
                    {
                        "directive": {
                            "header": {
                                "namespace": ns,
                                "name": name,
                                "payloadVersion": "3",
                                "messageId": f"m-{idx}",
                                "correlationToken": f"c-{idx}",
                            },
                            "endpoint": {
                                "endpointId": ep_id,
                                "scope": {"type": "BearerToken", "token": alexa_token_b},
                            },
                            "payload": payload,
                        }
                    },
                    None,
                )
                assert resp["event"]["header"]["name"] == "ErrorResponse", f"{ns}.{name}: {resp}"
                assert resp["event"]["payload"]["type"] == "NO_SUCH_ENDPOINT", (
                    f"{ns}.{name}: {resp}"
                )

            # Deactivating Alice makes Lambda return EXPIRED_AUTHORIZATION_CREDENTIAL
            async with app.state.session_factory() as session:
                await session.execute(
                    update(User).where(User.id == user_a_id).values(is_active=False)
                )
                await session.commit()

            revoked = await asyncio.to_thread(
                lambda_handler,
                {
                    "directive": {
                        "header": {
                            "namespace": "Alexa.Discovery",
                            "name": "Discover",
                            "payloadVersion": "3",
                            "messageId": "revoked-1",
                        },
                        "payload": {"scope": {"type": "BearerToken", "token": alexa_token_a}},
                    }
                },
                None,
            )
            assert revoked["event"]["header"]["name"] == "ErrorResponse"
            assert revoked["event"]["payload"]["type"] == "EXPIRED_AUTHORIZATION_CREDENTIAL"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
