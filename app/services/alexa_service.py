from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import AdapterRegistry
from app.events import EventBus
from app.models import Device
from app.services.device_service import execute_device_command


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _alexa_capabilities_for_device(device: Device) -> list[dict[str, Any]]:
    caps: list[dict[str, Any]] = [{"type": "AlexaInterface", "interface": "Alexa", "version": "3"}]
    if "power" in device.capabilities:
        caps.append(
            {
                "type": "AlexaInterface",
                "interface": "Alexa.PowerController",
                "version": "3",
                "properties": {
                    "supported": [{"name": "powerState"}],
                    "proactivelyReported": True,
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
                    "proactivelyReported": True,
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
                    "proactivelyReported": True,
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
                    "proactivelyReported": True,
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
    props: list[dict[str, Any]] = []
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
) -> dict[str, Any]:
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

    if namespace == "Alexa.Discovery" and name == "Discover":
        devices = (await session.scalars(select(Device).order_by(Device.name))).all()
        endpoints = [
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

    if namespace == "Alexa" and name == "ReportState":
        device = await session.get(Device, endpoint_id)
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

    # Map Alexa directive -> unified Home Assist command
    command_spec: tuple[str, str, dict[str, Any]] | None = None
    if namespace == "Alexa.PowerController":
        if name == "TurnOn":
            command_spec = ("power", "turn_on", {})
        elif name == "TurnOff":
            command_spec = ("power", "turn_off", {})
    elif namespace == "Alexa.BrightnessController":
        if name == "SetBrightness":
            command_spec = ("brightness", "set", {"level": payload.get("brightness", 100)})
        elif name == "AdjustBrightness":
            command_spec = ("brightness", "adjust", {"delta": payload.get("brightnessDelta", 0)})
    elif namespace == "Alexa.ColorTemperatureController":
        if name == "SetColorTemperature":
            command_spec = (
                "color_temp",
                "set",
                {"kelvin": payload.get("colorTemperatureInKelvin", 3000)},
            )
    elif namespace == "Alexa.Speaker":
        if name == "SetVolume":
            command_spec = ("audio_volume", "set", {"volume": payload.get("volume", 20)})
        elif name == "AdjustVolume":
            command_spec = ("audio_volume", "adjust", {"delta": payload.get("volume", 0)})
        elif name == "SetMute":
            command_spec = ("audio_volume", "set_mute", {"muted": bool(payload.get("mute", False))})

    if not command_spec:
        return _error_response(
            correlation_token,
            endpoint_id,
            "INVALID_DIRECTIVE",
            f"Unsupported Alexa directive: {namespace}.{name}",
        )

    capability, action, params = command_spec
    try:
        device = await execute_device_command(
            session,
            registry,
            event_bus,
            device_id=endpoint_id,
            capability=capability,
            action=action,
            params=params,
            source="alexa",
        )
    except Exception as exc:
        return _error_response(
            correlation_token,
            endpoint_id,
            "ENDPOINT_UNREACHABLE",
            str(exc),
        )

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
