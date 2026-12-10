from __future__ import annotations

from typing import Any

from app.adapters.base import DeviceAdapter, DiscoveredDevice


class MockSmartHomeAdapter(DeviceAdapter):
    """Deterministic virtual devices matching Philips Hue BLE + Samsung Smart TV for dev & E2E tests."""

    provider_name = "mock"

    def __init__(self) -> None:
        self._catalog: list[DiscoveredDevice] = [
            DiscoveredDevice(
                provider=self.provider_name,
                external_id="hue-ble-living-01",
                name="Living Room Hue Light",
                device_type="light",
                room_name="Living Room",
                capabilities=["power", "brightness", "color_temp", "color_xy"],
                state={
                    "power": False,
                    "brightness": 80,
                    "color_temp": 3000,
                    "color_xy": {"x": 0.4573, "y": 0.41},
                },
                metadata={
                    "model": "Philips Hue White & Color Ambiance (BLE)",
                    "transport": "bluetooth_le",
                },
            ),
            DiscoveredDevice(
                provider=self.provider_name,
                external_id="hue-ble-bedroom-01",
                name="Bedroom Hue Lamp",
                device_type="light",
                room_name="Bedroom",
                capabilities=["power", "brightness", "color_temp"],
                state={
                    "power": False,
                    "brightness": 50,
                    "color_temp": 2700,
                },
                metadata={"model": "Philips Hue White Ambiance (BLE)", "transport": "bluetooth_le"},
            ),
            DiscoveredDevice(
                provider=self.provider_name,
                external_id="samsung-tv-living-01",
                name="Samsung Smart TV",
                device_type="tv",
                room_name="Living Room",
                capabilities=["power", "audio_volume", "media_source"],
                state={
                    "power": False,
                    "volume": 20,
                    "muted": False,
                    "source": "HDMI1",
                    "available_sources": ["HDMI1", "HDMI2", "YouTube", "Netflix"],
                },
                metadata={"model": "Samsung QLED Tizen TV", "transport": "smartthings_and_wol"},
            ),
        ]

    async def discover(self) -> list[DiscoveredDevice]:
        return list(self._catalog)

    async def execute_command(
        self,
        external_id: str,
        current_state: dict[str, Any],
        capability: str,
        action: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        new_state = dict(current_state)

        if capability == "power":
            if action == "turn_on":
                new_state["power"] = True
            elif action == "turn_off":
                new_state["power"] = False
            elif action == "toggle":
                new_state["power"] = not bool(new_state.get("power", False))
            else:
                raise ValueError(f"Unsupported power action: {action}")

        elif capability == "brightness":
            if action == "set":
                level = int(params["level"])
                new_state["brightness"] = max(0, min(100, level))
                new_state["power"] = new_state["brightness"] > 0
            elif action == "adjust":
                delta = int(params["delta"])
                current = int(new_state.get("brightness", 0))
                new_state["brightness"] = max(0, min(100, current + delta))
                new_state["power"] = new_state["brightness"] > 0
            else:
                raise ValueError(f"Unsupported brightness action: {action}")

        elif capability == "color_temp":
            if action == "set":
                kelvin = int(params["kelvin"])
                new_state["color_temp"] = max(2000, min(6500, kelvin))
                new_state["power"] = True
            else:
                raise ValueError(f"Unsupported color_temp action: {action}")

        elif capability == "color_xy":
            if action == "set":
                x = float(params["x"])
                y = float(params["y"])
                new_state["color_xy"] = {"x": max(0.0, min(1.0, x)), "y": max(0.0, min(1.0, y))}
                new_state["power"] = True
            else:
                raise ValueError(f"Unsupported color_xy action: {action}")

        elif capability == "audio_volume":
            if action == "set":
                volume = int(params["volume"])
                new_state["volume"] = max(0, min(100, volume))
                if new_state["volume"] > 0:
                    new_state["muted"] = False
            elif action == "adjust":
                delta = int(params["delta"])
                current = int(new_state.get("volume", 0))
                new_state["volume"] = max(0, min(100, current + delta))
            elif action == "set_mute":
                new_state["muted"] = bool(params["muted"])
            else:
                raise ValueError(f"Unsupported audio_volume action: {action}")

        elif capability == "media_source":
            if action == "select":
                source = str(params["source"])
                new_state["source"] = source
                new_state["power"] = True
            else:
                raise ValueError(f"Unsupported media_source action: {action}")

        else:
            raise ValueError(f"Unsupported capability: {capability}")

        return new_state
