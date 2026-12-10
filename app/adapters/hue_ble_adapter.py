from __future__ import annotations

import asyncio
import logging
import struct
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.adapters.base import DeviceAdapter, DiscoveredDevice

logger = logging.getLogger(__name__)

# Philips Hue Bluetooth LE (Signify) UUIDs
HUE_ADVERTISING_SERVICE_UUID = "0000fe0f-0000-1000-8000-00805f9b34fb"
HUE_LIGHT_CONTROL_SERVICE_UUID = "932c32bd-0000-47a2-835a-a8d455b859dd"
HUE_POWER_CHAR_UUID = "932c32bd-0002-47a2-835a-a8d455b859dd"
HUE_BRIGHTNESS_CHAR_UUID = "932c32bd-0003-47a2-835a-a8d455b859dd"
HUE_COLOR_TEMP_CHAR_UUID = "932c32bd-0004-47a2-835a-a8d455b859dd"
HUE_COLOR_XY_CHAR_UUID = "932c32bd-0005-47a2-835a-a8d455b859dd"
HUE_NAME_CHAR_UUID = "97fe6561-0003-4f62-86e9-b71ee2da3d22"
DEVICE_MODEL_CHAR_UUID = "00002a24-0000-1000-8000-00805f9b34fb"

SIGNIFY_MANUFACTURER_ID = 0x010B  # Signify Netherlands B.V. (Philips Hue)


# --- Hue BLE binary codecs ---


def percent_to_hue_brightness(percent: int) -> bytes:
    clamped = max(0, min(100, int(percent)))
    raw = max(1, min(254, round(clamped / 100.0 * 254)))
    return bytes([raw])


def hue_brightness_to_percent(raw: bytes) -> int:
    if not raw:
        return 0
    val = int(raw[0])
    if val <= 0:
        return 0
    return max(1, min(100, round(val / 254.0 * 100)))


def kelvin_to_hue_mired_bytes(kelvin: int) -> bytes:
    clamped_k = max(2000, min(6500, int(kelvin)))
    mired = max(153, min(500, round(1_000_000 / clamped_k)))
    return struct.pack("<H", mired)


def hue_mired_bytes_to_kelvin(raw: bytes) -> int | None:
    if len(raw) < 2:
        return None
    (mired,) = struct.unpack("<H", raw[:2])
    if mired == 0 or mired == 0xFFFF:
        return None
    return max(2000, min(6500, round(1_000_000 / mired)))


def xy_to_hue_bytes(x: float, y: float) -> bytes:
    cx = max(0.0, min(1.0, float(x)))
    cy = max(0.0, min(1.0, float(y)))
    return struct.pack("<HH", round(cx * 0xFFFF), round(cy * 0xFFFF))


def hue_bytes_to_xy(raw: bytes) -> dict[str, float] | None:
    if len(raw) < 4:
        return None
    xi, yi = struct.unpack("<HH", raw[:4])
    if xi == 0xFFFF and yi == 0xFFFF:
        return None
    return {
        "x": round(xi / 0xFFFF, 4),
        "y": round(yi / 0xFFFF, 4),
    }


# --- BLE transport abstraction (enables deterministic unit/API tests) ---


@dataclass
class BleScannedDevice:
    address: str
    name: str | None = None
    rssi: int | None = None
    service_uuids: list[str] = field(default_factory=list)
    manufacturer_ids: list[int] = field(default_factory=list)


class BleDeviceSession(Protocol):
    def characteristic_uuids(self) -> set[str]: ...

    async def read_char(self, uuid: str) -> bytes: ...

    async def write_char(self, uuid: str, data: bytes, response: bool = True) -> None: ...


class BleTransport(Protocol):
    async def scan(self, timeout: float) -> list[BleScannedDevice]: ...

    def connect(
        self, address: str, timeout: float
    ) -> AbstractAsyncContextManager[BleDeviceSession]: ...


class _BleakDeviceSession:
    def __init__(self, client: Any) -> None:
        self._client = client

    def characteristic_uuids(self) -> set[str]:
        uuids: set[str] = set()
        for service in self._client.services:
            for char in service.characteristics:
                uuids.add(str(char.uuid).lower())
        return uuids

    async def read_char(self, uuid: str) -> bytes:
        return bytes(await self._client.read_gatt_char(uuid))

    async def write_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        await self._client.write_gatt_char(uuid, data, response=response)


class BleakTransport:
    """Real Bluetooth Low Energy transport backed by `bleak` (CoreBluetooth on macOS, BlueZ on Linux)."""

    async def scan(self, timeout: float) -> list[BleScannedDevice]:
        from bleak import BleakScanner

        discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)
        results: list[BleScannedDevice] = []
        for address, pair in discovered.items():
            device, adv = pair
            service_uuids = [str(u).lower() for u in (adv.service_uuids or [])]
            manufacturer_ids = [int(k) for k in (adv.manufacturer_data or {}).keys()]
            results.append(
                BleScannedDevice(
                    address=str(device.address or address),
                    name=adv.local_name or device.name,
                    rssi=adv.rssi,
                    service_uuids=service_uuids,
                    manufacturer_ids=manufacturer_ids,
                )
            )
        return results

    @asynccontextmanager
    async def connect(self, address: str, timeout: float) -> AsyncIterator[BleDeviceSession]:
        from bleak import BleakClient

        async with BleakClient(address, timeout=timeout) as client:
            yield _BleakDeviceSession(client)


def is_hue_advertisement(device: BleScannedDevice, known_addresses: set[str]) -> bool:
    if device.address.lower() in known_addresses:
        return True
    uuids = {u.lower() for u in device.service_uuids}
    if HUE_ADVERTISING_SERVICE_UUID in uuids or HUE_LIGHT_CONTROL_SERVICE_UUID in uuids:
        return True
    if SIGNIFY_MANUFACTURER_ID in device.manufacturer_ids:
        return True
    return False


class HueBleAdapter(DeviceAdapter):
    """Live Philips Hue Bluetooth LE device adapter (power, brightness, color_temp, color_xy)."""

    provider_name = "hue_ble"

    def __init__(
        self,
        *,
        transport: BleTransport | None = None,
        scan_timeout: float = 5.0,
        connect_timeout: float = 10.0,
        known_addresses: list[str] | None = None,
    ) -> None:
        self._transport: BleTransport = transport or BleakTransport()
        self._scan_timeout = scan_timeout
        self._connect_timeout = connect_timeout
        self._known_addresses = [addr.strip() for addr in (known_addresses or []) if addr.strip()]
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, address: str) -> asyncio.Lock:
        key = address.lower()
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def _probe_device(
        self,
        address: str,
        advertised_name: str | None,
        rssi: int | None,
    ) -> DiscoveredDevice:
        capabilities = ["power", "brightness", "color_temp", "color_xy"]
        state: dict[str, Any] = {
            "power": False,
            "brightness": 100,
            "color_temp": 3000,
        }
        name = advertised_name or f"Philips Hue ({address[-5:]})"
        metadata: dict[str, Any] = {
            "transport": "bluetooth_le",
            "address": address,
            "paired": False,
        }
        if rssi is not None:
            metadata["rssi"] = rssi

        async with self._get_lock(address):
            try:
                async with self._transport.connect(
                    address, timeout=self._connect_timeout
                ) as session:
                    chars = session.characteristic_uuids()
                    detected_caps: list[str] = []
                    if HUE_POWER_CHAR_UUID in chars:
                        detected_caps.append("power")
                    if HUE_BRIGHTNESS_CHAR_UUID in chars:
                        detected_caps.append("brightness")
                    if HUE_COLOR_TEMP_CHAR_UUID in chars:
                        detected_caps.append("color_temp")
                    if HUE_COLOR_XY_CHAR_UUID in chars:
                        detected_caps.append("color_xy")
                    if detected_caps:
                        capabilities = detected_caps

                    if HUE_POWER_CHAR_UUID in chars:
                        raw_power = await session.read_char(HUE_POWER_CHAR_UUID)
                        state["power"] = bool(raw_power and raw_power[0] != 0)
                        metadata["paired"] = True

                    if HUE_BRIGHTNESS_CHAR_UUID in chars:
                        raw_bri = await session.read_char(HUE_BRIGHTNESS_CHAR_UUID)
                        state["brightness"] = hue_brightness_to_percent(raw_bri)

                    if HUE_COLOR_TEMP_CHAR_UUID in chars:
                        raw_ct = await session.read_char(HUE_COLOR_TEMP_CHAR_UUID)
                        kelvin = hue_mired_bytes_to_kelvin(raw_ct)
                        if kelvin is not None:
                            state["color_temp"] = kelvin

                    if HUE_COLOR_XY_CHAR_UUID in chars:
                        raw_xy = await session.read_char(HUE_COLOR_XY_CHAR_UUID)
                        xy = hue_bytes_to_xy(raw_xy)
                        if xy is not None:
                            state["color_xy"] = xy

                    if HUE_NAME_CHAR_UUID in chars:
                        try:
                            raw_name = await session.read_char(HUE_NAME_CHAR_UUID)
                            decoded = (
                                raw_name.decode("utf-8", errors="ignore").strip("\x00 ").strip()
                            )
                            if decoded:
                                name = decoded
                        except Exception:
                            pass

                    if DEVICE_MODEL_CHAR_UUID in chars:
                        try:
                            raw_model = await session.read_char(DEVICE_MODEL_CHAR_UUID)
                            model = (
                                raw_model.decode("utf-8", errors="ignore").strip("\x00 ").strip()
                            )
                            if model:
                                metadata["model"] = model
                        except Exception:
                            pass
            except Exception as exc:
                logger.warning("Hue BLE probe for %s did not read GATT state: %s", address, exc)
                metadata["probe_note"] = str(exc)

        return DiscoveredDevice(
            provider=self.provider_name,
            external_id=address,
            name=name,
            device_type="light",
            capabilities=capabilities,
            state=state,
            room_name=None,
            online=True,
            metadata=metadata,
        )

    async def discover(self) -> list[DiscoveredDevice]:
        known_lower = {addr.lower() for addr in self._known_addresses}
        try:
            scanned = await self._transport.scan(timeout=self._scan_timeout)
        except Exception as exc:
            logger.warning("Hue BLE scan skipped/failed (Bluetooth unavailable?): %s", exc)
            return []

        candidates: dict[str, BleScannedDevice] = {}
        for item in scanned:
            if is_hue_advertisement(item, known_lower):
                candidates[item.address.lower()] = item

        for addr in self._known_addresses:
            if addr.lower() not in candidates:
                candidates[addr.lower()] = BleScannedDevice(address=addr)

        discovered: list[DiscoveredDevice] = []
        for item in candidates.values():
            discovered.append(
                await self._probe_device(
                    address=item.address,
                    advertised_name=item.name,
                    rssi=item.rssi,
                )
            )
        return discovered

    async def execute_command(
        self,
        external_id: str,
        current_state: dict[str, Any],
        capability: str,
        action: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        new_state = dict(current_state)
        writes: list[tuple[str, bytes]] = []

        if capability == "power":
            if action == "turn_on":
                new_state["power"] = True
                writes.append((HUE_POWER_CHAR_UUID, b"\x01"))
            elif action == "turn_off":
                new_state["power"] = False
                writes.append((HUE_POWER_CHAR_UUID, b"\x00"))
            elif action == "toggle":
                target = not bool(new_state.get("power", False))
                new_state["power"] = target
                writes.append((HUE_POWER_CHAR_UUID, b"\x01" if target else b"\x00"))
            else:
                raise ValueError(f"Unsupported power action: {action}")

        elif capability == "brightness":
            if action == "set":
                level = max(0, min(100, int(params["level"])))
            elif action == "adjust":
                delta = int(params["delta"])
                level = max(0, min(100, int(new_state.get("brightness", 0)) + delta))
            else:
                raise ValueError(f"Unsupported brightness action: {action}")

            new_state["brightness"] = level
            if level == 0:
                new_state["power"] = False
                writes.append((HUE_POWER_CHAR_UUID, b"\x00"))
            else:
                new_state["power"] = True
                writes.append((HUE_POWER_CHAR_UUID, b"\x01"))
                writes.append((HUE_BRIGHTNESS_CHAR_UUID, percent_to_hue_brightness(level)))

        elif capability == "color_temp":
            if action != "set":
                raise ValueError(f"Unsupported color_temp action: {action}")
            kelvin = max(2000, min(6500, int(params["kelvin"])))
            new_state["color_temp"] = kelvin
            new_state["power"] = True
            writes.append((HUE_POWER_CHAR_UUID, b"\x01"))
            writes.append((HUE_COLOR_TEMP_CHAR_UUID, kelvin_to_hue_mired_bytes(kelvin)))

        elif capability == "color_xy":
            if action != "set":
                raise ValueError(f"Unsupported color_xy action: {action}")
            x = max(0.0, min(1.0, float(params["x"])))
            y = max(0.0, min(1.0, float(params["y"])))
            new_state["color_xy"] = {"x": round(x, 4), "y": round(y, 4)}
            new_state["power"] = True
            writes.append((HUE_POWER_CHAR_UUID, b"\x01"))
            writes.append((HUE_COLOR_XY_CHAR_UUID, xy_to_hue_bytes(x, y)))

        else:
            raise ValueError(f"Unsupported Hue BLE capability: {capability}")

        async with self._get_lock(external_id):
            try:
                async with self._transport.connect(
                    external_id, timeout=self._connect_timeout
                ) as session:
                    for char_uuid, payload in writes:
                        await session.write_char(char_uuid, payload, response=True)
            except Exception as exc:
                raise RuntimeError(
                    f"Hue BLE command failed for {external_id}: {exc}. "
                    "Ensure the light is powered on, in Bluetooth range, and paired/bonded with this host."
                ) from exc

        return new_state
