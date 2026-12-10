from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.samsung_tv_adapter import (
    SAMSUNG_TIZEN_APPS,
    SamsungTvAdapter,
    SamsungTvConfigRecord,
    SamsungTvInfo,
    build_launch_app_payload,
    build_wol_packet,
    normalize_mac,
    resolve_active_source,
)
from app.config import Settings
from app.main import create_app


class _FakeSamsungTvTransport:
    def __init__(
        self,
        *,
        ssdp_hosts: list[str] | None = None,
        infos: dict[str, SamsungTvInfo] | None = None,
        issued_token: str = "samsung-token-998877",
    ) -> None:
        self.ssdp_hosts = ssdp_hosts or []
        self.infos = infos or {}
        self.issued_token = issued_token
        self.wol_calls: list[tuple[str, str | None]] = []
        self.ws_calls: list[dict[str, Any]] = []

    async def ssdp_discover(self, timeout: float) -> list[str]:
        return list(self.ssdp_hosts)

    async def probe_info(self, host: str, timeout: float) -> SamsungTvInfo | None:
        return self.infos.get(host)

    async def send_wol(self, mac: str, host: str | None = None) -> None:
        self.wol_calls.append((mac, host))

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
        self.ws_calls.append(
            {
                "host": host,
                "payloads": list(payloads),
                "app_name": app_name,
                "token": token,
                "use_tls": use_tls,
            }
        )
        return token or self.issued_token


def test_wol_magic_packet_and_mac_normalization() -> None:
    assert normalize_mac("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    packet = build_wol_packet("AA:BB:CC:DD:EE:FF")
    assert len(packet) == 102
    assert packet[:6] == b"\xff" * 6
    assert packet[6:] == bytes.fromhex("AABBCCDDEEFF") * 16

    with pytest.raises(ValueError):
        normalize_mac("invalid-mac")


def test_resolve_active_source_and_native_launch_payload() -> None:
    assert (
        resolve_active_source(visible_app="YouTube", last_source="HDMI", power_on=True) == "YouTube"
    )
    assert resolve_active_source(visible_app=None, last_source="YouTube", power_on=True) == "HDMI"
    assert resolve_active_source(visible_app=None, last_source="Home", power_on=True) == "Home"
    assert resolve_active_source(visible_app=None, last_source=None, power_on=True) == "HDMI"
    assert (
        resolve_active_source(visible_app=None, last_source="Netflix", power_on=False) == "Netflix"
    )

    payload = build_launch_app_payload(SAMSUNG_TIZEN_APPS["YouTube"])
    assert payload["params"]["data"]["action_type"] == "NATIVE_LAUNCH"
    assert payload["params"]["data"]["appId"] == SAMSUNG_TIZEN_APPS["YouTube"]


@pytest.mark.asyncio
async def test_samsung_tv_pair_wol_ws_commands_and_token_persistence(
    tmp_path: Path,
) -> None:
    tv_host = "192.168.1.42"
    tv_mac = "AA:BB:CC:DD:EE:FF"
    transport = _FakeSamsungTvTransport(
        ssdp_hosts=[tv_host],
        infos={
            tv_host: SamsungTvInfo(
                host=tv_host,
                name="Samsung QLED 65",
                model_name="QE65Q80C",
                mac=tv_mac,
                power_on=True,
                token_auth_support=True,
            )
        },
        issued_token="tv-pairing-token-123",
    )

    persisted: dict[str, SamsungTvConfigRecord] = {}

    async def load_records() -> list[SamsungTvConfigRecord]:
        return list(persisted.values())

    async def save_record(rec: SamsungTvConfigRecord) -> None:
        persisted[rec.host] = rec

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'samsung_tv.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
    )
    app = create_app(settings)
    app.state.adapter_registry.register(
        SamsungTvAdapter(
            transport=transport,
            load_records=load_records,
            save_record=save_record,
        )
    )

    async with app.router.lifespan_context(app):
        asgi = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=asgi, base_url="http://testserver") as ac:
            reg = await ac.post(
                "/api/v1/auth/register",
                json={
                    "email": "tv@example.com",
                    "password": "StrongPassword123!",
                    "display_name": "TV Owner",
                },
            )
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            # 1. Add & pair Samsung TV by IP
            added = await ac.post(
                "/api/v1/devices/samsung-tv",
                headers=headers,
                json={"host": tv_host, "room_name": "Living Room"},
            )
            assert added.status_code == 201
            tv = added.json()
            assert tv["provider"] == "samsung_tv"
            assert tv["name"] == "Samsung QLED 65"
            assert tv["metadata_json"]["mac"] == tv_mac
            assert tv["metadata_json"]["paired"] is True
            assert persisted[tv_host].token == "tv-pairing-token-123"

            # 2. Launch YouTube app -> reuses persisted token
            yt = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={
                    "capability": "media_source",
                    "action": "select",
                    "params": {"source": "YouTube"},
                },
            )
            assert yt.status_code == 200
            assert yt.json()["device"]["state"]["source"] == "YouTube"
            last_ws = transport.ws_calls[-1]
            assert last_ws["token"] == "tv-pairing-token-123"
            assert (
                last_ws["payloads"][0]["params"]["data"]["appId"] == SAMSUNG_TIZEN_APPS["YouTube"]
            )

            # 3. Adjust volume & mute
            vol = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={"capability": "audio_volume", "action": "adjust", "params": {"delta": 2}},
            )
            assert vol.status_code == 200
            assert len(transport.ws_calls[-1]["payloads"]) == 2
            assert transport.ws_calls[-1]["payloads"][0]["params"]["DataOfCmd"] == "KEY_VOLUP"

            mute = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={
                    "capability": "audio_volume",
                    "action": "set_mute",
                    "params": {"muted": True},
                },
            )
            assert mute.status_code == 200
            assert mute.json()["device"]["state"]["muted"] is True
            assert transport.ws_calls[-1]["payloads"][0]["params"]["DataOfCmd"] == "KEY_MUTE"

            # 4. Send arbitrary remote key (KEY_HOME)
            home_key = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={
                    "capability": "media_source",
                    "action": "send_key",
                    "params": {"key": "KEY_HOME"},
                },
            )
            assert home_key.status_code == 200
            assert transport.ws_calls[-1]["payloads"][0]["params"]["DataOfCmd"] == "KEY_HOME"

            # 5. Power off sends KEY_POWER
            off = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={"capability": "power", "action": "turn_off", "params": {}},
            )
            assert off.status_code == 200
            assert off.json()["device"]["state"]["power"] is False
            assert transport.ws_calls[-1]["payloads"][0]["params"]["DataOfCmd"] == "KEY_POWER"

            # 6. Power on sends Wake-on-LAN magic packet using auto-detected MAC
            on = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={"capability": "power", "action": "turn_on", "params": {}},
            )
            assert on.status_code == 200
            assert on.json()["device"]["state"]["power"] is True
            assert transport.wol_calls == [(tv_mac, tv_host)]

            # 7. Launching an app while TV is off wakes it via WoL first
            await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={"capability": "power", "action": "turn_off", "params": {}},
            )
            wol_before = len(transport.wol_calls)
            launch_while_off = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={
                    "capability": "media_source",
                    "action": "select",
                    "params": {"source": "Netflix"},
                },
            )
            assert launch_while_off.status_code == 200
            assert launch_while_off.json()["device"]["state"]["power"] is True
            assert launch_while_off.json()["device"]["state"]["source"] == "Netflix"
            assert len(transport.wol_calls) == wol_before + 1

            # 8. Invalid remote key (missing KEY_ prefix) rejected with 400
            bad_key = await ac.post(
                f"/api/v1/devices/{tv['id']}/commands",
                headers=headers,
                json={
                    "capability": "media_source",
                    "action": "send_key",
                    "params": {"key": "HOME"},
                },
            )
            assert bad_key.status_code == 400

            # 9. SSDP discover returns the TV with detected active foreground app
            transport.infos[tv_host] = SamsungTvInfo(
                host=tv_host,
                name="Samsung QLED 65",
                model_name="QE65Q80C",
                mac=tv_mac,
                power_on=True,
                token_auth_support=True,
                installed_apps=["YouTube", "Netflix"],
                visible_app="YouTube",
            )
            disc = await ac.post("/api/v1/devices/discover", headers=headers)
            assert disc.status_code == 200
            assert any(d["provider"] == "samsung_tv" for d in disc.json())
