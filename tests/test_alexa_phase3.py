from __future__ import annotations

import asyncio
import base64
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import websockets

from alexa_lambda.handler import lambda_handler
from app.services.alexa_service import cie_xy_to_hsb, hsb_to_cie_xy


def test_hsb_cie_xy_conversion_round_trip() -> None:
    # Pure red, green, blue should land in distinct valid CIE 1931 gamut regions
    rx, ry = hsb_to_cie_xy(0.0, 1.0, 1.0)
    gx, gy = hsb_to_cie_xy(120.0, 1.0, 1.0)
    bx, by = hsb_to_cie_xy(240.0, 1.0, 1.0)

    assert rx > 0.6 and ry < 0.35
    assert gy > 0.55
    assert bx < 0.2 and by < 0.15

    back_blue = cie_xy_to_hsb(bx, by, brightness_pct=60)
    assert 200.0 <= back_blue["hue"] <= 260.0
    assert back_blue["brightness"] == pytest.approx(0.6, abs=0.01)


@pytest.mark.asyncio
async def test_oauth2_web_html_login_basic_auth_and_open_redirect_protection(
    client: httpx.AsyncClient,
) -> None:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "oauth-web@example.com",
            "password": "StrongPassword123!",
            "display_name": "Alexa Linker",
        },
    )
    assert reg.status_code == 201

    # 1. Reject untrusted redirect URI (open redirect protection)
    evil = await client.get(
        "/api/v1/oauth/authorize",
        params={
            "client_id": "test-alexa-client",
            "redirect_uri": "https://evil.example.com/steal",
            "response_type": "code",
            "state": "s1",
        },
    )
    assert evil.status_code == 400

    # 2. Trusted Amazon Alexa redirect URI renders HTML sign-in page with CSP
    redirect_uri = "https://pitangui.amazon.com/api/skill/link/M123456"
    page = await client.get(
        "/api/v1/oauth/authorize",
        params={
            "client_id": "test-alexa-client",
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": "alexa-state-99",
            "scope": "smart_home",
        },
    )
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "Content-Security-Policy" in page.headers
    assert "Authorize Alexa" in page.text

    # 3. Invalid password re-renders HTML with 401 error
    bad_submit = await client.post(
        "/api/v1/oauth/authorize/submit",
        data={
            "email": "oauth-web@example.com",
            "password": "WrongPassword!",
            "client_id": "test-alexa-client",
            "redirect_uri": redirect_uri,
            "state": "alexa-state-99",
            "scope": "smart_home",
        },
        follow_redirects=False,
    )
    assert bad_submit.status_code == 401
    assert "Invalid email or password" in bad_submit.text

    # 4. Valid password redirects back to Amazon with code + state
    ok_submit = await client.post(
        "/api/v1/oauth/authorize/submit",
        data={
            "email": "oauth-web@example.com",
            "password": "StrongPassword123!",
            "client_id": "test-alexa-client",
            "redirect_uri": redirect_uri,
            "state": "alexa-state-99",
            "scope": "smart_home",
        },
        follow_redirects=False,
    )
    assert ok_submit.status_code == 302
    location = ok_submit.headers["location"]
    parsed = urlparse(location)
    assert parsed.hostname == "pitangui.amazon.com"
    query = parse_qs(parsed.query)
    assert query["state"] == ["alexa-state-99"]
    auth_code = query["code"][0]

    # 5. Exchange code using HTTP Basic Auth (Amazon Alexa's default scheme)
    basic = base64.b64encode(b"test-alexa-client:test-alexa-secret").decode("ascii")
    token_resp = await client.post(
        "/api/v1/oauth/token",
        headers={"Authorization": f"Basic {basic}"},
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
        },
    )
    assert token_resp.status_code == 200
    body = token_resp.json()
    assert body["access_token"]
    assert body["refresh_token"]


@pytest.mark.asyncio
async def test_alexa_v3_accept_grant_color_temp_input_launcher_and_scenes(
    live_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME_ASSIST_BASE_URL", live_server_url)

    async with httpx.AsyncClient(base_url=live_server_url) as client:
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "alexa-v3@example.com",
                "password": "StrongPassword123!",
                "display_name": "Alexa V3 Tester",
            },
        )
        assert reg.status_code == 201
        token = reg.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # 1. AcceptGrant via real Lambda handler (token inside payload.grantee.token)
        grant_directive = {
            "directive": {
                "header": {
                    "namespace": "Alexa.Authorization",
                    "name": "AcceptGrant",
                    "payloadVersion": "3",
                    "messageId": "grant-001",
                },
                "payload": {
                    "grant": {"type": "OAuth2.AuthorizationCode", "code": "AN-ALEXA-GRANT-CODE"},
                    "grantee": {"type": "BearerToken", "token": token},
                },
            }
        }
        grant_resp = await asyncio.to_thread(lambda_handler, grant_directive, None)
        assert grant_resp["event"]["header"]["name"] == "AcceptGrant.Response"

        status_resp = await client.get("/api/v1/alexa/status", headers=headers)
        assert status_resp.status_code == 200
        assert status_resp.json()["accept_grant_linked"] is True

        # 2. Discover devices
        devices = (await client.get("/api/v1/devices", headers=headers)).json()
        hue_color = next(d for d in devices if d["external_id"] == "hue-ble-living-01")
        tv = next(d for d in devices if d["external_id"] == "samsung-tv-living-01")

        # 3. ColorController.SetColor
        set_color = await client.post(
            "/api/v1/alexa/directives",
            headers=headers,
            json={
                "directive": {
                    "header": {
                        "namespace": "Alexa.ColorController",
                        "name": "SetColor",
                        "payloadVersion": "3",
                        "messageId": "col-1",
                        "correlationToken": "corr-col",
                    },
                    "endpoint": {"endpointId": hue_color["id"]},
                    "payload": {
                        "color": {"hue": 240.0, "saturation": 1.0, "brightness": 0.5},
                    },
                }
            },
        )
        assert set_color.status_code == 200
        props = set_color.json()["context"]["properties"]
        assert any(p["namespace"] == "Alexa.ColorController" for p in props)
        assert any(
            p["namespace"] == "Alexa.BrightnessController" and p["value"] == 50 for p in props
        )
        assert any(
            p["namespace"] == "Alexa.EndpointHealth" and p["value"]["value"] == "OK" for p in props
        )

        # 4. ColorTemperatureController step decrease & increase
        dec_ct = await client.post(
            "/api/v1/alexa/directives",
            headers=headers,
            json={
                "directive": {
                    "header": {
                        "namespace": "Alexa.ColorTemperatureController",
                        "name": "DecreaseColorTemperature",
                        "payloadVersion": "3",
                        "messageId": "ct-1",
                        "correlationToken": "corr-ct",
                    },
                    "endpoint": {"endpointId": hue_color["id"]},
                    "payload": {},
                }
            },
        )
        assert dec_ct.status_code == 200
        ct_prop = next(
            p
            for p in dec_ct.json()["context"]["properties"]
            if p["namespace"] == "Alexa.ColorTemperatureController"
        )
        assert ct_prop["value"] == 2500

        # 5. TV InputController.SelectInput & Launcher.LaunchTarget
        select_hdmi = await client.post(
            "/api/v1/alexa/directives",
            headers=headers,
            json={
                "directive": {
                    "header": {
                        "namespace": "Alexa.InputController",
                        "name": "SelectInput",
                        "payloadVersion": "3",
                        "messageId": "in-1",
                        "correlationToken": "corr-in",
                    },
                    "endpoint": {"endpointId": tv["id"]},
                    "payload": {"input": "HDMI 2"},
                }
            },
        )
        assert select_hdmi.status_code == 200
        in_prop = next(
            p
            for p in select_hdmi.json()["context"]["properties"]
            if p["namespace"] == "Alexa.InputController"
        )
        assert in_prop["value"] == "HDMI 2"

        launch_netflix = await client.post(
            "/api/v1/alexa/directives",
            headers=headers,
            json={
                "directive": {
                    "header": {
                        "namespace": "Alexa.Launcher",
                        "name": "LaunchTarget",
                        "payloadVersion": "3",
                        "messageId": "ln-1",
                        "correlationToken": "corr-ln",
                    },
                    "endpoint": {"endpointId": tv["id"]},
                    "payload": {
                        "name": "Netflix",
                        "identifier": "amzn1.alexa-ask-target.app.55351",
                    },
                }
            },
        )
        assert launch_netflix.status_code == 200
        updated_tv = (await client.get("/api/v1/devices", headers=headers)).json()
        tv_after = next(d for d in updated_tv if d["id"] == tv["id"])
        assert tv_after["state"]["source"] == "Netflix"

        # 6. Scene discovery, Alexa.SceneController.Activate, and scene deletion
        scene_resp = await client.post(
            "/api/v1/scenes",
            headers=headers,
            json={
                "name": "Cinema Time",
                "icon": "movie",
                "actions": [
                    {
                        "device_id": hue_color["id"],
                        "capability": "brightness",
                        "action": "set",
                        "params": {"level": 15},
                    },
                    {
                        "device_id": tv["id"],
                        "capability": "power",
                        "action": "turn_on",
                        "params": {},
                    },
                ],
            },
        )
        assert scene_resp.status_code == 201
        scene_id = scene_resp.json()["id"]

        disc = await client.post(
            "/api/v1/alexa/directives",
            headers=headers,
            json={
                "directive": {
                    "header": {
                        "namespace": "Alexa.Discovery",
                        "name": "Discover",
                        "payloadVersion": "3",
                        "messageId": "d-scene",
                    },
                    "payload": {},
                }
            },
        )
        scene_ep = next(
            ep
            for ep in disc.json()["event"]["payload"]["endpoints"]
            if ep["endpointId"] == f"scene:{scene_id}"
        )
        assert scene_ep["friendlyName"] == "Cinema Time"
        assert "SCENE_TRIGGER" in scene_ep["displayCategories"]

        activate = await client.post(
            "/api/v1/alexa/directives",
            headers=headers,
            json={
                "directive": {
                    "header": {
                        "namespace": "Alexa.SceneController",
                        "name": "Activate",
                        "payloadVersion": "3",
                        "messageId": "act-1",
                        "correlationToken": "corr-scene",
                    },
                    "endpoint": {"endpointId": f"scene:{scene_id}"},
                    "payload": {},
                }
            },
        )
        assert activate.status_code == 200
        assert activate.json()["event"]["header"]["name"] == "ActivationStarted"

        del_resp = await client.delete(f"/api/v1/scenes/{scene_id}", headers=headers)
        assert del_resp.status_code == 204


@pytest.mark.asyncio
async def test_alexa_phone_websocket_relay_e2e(
    live_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phone registers local BLE bulb + TV over WS; Alexa discovers them (hiding mocks) and controls them via relay."""
    monkeypatch.setenv("HOME_ASSIST_BASE_URL", live_server_url)

    async with httpx.AsyncClient(base_url=live_server_url) as client:
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "relay@example.com",
                "password": "StrongPassword123!",
                "display_name": "Relay Owner",
            },
        )
        assert reg.status_code == 201
        token = reg.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        ws_url = live_server_url.replace("http://", "ws://") + f"/ws/v1/events?token={token}"
        async with websockets.connect(ws_url) as ws:
            # 1. Phone registers its local Hue BLE bulb & Samsung TV
            await ws.send(
                json.dumps(
                    {
                        "type": "relay.register_devices",
                        "devices": [
                            {
                                "provider": "phone_ble",
                                "external_id": "AA:BB:CC:DD:EE:01",
                                "name": "Desk Hue Lamp",
                                "device_type": "light",
                                "online": True,
                                "capabilities": ["power", "brightness", "color_temp", "color_xy"],
                                "state": {"power": False, "brightness": 40, "color_temp": 3000},
                                "metadata": {"model": "Philips Hue BLE"},
                            },
                            {
                                "provider": "phone_samsung_tv",
                                "external_id": "10.0.0.50",
                                "name": "Office Monitor M7",
                                "device_type": "tv",
                                "online": True,
                                "capabilities": ["power", "audio_volume", "media_source"],
                                "state": {"power": False, "volume": 15, "source": "HDMI"},
                                "metadata": {"model": "Samsung M7"},
                            },
                        ],
                    }
                )
            )
            ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            assert ack["event"] == "relay.ack"
            assert ack["payload"]["registered"] == 2
            lamp_hub_id = next(
                m["hub_device_id"]
                for m in ack["payload"]["mappings"]
                if m["external_id"] == "AA:BB:CC:DD:EE:01"
            )

            # 2. Alexa status reflects connected phone relay
            status_resp = await client.get("/api/v1/alexa/status", headers=headers)
            st = status_resp.json()
            assert st["relay_connected"] is True
            assert st["relay_device_count"] == 2
            assert st["discoverable_devices"] == 2  # real BLE + real TV; mock duplicates hidden!

            # 3. Alexa Discovery sees only real devices (no duplicate mocks)
            disc = await client.post(
                "/api/v1/alexa/directives",
                headers=headers,
                json={
                    "directive": {
                        "header": {
                            "namespace": "Alexa.Discovery",
                            "name": "Discover",
                            "payloadVersion": "3",
                            "messageId": "d-relay",
                        },
                        "payload": {},
                    }
                },
            )
            names = {ep["friendlyName"] for ep in disc.json()["event"]["payload"]["endpoints"]}
            assert names == {"Desk Hue Lamp", "Office Monitor M7"}

            # 4. Alexa sends TurnOn -> Hub relays command over WS -> Phone executes & replies!
            turn_on_directive = {
                "directive": {
                    "header": {
                        "namespace": "Alexa.PowerController",
                        "name": "TurnOn",
                        "payloadVersion": "3",
                        "messageId": "rel-1",
                        "correlationToken": "corr-rel-1",
                    },
                    "endpoint": {
                        "endpointId": lamp_hub_id,
                        "scope": {"type": "BearerToken", "token": token},
                    },
                    "payload": {},
                }
            }
            lambda_task = asyncio.create_task(
                asyncio.to_thread(lambda_handler, turn_on_directive, None)
            )

            relayed = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            assert relayed["event"] == "relay.command"
            assert relayed["payload"]["provider"] == "phone_ble"
            assert relayed["payload"]["external_id"] == "AA:BB:CC:DD:EE:01"
            assert relayed["payload"]["capability"] == "power"
            assert relayed["payload"]["action"] == "turn_on"

            await ws.send(
                json.dumps(
                    {
                        "type": "relay.command_result",
                        "request_id": relayed["payload"]["request_id"],
                        "ok": True,
                        "state": {"power": True, "brightness": 85, "color_temp": 3000},
                    }
                )
            )

            alexa_resp = await asyncio.wait_for(lambda_task, timeout=5.0)
            assert alexa_resp["event"]["header"]["name"] == "Response"
            power_prop = next(
                p
                for p in alexa_resp["context"]["properties"]
                if p["namespace"] == "Alexa.PowerController"
            )
            assert power_prop["value"] == "ON"

            # 5. Phone pushes a passive BLE GATT update -> Hub ReportState reflects it immediately
            await ws.send(
                json.dumps(
                    {
                        "type": "relay.state_update",
                        "provider": "phone_ble",
                        "external_id": "AA:BB:CC:DD:EE:01",
                        "online": True,
                        "state": {"power": True, "brightness": 25, "color_temp": 2700},
                    }
                )
            )
            # Drain broadcasted device.state_changed events
            for _ in range(2):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                if (
                    msg["event"] == "device.state_changed"
                    and msg["payload"].get("source") == "phone_relay"
                ):
                    break

            report = await client.post(
                "/api/v1/alexa/directives",
                headers=headers,
                json={
                    "directive": {
                        "header": {
                            "namespace": "Alexa",
                            "name": "ReportState",
                            "payloadVersion": "3",
                            "messageId": "rs-1",
                            "correlationToken": "corr-rs",
                        },
                        "endpoint": {"endpointId": lamp_hub_id},
                        "payload": {},
                    }
                },
            )
            bri_prop = next(
                p
                for p in report.json()["context"]["properties"]
                if p["namespace"] == "Alexa.BrightnessController"
            )
            assert bri_prop["value"] == 25

        # 6. After phone disconnects, Alexa receives ENDPOINT_UNREACHABLE cleanly
        await asyncio.sleep(0.1)
        offline_resp = await client.post(
            "/api/v1/alexa/directives",
            headers=headers,
            json={
                "directive": {
                    "header": {
                        "namespace": "Alexa.PowerController",
                        "name": "TurnOff",
                        "payloadVersion": "3",
                        "messageId": "rel-off",
                        "correlationToken": "corr-off",
                    },
                    "endpoint": {"endpointId": lamp_hub_id},
                    "payload": {},
                }
            },
        )
        assert offline_resp.json()["event"]["header"]["name"] == "ErrorResponse"
        assert offline_resp.json()["event"]["payload"]["type"] == "ENDPOINT_UNREACHABLE"
