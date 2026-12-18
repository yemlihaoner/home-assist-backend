from __future__ import annotations

import colorsys
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import AdapterRegistry
from app.config import Settings
from app.events import EventBus
from app.models import Device, IntegrationCredential, Scene
from app.security import encrypt_json
from app.services.device_service import execute_device_command, execute_scene

SCENE_ENDPOINT_PREFIX = "scene:"

_ALEXA_INPUT_ALIASES: dict[str, str] = {
    "hdmi 1": "HDMI1",
    "hdmi1": "HDMI1",
    "hdmi 2": "HDMI2",
    "hdmi2": "HDMI2",
    "hdmi 3": "HDMI3",
    "hdmi3": "HDMI3",
    "hdmi 4": "HDMI4",
    "hdmi4": "HDMI4",
    "hdmi": "HDMI",
    "home": "Home",
    "tv": "Home",
}

_ALEXA_LAUNCHER_TARGETS: dict[str, str] = {
    "youtube": "YouTube",
    "amzn1.alexa-ask-target.app.36377": "YouTube",
    "netflix": "Netflix",
    "amzn1.alexa-ask-target.app.55351": "Netflix",
    "prime video": "Prime Video",
    "amazon video": "Prime Video",
    "amazon prime video": "Prime Video",
    "amzn1.alexa-ask-target.app.70045": "Prime Video",
    "disney+": "Disney+",
    "disney plus": "Disney+",
    "apple tv": "Apple TV",
    "spotify": "Spotify",
    "home": "Home",
}


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def hsb_to_cie_xy(hue: float, saturation: float, brightness: float = 1.0) -> tuple[float, float]:
    """Convert Alexa HSB (hue 0-360, sat 0-1, bri 0-1) to CIE 1931 XY coordinates."""
    r, g, b = colorsys.hsv_to_rgb((hue % 360.0) / 360.0, max(0.0, min(1.0, saturation)), 1.0)
    # Gamma correction (sRGB -> linear RGB)
    r_lin = ((r + 0.055) / 1.055) ** 2.4 if r > 0.04045 else r / 12.92
    g_lin = ((g + 0.055) / 1.055) ** 2.4 if g > 0.04045 else g / 12.92
    b_lin = ((b + 0.055) / 1.055) ** 2.4 if b > 0.04045 else b / 12.92

    # Wide RGB D65 conversion matrix (Philips Hue standard)
    X = r_lin * 0.664511 + g_lin * 0.154324 + b_lin * 0.162028
    Y = r_lin * 0.283881 + g_lin * 0.668433 + b_lin * 0.047685
    Z = r_lin * 0.000088 + g_lin * 0.072310 + b_lin * 0.986039

    total = X + Y + Z
    if total <= 0.0:
        return (0.3127, 0.3290)
    x = max(0.0, min(1.0, round(X / total, 4)))
    y = max(0.0, min(1.0, round(Y / total, 4)))
    return (x, y)


def cie_xy_to_hsb(x: float, y: float, brightness_pct: int = 100) -> dict[str, float]:
    """Approximate CIE 1931 XY + brightness% back to Alexa HSB color object."""
    safe_y = y if y > 1e-6 else 0.3290
    Y = 1.0
    X = (Y / safe_y) * x
    Z = (Y / safe_y) * max(0.0, 1.0 - x - safe_y)

    r_lin = X * 1.656492 - Y * 0.354851 - Z * 0.255038
    g_lin = -X * 0.707196 + Y * 1.655397 + Z * 0.036152
    b_lin = X * 0.051713 - Y * 0.121364 + Z * 1.011530

    def _gamma(val: float) -> float:
        clamped = max(0.0, val)
        return 12.92 * clamped if clamped <= 0.0031308 else 1.055 * (clamped ** (1.0 / 2.4)) - 0.055

    r, g, b = _gamma(r_lin), _gamma(g_lin), _gamma(b_lin)
    max_channel = max(r, g, b, 1.0)
    r, g, b = min(1.0, r / max_channel), min(1.0, g / max_channel), min(1.0, b / max_channel)
    h, s, _ = colorsys.rgb_to_hsv(r, g, b)
    return {
        "hue": round(h * 360.0, 1),
        "saturation": round(s, 4),
        "brightness": round(max(0.0, min(1.0, brightness_pct / 100.0)), 4),
    }


def filter_discoverable_devices(devices: list[Device]) -> list[Device]:
    """Hide mock devices of a given type once real hardware of that type is paired."""
    has_real_light = any(d.provider != "mock" and d.device_type == "light" for d in devices)
    has_real_tv = any(d.provider != "mock" and d.device_type == "tv" for d in devices)
    result: list[Device] = []
    for d in devices:
        if d.provider == "mock":
            if d.device_type == "light" and has_real_light:
                continue
            if d.device_type == "tv" and has_real_tv:
                continue
        result.append(d)
    return result


def _alexa_input_name(raw_source: str) -> str:
    upper = raw_source.strip().upper()
    if upper.startswith("HDMI") and len(upper) == 5 and upper[4].isdigit():
        return f"HDMI {upper[4]}"
    return raw_source.strip()


def _normalize_alexa_input(raw_input: str) -> str:
    key = raw_input.strip().lower()
    return _ALEXA_INPUT_ALIASES.get(key, raw_input.strip())


def _resolve_launcher_source(payload: dict[str, Any]) -> str | None:
    identifier = str(payload.get("identifier") or "").strip().lower()
    name = str(payload.get("name") or "").strip()
    if identifier in _ALEXA_LAUNCHER_TARGETS:
        return _ALEXA_LAUNCHER_TARGETS[identifier]
    if name.lower() in _ALEXA_LAUNCHER_TARGETS:
        return _ALEXA_LAUNCHER_TARGETS[name.lower()]
    if name:
        return name
    return None


def _alexa_capabilities_for_device(device: Device) -> list[dict[str, Any]]:
    caps: list[dict[str, Any]] = [
        {"type": "AlexaInterface", "interface": "Alexa", "version": "3"},
        {
            "type": "AlexaInterface",
            "interface": "Alexa.EndpointHealth",
            "version": "3",
            "properties": {
                "supported": [{"name": "connectivity"}],
                "proactivelyReported": False,
                "retrievable": True,
            },
        },
    ]
    if "power" in device.capabilities:
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.PowerController",
                "version": "3",
                "properties": {
                    "supported": [{"name": "powerState"}],
                    "proactivelyReported": False,
                    "retrievable": True,
                },
            }
        )
    if "brightness" in device.capabilities:
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.BrightnessController",
                "version": "3",
                "properties": {
                    "supported": [{"name": "brightness"}],
                    "proactivelyReported": False,
                    "retrievable": True,
                },
            }
        )
    if "color_temp" in device.capabilities:
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.ColorTemperatureController",
                "version": "3",
                "properties": {
                    "supported": [{"name": "colorTemperatureInKelvin"}],
                    "proactivelyReported": False,
                    "retrievable": True,
                },
            }
        )
    if "color_xy" in device.capabilities:
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.ColorController",
                "version": "3",
                "properties": {
                    "supported": [{"name": "color"}],
                    "proactivelyReported": False,
                    "retrievable": True,
                },
            }
        )
    if "audio_volume" in device.capabilities:
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.Speaker",
                "version": "3",
                "properties": {
                    "supported": [{"name": "volume"}, {"name": "muted"}],
                    "proactivelyReported": False,
                    "retrievable": True,
                },
            }
        )
    if "media_source" in device.capabilities:
        raw_sources = (device.state or {}).get("available_sources") or ["HDMI1", "HDMI2", "Home"]
        input_entries = [
            {"name": _alexa_input_name(str(src))}
            for src in raw_sources
            if str(src).strip().lower() in ("hdmi", "hdmi1", "hdmi2", "hdmi3", "hdmi4", "home")
        ]
        if not input_entries:
            input_entries = [{"name": "HDMI 1"}, {"name": "HDMI 2"}, {"name": "Home"}]
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.InputController",
                "version": "3",
                "inputs": input_entries,
            }
        )
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.Launcher",
                "version": "3",
                "properties": {
                    "supported": [{"name": "target"}],
                    "proactivelyReported": False,
                    "retrievable": True,
                },
            }
        )
    return caps


def _alexa_display_categories(device_type: str) -> list[str]:
    mapping = {
        "light": ["LIGHT"],
        "tv": ["TV"],
        "switch": ["SMARTPLUG"],
        "speaker": ["SPEAKER"],
    }
    return mapping.get(device_type, ["OTHER"])


def _device_context_properties(device: Device) -> list[dict[str, Any]]:
    now = _iso_now()
    props: list[dict[str, Any]] = [
        {
            "namespace": "Alexa.EndpointHealth",
            "name": "connectivity",
            "value": {"value": "OK" if device.online else "UNREACHABLE"},
            "timeOfSample": now,
            "uncertaintyInMilliseconds": 200,
        }
    ]
    state = device.state or {}
    if "power" in device.capabilities:
        props.append(
            {
                "namespace": "Alexa.PowerController",
                "name": "powerState",
                "value": "ON" if state.get("power") else "OFF",
                "timeOfSample": now,
                "uncertaintyInMilliseconds": 200,
            }
        )
    if "brightness" in device.capabilities and "brightness" in state:
        props.append(
            {
                "namespace": "Alexa.BrightnessController",
                "name": "brightness",
                "value": int(state["brightness"]),
                "timeOfSample": now,
                "uncertaintyInMilliseconds": 200,
            }
        )
    if "color_temp" in device.capabilities and "color_temp" in state:
        props.append(
            {
                "namespace": "Alexa.ColorTemperatureController",
                "name": "colorTemperatureInKelvin",
                "value": int(state["color_temp"]),
                "timeOfSample": now,
                "uncertaintyInMilliseconds": 200,
            }
        )
    if "color_xy" in device.capabilities and isinstance(state.get("color_xy"), dict):
        xy = state["color_xy"]
        if "x" in xy and "y" in xy:
            props.append(
                {
                    "namespace": "Alexa.ColorController",
                    "name": "color",
                    "value": cie_xy_to_hsb(
                        float(xy["x"]),
                        float(xy["y"]),
                        brightness_pct=int(state.get("brightness", 100)),
                    ),
                    "timeOfSample": now,
                    "uncertaintyInMilliseconds": 200,
                }
            )
    if "audio_volume" in device.capabilities:
        if "volume" in state:
            props.append(
                {
                    "namespace": "Alexa.Speaker",
                    "name": "volume",
                    "value": int(state["volume"]),
                    "timeOfSample": now,
                    "uncertaintyInMilliseconds": 200,
                }
            )
        if "muted" in state:
            props.append(
                {
                    "namespace": "Alexa.Speaker",
                    "name": "muted",
                    "value": bool(state["muted"]),
                    "timeOfSample": now,
                    "uncertaintyInMilliseconds": 200,
                }
            )
    if "media_source" in device.capabilities and state.get("source"):
        props.append(
            {
                "namespace": "Alexa.InputController",
                "name": "input",
                "value": _alexa_input_name(str(state["source"])),
                "timeOfSample": now,
                "uncertaintyInMilliseconds": 200,
            }
        )
    return props


def _error_response(
    correlation_token: str | None,
    endpoint_id: str | None,
    error_type: str,
    message: str,
) -> dict[str, Any]:
    header: dict[str, Any] = {
        "namespace": "Alexa",
        "name": "ErrorResponse",
        "messageId": str(uuid.uuid4()),
        "payloadVersion": "3",
    }
    if correlation_token:
        header["correlationToken"] = correlation_token
    event: dict[str, Any] = {
        "header": header,
        "payload": {"type": error_type, "message": message},
    }
    if endpoint_id:
        event["endpoint"] = {"endpointId": endpoint_id}
    return {"event": event}


async def handle_alexa_directive(
    session: AsyncSession,
    registry: AdapterRegistry,
    event_bus: EventBus,
    directive_envelope: dict[str, Any],
    *,
    owner_id: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    if not owner_id:
        raise ValueError("owner_id is required to handle an Alexa directive.")
    directive = directive_envelope.get("directive")
    if not isinstance(directive, dict):
        return _error_response(None, None, "INVALID_DIRECTIVE", "Missing directive envelope.")

    header = directive.get("header", {})
    namespace = header.get("namespace", "")
    name = header.get("name", "")
    correlation_token = header.get("correlationToken")
    payload = directive.get("payload", {})
    endpoint = directive.get("endpoint", {})
    endpoint_id = endpoint.get("endpointId")

    # 1. Alexa.Authorization.AcceptGrant (sent by Alexa right after Account Linking)
    if namespace == "Alexa.Authorization" and name == "AcceptGrant":
        grant = payload.get("grant") or {}
        grant_code = str(grant.get("code") or "").strip()
        if not grant_code:
            return _error_response(
                correlation_token, None, "ACCEPT_GRANT_FAILED", "Missing grant code."
            )
        if settings is not None:
            encrypted = encrypt_json(
                {
                    "grant_type": str(grant.get("type") or "OAuth2.AuthorizationCode"),
                    "code": grant_code,
                    "received_at": _iso_now(),
                },
                settings,
            )
            existing = await session.scalar(
                select(IntegrationCredential).where(
                    IntegrationCredential.owner_id == owner_id,
                    IntegrationCredential.provider == "alexa:grant",
                )
            )
            if existing:
                existing.encrypted_payload = encrypted
            else:
                session.add(
                    IntegrationCredential(
                        owner_id=owner_id,
                        provider="alexa:grant",
                        encrypted_payload=encrypted,
                    )
                )
            await session.commit()
        return {
            "event": {
                "header": {
                    "namespace": "Alexa.Authorization",
                    "name": "AcceptGrant.Response",
                    "payloadVersion": "3",
                    "messageId": str(uuid.uuid4()),
                },
                "payload": {},
            }
        }

    # 2. Alexa.Discovery.Discover (real devices + deduplicated mocks + scenes)
    if namespace == "Alexa.Discovery" and name == "Discover":
        all_devices = list(
            (
                await session.scalars(
                    select(Device).where(Device.owner_id == owner_id).order_by(Device.name)
                )
            ).all()
        )
        devices = filter_discoverable_devices(all_devices)
        scenes = list(
            (
                await session.scalars(
                    select(Scene).where(Scene.owner_id == owner_id).order_by(Scene.name)
                )
            ).all()
        )

        endpoints: list[dict[str, Any]] = [
            {
                "endpointId": d.id,
                "manufacturerName": str(d.metadata_json.get("model", "Home Assist")),
                "friendlyName": d.name,
                "description": f"{d.name} via Home Assist ({d.provider})",
                "displayCategories": _alexa_display_categories(d.device_type),
                "capabilities": _alexa_capabilities_for_device(d),
            }
            for d in devices
        ]

        for scene in scenes:
            endpoints.append(
                {
                    "endpointId": f"{SCENE_ENDPOINT_PREFIX}{scene.id}",
                    "manufacturerName": "Home Assist",
                    "friendlyName": scene.name,
                    "description": f"Home Assist scene ({len(scene.actions)} actions)",
                    "displayCategories": ["SCENE_TRIGGER"],
                    "capabilities": [
                        {"type": "AlexaInterface", "interface": "Alexa", "version": "3"},
                        {
                            "type": "AlexaInterface",
                            "interface": "Alexa.SceneController",
                            "version": "3",
                            "supportsDeactivation": False,
                            "proactivelyReported": False,
                        },
                    ],
                }
            )

        return {
            "event": {
                "header": {
                    "namespace": "Alexa.Discovery",
                    "name": "Discover.Response",
                    "payloadVersion": "3",
                    "messageId": str(uuid.uuid4()),
                },
                "payload": {"endpoints": endpoints},
            }
        }

    if not endpoint_id:
        return _error_response(correlation_token, None, "INVALID_DIRECTIVE", "Missing endpointId.")

    # 3. Alexa.SceneController.Activate
    if namespace == "Alexa.SceneController" and name == "Activate":
        scene_id = str(endpoint_id).removeprefix(SCENE_ENDPOINT_PREFIX)
        try:
            await execute_scene(session, registry, event_bus, owner_id=owner_id, scene_id=scene_id)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_404_NOT_FOUND:
                return _error_response(
                    correlation_token,
                    endpoint_id,
                    "NO_SUCH_ENDPOINT",
                    "Scene not found.",
                )
            return _error_response(
                correlation_token,
                endpoint_id,
                "ENDPOINT_UNREACHABLE",
                str(exc.detail),
            )
        except Exception as exc:
            return _error_response(
                correlation_token,
                endpoint_id,
                "ENDPOINT_UNREACHABLE",
                str(exc),
            )
        resp_header: dict[str, Any] = {
            "namespace": "Alexa.SceneController",
            "name": "ActivationStarted",
            "messageId": str(uuid.uuid4()),
            "payloadVersion": "3",
        }
        if correlation_token:
            resp_header["correlationToken"] = correlation_token
        return {
            "event": {
                "header": resp_header,
                "endpoint": {"endpointId": endpoint_id},
                "payload": {
                    "cause": {"type": "VOICE_INTERACTION"},
                    "timestamp": _iso_now(),
                },
            }
        }

    # 4. Alexa.ReportState
    if namespace == "Alexa" and name == "ReportState":
        device = await session.scalar(
            select(Device).where(Device.id == endpoint_id, Device.owner_id == owner_id)
        )
        if not device:
            return _error_response(
                correlation_token, endpoint_id, "NO_SUCH_ENDPOINT", "Device not found."
            )
        return {
            "event": {
                "header": {
                    "namespace": "Alexa",
                    "name": "StateReport",
                    "messageId": str(uuid.uuid4()),
                    "correlationToken": correlation_token,
                    "payloadVersion": "3",
                },
                "endpoint": {"endpointId": device.id},
                "payload": {},
            },
            "context": {"properties": _device_context_properties(device)},
        }

    # 5. Map Alexa device directive -> unified Home Assist command(s)
    commands: list[tuple[str, str, dict[str, Any]]] = []
    if namespace == "Alexa.PowerController":
        if name == "TurnOn":
            commands.append(("power", "turn_on", {}))
        elif name == "TurnOff":
            commands.append(("power", "turn_off", {}))
    elif namespace == "Alexa.BrightnessController":
        if name == "SetBrightness":
            commands.append(("brightness", "set", {"level": payload.get("brightness", 100)}))
        elif name == "AdjustBrightness":
            commands.append(("brightness", "adjust", {"delta": payload.get("brightnessDelta", 0)}))
    elif namespace == "Alexa.ColorTemperatureController":
        if name == "SetColorTemperature":
            commands.append(
                (
                    "color_temp",
                    "set",
                    {"kelvin": payload.get("colorTemperatureInKelvin", 3000)},
                )
            )
        elif name in ("IncreaseColorTemperature", "DecreaseColorTemperature"):
            existing_dev = await session.scalar(
                select(Device).where(Device.id == endpoint_id, Device.owner_id == owner_id)
            )
            if not existing_dev:
                return _error_response(
                    correlation_token, endpoint_id, "NO_SUCH_ENDPOINT", "Device not found."
                )
            current_kelvin = int((existing_dev.state or {}).get("color_temp", 3000))
            delta = 500 if name == "IncreaseColorTemperature" else -500
            target_kelvin = max(2000, min(6500, current_kelvin + delta))
            commands.append(("color_temp", "set", {"kelvin": target_kelvin}))
    elif namespace == "Alexa.ColorController":
        if name == "SetColor":
            color = payload.get("color") or {}
            hue = float(color.get("hue", 0.0))
            saturation = float(color.get("saturation", 1.0))
            brightness = float(color.get("brightness", 1.0))
            x, y = hsb_to_cie_xy(hue, saturation, brightness)
            commands.append(("color_xy", "set", {"x": x, "y": y}))
            if brightness > 0.0:
                existing_dev = await session.scalar(
                    select(Device).where(Device.id == endpoint_id, Device.owner_id == owner_id)
                )
                if existing_dev and "brightness" in existing_dev.capabilities:
                    level = max(1, min(100, round(brightness * 100)))
                    commands.append(("brightness", "set", {"level": level}))
    elif namespace == "Alexa.Speaker":
        if name == "SetVolume":
            commands.append(("audio_volume", "set", {"volume": payload.get("volume", 20)}))
        elif name == "AdjustVolume":
            commands.append(("audio_volume", "adjust", {"delta": payload.get("volume", 0)}))
        elif name == "SetMute":
            commands.append(
                ("audio_volume", "set_mute", {"muted": bool(payload.get("mute", False))})
            )
    elif namespace == "Alexa.InputController":
        if name == "SelectInput":
            target_input = _normalize_alexa_input(str(payload.get("input") or ""))
            if target_input:
                commands.append(("media_source", "select", {"source": target_input}))
    elif namespace == "Alexa.Launcher":
        if name == "LaunchTarget":
            target_source = _resolve_launcher_source(payload)
            if target_source:
                commands.append(("media_source", "select", {"source": target_source}))

    if not commands:
        return _error_response(
            correlation_token,
            endpoint_id,
            "INVALID_DIRECTIVE",
            f"Unsupported Alexa directive: {namespace}.{name}",
        )

    device: Device | None = None
    try:
        for capability, action, params in commands:
            device = await execute_device_command(
                session,
                registry,
                event_bus,
                owner_id=owner_id,
                device_id=endpoint_id,
                capability=capability,
                action=action,
                params=params,
                source="alexa",
            )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            return _error_response(
                correlation_token,
                endpoint_id,
                "NO_SUCH_ENDPOINT",
                "Device not found.",
            )
        return _error_response(
            correlation_token,
            endpoint_id,
            "ENDPOINT_UNREACHABLE",
            str(exc.detail),
        )
    except Exception as exc:
        return _error_response(
            correlation_token,
            endpoint_id,
            "ENDPOINT_UNREACHABLE",
            str(exc),
        )

    assert device is not None
    response_header: dict[str, Any] = {
        "namespace": "Alexa",
        "name": "Response",
        "messageId": str(uuid.uuid4()),
        "payloadVersion": "3",
    }
    if correlation_token:
        response_header["correlationToken"] = correlation_token

    return {
        "event": {
            "header": response_header,
            "endpoint": {"endpointId": device.id},
            "payload": {},
        },
        "context": {"properties": _device_context_properties(device)},
    }
