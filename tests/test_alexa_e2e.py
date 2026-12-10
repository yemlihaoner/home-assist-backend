from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import websockets

from alexa_lambda.handler import lambda_handler


@pytest.mark.asyncio
async def test_alexa_lambda_to_hub_to_websocket_e2e(
    live_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end test: Alexa Smart Home v3 directive -> alexa_lambda -> live FastAPI Hub -> WebSocket client."""
    monkeypatch.setenv("HOME_ASSIST_BASE_URL", live_server_url)

    async with httpx.AsyncClient(base_url=live_server_url) as client:
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "echo@example.com",
                "password": "StrongPassword123!",
                "display_name": "Echo Owner",
            },
        )
        assert reg.status_code == 201
        user_token = reg.json()["access_token"]

        # Link Alexa OAuth2 account and obtain an Alexa-scoped bearer token
        authz = await client.post(
            "/api/v1/oauth/authorize",
            headers={"Authorization": f"Bearer {user_token}"},
            json={
                "client_id": "test-alexa-client",
                "redirect_uri": "https://pitangui.amazon.com/api/skill/link/ECHO",
            },
        )
        token_resp = await client.post(
            "/api/v1/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "test-alexa-client",
                "client_secret": "test-alexa-secret",
                "code": authz.json()["code"],
                "redirect_uri": "https://pitangui.amazon.com/api/skill/link/ECHO",
            },
        )
        alexa_token = token_resp.json()["access_token"]

    # 1. Alexa Discovery via real Lambda handler
    discover_directive = {
        "directive": {
            "header": {
                "namespace": "Alexa.Discovery",
                "name": "Discover",
                "payloadVersion": "3",
                "messageId": "disc-001",
            },
            "payload": {"scope": {"type": "BearerToken", "token": alexa_token}},
        }
    }
    discover_resp = await asyncio.to_thread(lambda_handler, discover_directive, None)
    endpoints = discover_resp["event"]["payload"]["endpoints"]
    assert len(endpoints) == 3
    hue_ep = next(ep for ep in endpoints if ep["friendlyName"] == "Living Room Hue Light")
    tv_ep = next(ep for ep in endpoints if ep["friendlyName"] == "Samsung Smart TV")

    # 2. Connect a simulated mobile WebSocket client and send Alexa voice directives
    ws_url = live_server_url.replace("http://", "ws://") + f"/ws/v1/events?token={user_token}"
    async with websockets.connect(ws_url) as ws:
        turn_on_hue = {
            "directive": {
                "header": {
                    "namespace": "Alexa.BrightnessController",
                    "name": "SetBrightness",
                    "payloadVersion": "3",
                    "messageId": "cmd-001",
                    "correlationToken": "corr-hue-1",
                },
                "endpoint": {
                    "endpointId": hue_ep["endpointId"],
                    "scope": {"type": "BearerToken", "token": alexa_token},
                },
                "payload": {"brightness": 65},
            }
        }
        alexa_resp = await asyncio.to_thread(lambda_handler, turn_on_hue, None)
        assert alexa_resp["event"]["header"]["name"] == "Response"
        assert alexa_resp["event"]["header"]["correlationToken"] == "corr-hue-1"

        # Mobile client immediately receives real-time update triggered by Alexa!
        ws_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
        assert ws_msg["event"] == "device.state_changed"
        assert ws_msg["payload"]["source"] == "alexa"
        assert ws_msg["payload"]["device"]["id"] == hue_ep["endpointId"]
        assert ws_msg["payload"]["device"]["state"]["brightness"] == 65
        assert ws_msg["payload"]["device"]["state"]["power"] is True

        # 3. Adjust Samsung TV volume via Alexa Speaker interface
        tv_vol = {
            "directive": {
                "header": {
                    "namespace": "Alexa.Speaker",
                    "name": "SetVolume",
                    "payloadVersion": "3",
                    "messageId": "cmd-002",
                    "correlationToken": "corr-tv-1",
                },
                "endpoint": {
                    "endpointId": tv_ep["endpointId"],
                    "scope": {"type": "BearerToken", "token": alexa_token},
                },
                "payload": {"volume": 42},
            }
        }
        tv_resp = await asyncio.to_thread(lambda_handler, tv_vol, None)
        assert tv_resp["event"]["header"]["name"] == "Response"

        ws_tv_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
        assert ws_tv_msg["payload"]["source"] == "alexa"
        assert ws_tv_msg["payload"]["device"]["id"] == tv_ep["endpointId"]
        assert ws_tv_msg["payload"]["device"]["state"]["volume"] == 42


def test_alexa_lambda_missing_token_returns_valid_alexa_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME_ASSIST_BASE_URL", "http://127.0.0.1:9999")
    resp = lambda_handler(
        {
            "directive": {
                "header": {
                    "namespace": "Alexa.PowerController",
                    "name": "TurnOn",
                    "correlationToken": "c1",
                },
                "endpoint": {"endpointId": "dev-1"},
                "payload": {},
            }
        }
    )
    assert resp["event"]["header"]["name"] == "ErrorResponse"
    assert resp["event"]["payload"]["type"] == "INVALID_AUTHORIZATION_CREDENTIAL"
