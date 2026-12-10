from __future__ import annotations

import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from app.adapters.hue_ble_adapter import (
    DEVICE_MODEL_CHAR_UUID,
    HUE_ADVERTISING_SERVICE_UUID,
    HUE_BRIGHTNESS_CHAR_UUID,
    HUE_COLOR_TEMP_CHAR_UUID,
    HUE_COLOR_XY_CHAR_UUID,
    HUE_NAME_CHAR_UUID,
    HUE_POWER_CHAR_UUID,
    SIGNIFY_MANUFACTURER_ID,
    BleScannedDevice,
    HueBleAdapter,
    hue_brightness_to_percent,
    hue_bytes_to_xy,
    hue_mired_bytes_to_kelvin,
    is_hue_advertisement,
    kelvin_to_hue_mired_bytes,
    percent_to_hue_brightness,
    xy_to_hue_bytes,
)
from app.config import Settings
from app.main import create_app


class _FakeBleSession:
    def __init__(self, chars: dict[str, bytes], writes: list[tuple[str, bytes]]) -> None:
        self._chars = chars
        self._writes = writes

    def characteristic_uuids(self) -> set[str]:
        return set(self._chars.keys())

    async def read_char(self, uuid: str) -> bytes:
        return self._chars[uuid.lower()]

    async def write_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        self._chars[uuid.lower()] = data
        self._writes.append((uuid.lower(), data))


class _FakeBleTransport:
    def __init__(
        self,
        scanned: list[BleScannedDevice],
        device_chars: dict[str, dict[str, bytes]],
        *,
        fail_scan: bool = False,
    ) -> None:
        self.scanned = scanned
        self.device_chars = device_chars
        self.fail_scan = fail_scan
        self.writes: dict[str, list[tuple[str, bytes]]] = {}

    async def scan(self, timeout: float) -> list[BleScannedDevice]:
        if self.fail_scan:
            raise RuntimeError("Bluetooth adapter not found")
        return list(self.scanned)

    @asynccontextmanager
    async def connect(self, address: str, timeout: float) -> AsyncIterator[_FakeBleSession]:
        if address not in self.device_chars:
            raise ConnectionError(f"Cannot connect to {address}")
        log = self.writes.setdefault(address, [])
        yield _FakeBleSession(self.device_chars[address], log)


def test_hue_ble_binary_codecs_round_trip() -> None:
    assert percent_to_hue_brightness(100) == b"\xfe"
    assert percent_to_hue_brightness(50) == bytes([127])
    assert hue_brightness_to_percent(b"\xfe") == 100
    assert hue_brightness_to_percent(bytes([127])) == 50

    ct_bytes = kelvin_to_hue_mired_bytes(4000)
    assert ct_bytes == struct.pack("<H", 250)
    assert hue_mired_bytes_to_kelvin(ct_bytes) == 4000
    assert hue_mired_bytes_to_kelvin(b"\xff\xff") is None

    xy_bytes = xy_to_hue_bytes(0.5, 0.25)
    decoded_xy = hue_bytes_to_xy(xy_bytes)
    assert decoded_xy is not None
    assert abs(decoded_xy["x"] - 0.5) < 0.001
    assert abs(decoded_xy["y"] - 0.25) < 0.001
    assert hue_bytes_to_xy(b"\xff\xff\xff\xff") is None


def test_hue_advertisement_filtering() -> None:
    hue_by_service = BleScannedDevice(
        address="AA:BB:CC:DD:EE:01",
        name="Hue Lamp",
        service_uuids=[HUE_ADVERTISING_SERVICE_UUID],
    )
    hue_by_mfr = BleScannedDevice(
        address="AA:BB:CC:DD:EE:02",
        name="Desk",
        manufacturer_ids=[SIGNIFY_MANUFACTURER_ID],
    )
    unrelated = BleScannedDevice(
        address="11:22:33:44:55:66",
        name="AirPods",
        service_uuids=["0000180f-0000-1000-8000-00805f9b34fb"],
    )

    assert is_hue_advertisement(hue_by_service, set()) is True
    assert is_hue_advertisement(hue_by_mfr, set()) is True
    assert is_hue_advertisement(unrelated, set()) is False
    assert is_hue_advertisement(unrelated, {"11:22:33:44:55:66"}) is True


@pytest.mark.asyncio
async def test_hue_ble_discover_and_execute_commands_via_api(tmp_path: Path) -> None:
    addr = "C4:8E:8F:12:34:56"
    transport = _FakeBleTransport(
        scanned=[
            BleScannedDevice(
                address=addr,
                name="Hue color lamp 1",
                rssi=-52,
                service_uuids=[HUE_ADVERTISING_SERVICE_UUID],
            ),
            BleScannedDevice(
                address="99:88:77:66:55:44",
                name="Random Speaker",
                service_uuids=["0000180a-0000-1000-8000-00805f9b34fb"],
            ),
        ],
        device_chars={
            addr: {
                HUE_POWER_CHAR_UUID: b"\x01",
                HUE_BRIGHTNESS_CHAR_UUID: percent_to_hue_brightness(60),
                HUE_COLOR_TEMP_CHAR_UUID: kelvin_to_hue_mired_bytes(3000),
                HUE_COLOR_XY_CHAR_UUID: xy_to_hue_bytes(0.45, 0.41),
                HUE_NAME_CHAR_UUID: b"Living Room Hue Strip",
                DEVICE_MODEL_CHAR_UUID: b"LCL001",
            }
        },
    )

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'hue_ble.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
    )
    app = create_app(settings)
    app.state.adapter_registry.register(HueBleAdapter(transport=transport))

    async with app.router.lifespan_context(app):
        asgi = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=asgi, base_url="http://testserver") as ac:
            reg = await ac.post(
                "/api/v1/auth/register",
                json={
                    "email": "hue@example.com",
                    "password": "StrongPassword123!",
                    "display_name": "Hue Owner",
                },
            )
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            # Discover via REST API
            disc = await ac.post("/api/v1/devices/discover", headers=headers)
            assert disc.status_code == 200
            devices = disc.json()
            assert len(devices) == 1
            bulb = devices[0]
            assert bulb["provider"] == "hue_ble"
            assert bulb["external_id"] == addr
            assert bulb["name"] == "Living Room Hue Strip"
            assert bulb["metadata_json"]["model"] == "LCL001"
            assert bulb["metadata_json"]["paired"] is True
            assert bulb["state"]["power"] is True
            assert bulb["state"]["brightness"] == 60
            assert bulb["state"]["color_temp"] == 3003  # round(1e6 / 333)

            # Brightness command writes power=1 + brightness byte
            cmd_bri = await ac.post(
                f"/api/v1/devices/{bulb['id']}/commands",
                headers=headers,
                json={"capability": "brightness", "action": "set", "params": {"level": 80}},
            )
            assert cmd_bri.status_code == 200
            assert cmd_bri.json()["device"]["state"]["brightness"] == 80
            assert (HUE_BRIGHTNESS_CHAR_UUID, percent_to_hue_brightness(80)) in transport.writes[
                addr
            ]

            # Color temp command writes mired little-endian
            cmd_ct = await ac.post(
                f"/api/v1/devices/{bulb['id']}/commands",
                headers=headers,
                json={"capability": "color_temp", "action": "set", "params": {"kelvin": 4000}},
            )
            assert cmd_ct.status_code == 200
            assert (HUE_COLOR_TEMP_CHAR_UUID, kelvin_to_hue_mired_bytes(4000)) in transport.writes[
                addr
            ]

            # Color XY command writes 4-byte little-endian XY
            cmd_xy = await ac.post(
                f"/api/v1/devices/{bulb['id']}/commands",
                headers=headers,
                json={
                    "capability": "color_xy",
                    "action": "set",
                    "params": {"x": 0.675, "y": 0.322},
                },
            )
            assert cmd_xy.status_code == 200
            assert (HUE_COLOR_XY_CHAR_UUID, xy_to_hue_bytes(0.675, 0.322)) in transport.writes[addr]

            # Power off writes 0x00
            cmd_off = await ac.post(
                f"/api/v1/devices/{bulb['id']}/commands",
                headers=headers,
                json={"capability": "power", "action": "turn_off", "params": {}},
            )
            assert cmd_off.status_code == 200
            assert cmd_off.json()["device"]["state"]["power"] is False
            assert transport.writes[addr][-1] == (HUE_POWER_CHAR_UUID, b"\x00")


@pytest.mark.asyncio
async def test_hue_ble_gracefully_handles_missing_bluetooth() -> None:
    transport = _FakeBleTransport(scanned=[], device_chars={}, fail_scan=True)
    adapter = HueBleAdapter(transport=transport)
    assert await adapter.discover() == []


@pytest.mark.asyncio
async def test_hue_ble_unbonded_probe_fallback_and_brightness_zero() -> None:
    unbonded_addr = "AA:11:22:33:44:55"
    transport = _FakeBleTransport(
        scanned=[
            BleScannedDevice(
                address=unbonded_addr,
                name="Hue Filament",
                rssi=-60,
                service_uuids=[HUE_ADVERTISING_SERVICE_UUID],
            )
        ],
        device_chars={},  # connect raises ConnectionError (unbonded)
    )
    adapter = HueBleAdapter(transport=transport)
    found = await adapter.discover()
    assert len(found) == 1
    assert found[0].metadata["paired"] is False
    assert "probe_note" in found[0].metadata

    # Writing to unreachable/unbonded bulb raises RuntimeError
    with pytest.raises(RuntimeError, match="Hue BLE command failed"):
        await adapter.execute_command(
            external_id=unbonded_addr,
            current_state={"power": False, "brightness": 50},
            capability="power",
            action="turn_on",
            params={},
        )

    # Setting brightness=0 turns bulb off without writing brightness byte
    transport.device_chars[unbonded_addr] = {
        HUE_POWER_CHAR_UUID: b"\x01",
        HUE_BRIGHTNESS_CHAR_UUID: percent_to_hue_brightness(50),
    }
    state = await adapter.execute_command(
        external_id=unbonded_addr,
        current_state={"power": True, "brightness": 50},
        capability="brightness",
        action="set",
        params={"level": 0},
    )
    assert state["power"] is False
    assert state["brightness"] == 0
    assert transport.writes[unbonded_addr] == [(HUE_POWER_CHAR_UUID, b"\x00")]
