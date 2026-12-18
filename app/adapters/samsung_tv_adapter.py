from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import re
import socket
import ssl
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote, urlparse

import httpx

from app.adapters.base import DeviceAdapter, DiscoveredDevice
from app.tenancy import current_owner_id

logger = logging.getLogger(__name__)

SAMSUNG_TIZEN_APPS: dict[str, str] = {
    "YouTube": "111299001912",
    "Netflix": "3201907018807",
    "Prime Video": "3201910019365",
    "Disney+": "3201901017640",
    "Spotify": "3201606009684",
    "Apple TV": "3201807016597",
}

SAMSUNG_SOURCE_KEYS: dict[str, str] = {
    "HDMI1": "KEY_HDMI1",
    "HDMI2": "KEY_HDMI2",
    "HDMI3": "KEY_HDMI3",
    "HDMI": "KEY_HDMI",
    "Source": "KEY_SOURCE",
    "Home": "KEY_HOME",
}

DEFAULT_AVAILABLE_SOURCES: list[str] = [
    "HDMI",
    "Source",
    "YouTube",
    "Netflix",
    "Prime Video",
    "Spotify",
    "Home",
]


# --- Wake-on-LAN helper ---


def normalize_mac(mac: str) -> str:
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", mac.strip())
    if len(cleaned) != 12:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return ":".join(cleaned[i : i + 2].upper() for i in range(0, 12, 2))


def build_wol_packet(mac: str) -> bytes:
    normalized = normalize_mac(mac)
    mac_bytes = bytes.fromhex(normalized.replace(":", ""))
    return (b"\xff" * 6) + (mac_bytes * 16)


def _send_wol_sync(mac: str, host: str | None = None, port: int = 9) -> None:
    packet = build_wol_packet(mac)
    targets: list[tuple[str, int]] = [("255.255.255.255", port)]
    if host:
        parts = host.split(".")
        if len(parts) == 4 and all(p.isdigit() for p in parts):
            subnet_broadcast = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
            if (subnet_broadcast, port) not in targets:
                targets.append((subnet_broadcast, port))
        targets.append((host, port))

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in targets:
            try:
                sock.sendto(packet, target)
            except OSError as exc:
                logger.debug("WoL send to %s failed: %s", target, exc)


def _ssdp_discover_hosts_sync(timeout: float) -> list[str]:
    """Send SSDP M-SEARCH on LAN and collect unique Samsung TV IP addresses."""
    msg = (
        b"M-SEARCH * HTTP/1.1\r\n"
        b"HOST: 239.255.255.250:1900\r\n"
        b'MAN: "ssdp:discover"\r\n'
        b"MX: 1\r\n"
        b"ST: urn:dial-multiscreen-org:service:dial:1\r\n\r\n"
    )

    hosts: list[str] = []
    seen: set[str] = set()
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.settimeout(timeout)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        try:
            sock.sendto(msg, ("239.255.255.250", 1900))
            while True:
                try:
                    data, addr = sock.recvfrom(4096)
                except TimeoutError:
                    break
                text = data.decode("utf-8", errors="ignore")
                lower = text.lower()
                if "samsung" not in lower and "tizen" not in lower:
                    continue
                ip = addr[0]
                for line in text.splitlines():
                    if line.lower().startswith("location:"):
                        loc = line.split(":", 1)[1].strip()
                        parsed = urlparse(loc)
                        if parsed.hostname:
                            ip = parsed.hostname
                        break
                if ip and ip not in seen:
                    seen.add(ip)
                    hosts.append(ip)
        finally:
            sock.close()
    except OSError as exc:
        logger.debug("Samsung SSDP scan unavailable: %s", exc)
    return hosts


# --- Transport data & protocol ---


@dataclass
class SamsungTvInfo:
    host: str
    name: str
    model_name: str | None = None
    mac: str | None = None
    power_on: bool = True
    token_auth_support: bool = True
    device_id: str | None = None
    installed_apps: list[str] | None = None
    visible_app: str | None = None


def resolve_active_source(
    *,
    visible_app: str | None,
    last_source: str | None,
    power_on: bool,
) -> str:
    if not power_on:
        return last_source or "HDMI"
    if visible_app:
        return visible_app
    if last_source in ("Home", "Source", "HDMI"):
        return last_source
    return "HDMI"


@dataclass
class SamsungTvConfigRecord:
    host: str
    name: str | None = None
    mac: str | None = None
    token: str | None = None
    use_tls: bool = True
    room_name: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class SamsungTvTransport(Protocol):
    async def ssdp_discover(self, timeout: float) -> list[str]: ...

    async def probe_info(self, host: str, timeout: float) -> SamsungTvInfo | None: ...

    async def send_wol(self, mac: str, host: str | None = None) -> None: ...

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
        """Connect to Samsung WS, send payloads, and return any newly issued auth token."""
        ...


class LiveSamsungTvTransport:
    """Real Samsung Tizen TV transport over LAN HTTP + WSS (8002) / WS (8001) + UDP WoL."""

    async def ssdp_discover(self, timeout: float) -> list[str]:
        return await asyncio.to_thread(_ssdp_discover_hosts_sync, timeout)

    async def probe_info(self, host: str, timeout: float) -> SamsungTvInfo | None:
        url = f"http://{host}:8001/api/v2/"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return None
                data = resp.json()
        except Exception as exc:
            logger.debug("Samsung TV REST probe failed for %s: %s", host, exc)
            return None

        dev = data.get("device") if isinstance(data, dict) else None
        if not isinstance(dev, dict):
            return None

        raw_name = html.unescape(
            str(dev.get("name") or data.get("name") or f"Samsung TV ({host})")
        ).strip()
        # Strip leading "[TV] " prefix if present
        clean_name = re.sub(r"^\[TV\]\s*", "", raw_name).strip() or raw_name

        raw_mac = dev.get("wifiMac") or dev.get("mac")
        mac: str | None = None
        if isinstance(raw_mac, str) and raw_mac.strip():
            try:
                mac = normalize_mac(raw_mac)
            except ValueError:
                mac = None

        power_state_raw = str(dev.get("PowerState") or "on").strip().lower()
        power_on = power_state_raw != "standby"

        token_support_raw = dev.get("TokenAuthSupport", True)
        if isinstance(token_support_raw, str):
            token_auth_support = token_support_raw.lower() == "true"
        else:
            token_auth_support = bool(token_support_raw)

        installed_apps: list[str] = []
        visible_app: str | None = None
        if power_on:
            try:
                async with httpx.AsyncClient(timeout=min(timeout, 2.0)) as client:
                    for app_name, app_id in SAMSUNG_TIZEN_APPS.items():
                        try:
                            app_resp = await client.get(
                                f"http://{host}:8001/api/v2/applications/{app_id}"
                            )
                            if app_resp.status_code == 200:
                                installed_apps.append(app_name)
                                app_json = app_resp.json()
                                if isinstance(app_json, dict) and app_json.get("visible") is True:
                                    visible_app = visible_app or app_name
                        except Exception:
                            continue
            except Exception:
                pass

        return SamsungTvInfo(
            host=host,
            name=clean_name,
            model_name=str(dev.get("modelName")) if dev.get("modelName") else None,
            mac=mac,
            power_on=power_on,
            token_auth_support=token_auth_support,
            device_id=str(dev.get("id")) if dev.get("id") else None,
            installed_apps=installed_apps or None,
            visible_app=visible_app,
        )

    async def send_wol(self, mac: str, host: str | None = None) -> None:
        for _ in range(3):
            await asyncio.to_thread(_send_wol_sync, mac, host)
            await asyncio.sleep(0.1)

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
        remaining_payloads: list[dict[str, Any]] = []
        for payload in payloads:
            params = payload.get("params") if isinstance(payload, dict) else None
            if (
                payload.get("method") == "ms.channel.emit"
                and isinstance(params, dict)
                and params.get("event") == "ed.apps.launch"
            ):
                app_id = (params.get("data") or {}).get("appId")
                if app_id:
                    try:
                        async with httpx.AsyncClient(timeout=timeout) as client:
                            resp = await client.post(
                                f"http://{host}:8001/api/v2/applications/{app_id}"
                            )
                            if resp.status_code in (200, 201):
                                continue
                    except Exception:
                        pass
            remaining_payloads.append(payload)

        if payloads and not remaining_payloads:
            return token

        import websockets

        name_b64 = base64.b64encode(app_name.encode("utf-8")).decode("ascii")
        scheme = "wss" if use_tls else "ws"
        port = 8002 if use_tls else 8001
        query = f"name={quote(name_b64, safe='')}"
        if token:
            query += f"&token={quote(token, safe='')}"
        uri = f"{scheme}://{host}:{port}/api/v2/channels/samsung.remote.control?{query}"

        ssl_ctx = ssl._create_unverified_context() if use_tls else None
        new_token = token

        async with websockets.connect(
            uri,
            ssl=ssl_ctx,
            open_timeout=timeout,
            close_timeout=2,
        ) as ws:
            # Wait for Samsung handshake event (may prompt user on TV screen on first connect)
            raw_msg = await asyncio.wait_for(ws.recv(), timeout=max(timeout, 15.0))
            handshake = json.loads(raw_msg)
            event = handshake.get("event")
            if event == "ms.channel.unauthorized":
                raise RuntimeError(
                    "Samsung TV rejected pairing. Select 'Allow' on your TV screen and try again."
                )
            if event == "ms.channel.timeOut":
                raise RuntimeError(
                    "Samsung TV pairing prompt timed out. Select 'Allow' on your TV screen."
                )
            if event == "ms.channel.connect":
                issued = (handshake.get("data") or {}).get("token")
                if issued:
                    new_token = str(issued)

            for idx, payload in enumerate(remaining_payloads):
                await ws.send(json.dumps(payload))
                if idx < len(remaining_payloads) - 1:
                    await asyncio.sleep(0.25)

        return new_token


def build_remote_key_payload(key: str) -> dict[str, Any]:
    return {
        "method": "ms.remote.control",
        "params": {
            "Cmd": "Click",
            "DataOfCmd": key,
            "Option": "false",
            "TypeOfRemote": "SendRemoteKey",
        },
    }


def build_launch_app_payload(app_id: str) -> dict[str, Any]:
    return {
        "method": "ms.channel.emit",
        "params": {
            "event": "ed.apps.launch",
            "to": "host",
            "data": {
                "appId": app_id,
                "action_type": "NATIVE_LAUNCH",
            },
        },
    }


SaveRecordCallback = Callable[[SamsungTvConfigRecord], Coroutine[Any, Any, None]]
LoadRecordsCallback = Callable[[], Coroutine[Any, Any, list[SamsungTvConfigRecord]]]


class SamsungTvAdapter(DeviceAdapter):
    """Live Samsung Tizen Smart TV adapter using Local WebSocket (8002/8001) + Wake-on-LAN."""

    provider_name = "samsung_tv"

    def __init__(
        self,
        *,
        transport: SamsungTvTransport | None = None,
        configured_hosts: list[str] | None = None,
        ssdp_timeout: float = 2.0,
        command_timeout: float = 5.0,
        app_name: str = "HomeAssistHub",
        load_records: LoadRecordsCallback | None = None,
        save_record: SaveRecordCallback | None = None,
    ) -> None:
        self._transport: SamsungTvTransport = transport or LiveSamsungTvTransport()
        self._configured_hosts = [h.strip() for h in (configured_hosts or []) if h.strip()]
        self._ssdp_timeout = ssdp_timeout
        self._command_timeout = command_timeout
        self._app_name = app_name
        self._load_records = load_records
        self._save_record = save_record
        # Partition cached TV configs (including pairing tokens) per owner so tenants never
        # share in-memory credentials or discovered host records.
        self._records_by_owner: dict[str | None, dict[str, SamsungTvConfigRecord]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _owner_records(self) -> dict[str, SamsungTvConfigRecord]:
        return self._records_by_owner.setdefault(current_owner_id.get(), {})

    def _get_lock(self, host: str) -> asyncio.Lock:
        lock = self._locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[host] = lock
        return lock

    async def _ensure_records_loaded(self) -> dict[str, SamsungTvConfigRecord]:
        records = self._owner_records()
        if self._load_records is None:
            return records
        try:
            persisted = await self._load_records()
            for rec in persisted:
                records[rec.host] = rec
        except Exception as exc:
            logger.warning("Failed to load persisted Samsung TV configs: %s", exc)
        return records

    async def _persist_record(self, rec: SamsungTvConfigRecord) -> None:
        self._owner_records()[rec.host] = rec
        if self._save_record is not None:
            await self._save_record(rec)

    async def register_tv(
        self,
        *,
        host: str,
        mac: str | None = None,
        name: str | None = None,
        room_name: str | None = None,
        attempt_pair: bool = True,
    ) -> DiscoveredDevice:
        """Probe, optionally pair, and persist a Samsung TV by LAN IP/hostname."""
        records = await self._ensure_records_loaded()
        clean_host = host.strip()
        if not clean_host:
            raise ValueError("Samsung TV host/IP cannot be empty.")

        normalized_mac = normalize_mac(mac) if (mac and mac.strip()) else None
        existing = records.get(clean_host)
        info = await self._transport.probe_info(clean_host, timeout=self._command_timeout)

        resolved_name = (
            (name or "").strip()
            or (info.name if info else None)
            or (existing.name if existing else None)
            or f"Samsung TV ({clean_host})"
        )
        resolved_mac = (
            normalized_mac or (info.mac if info else None) or (existing.mac if existing else None)
        )
        use_tls = (
            info.token_auth_support
            if info is not None
            else (existing.use_tls if existing else True)
        )
        token = existing.token if existing else None
        paired = bool(token)

        # If TV is awake and pairing requested, open WS once to capture/refresh token
        pair_note: str | None = None
        if attempt_pair and info is not None and info.power_on:
            try:
                async with self._get_lock(clean_host):
                    issued = await self._transport.send_ws_payloads(
                        host=clean_host,
                        payloads=[],
                        app_name=self._app_name,
                        token=token,
                        use_tls=use_tls,
                        timeout=self._command_timeout,
                    )
                    if issued:
                        token = issued
                    paired = True
            except Exception as exc:
                pair_note = str(exc)
                logger.warning("Samsung TV pairing attempt for %s note: %s", clean_host, exc)

        record = SamsungTvConfigRecord(
            host=clean_host,
            name=resolved_name,
            mac=resolved_mac,
            token=token,
            use_tls=use_tls,
            room_name=room_name or (existing.room_name if existing else "Living Room"),
        )
        await self._persist_record(record)

        metadata: dict[str, Any] = {
            "transport": "samsung_local_ws_and_wol",
            "host": clean_host,
            "use_tls": use_tls,
            "paired": paired,
        }
        if resolved_mac:
            metadata["mac"] = resolved_mac
        if info and info.model_name:
            metadata["model"] = info.model_name
        if pair_note:
            metadata["pair_note"] = pair_note

        available_sources = (
            ["HDMI", "Source", *info.installed_apps, "Home"]
            if (info and info.installed_apps)
            else list(DEFAULT_AVAILABLE_SOURCES)
        )
        active_source = resolve_active_source(
            visible_app=info.visible_app if info else None,
            last_source=existing.extra.get("last_source") if existing else None,
            power_on=info.power_on if info is not None else False,
        )

        return DiscoveredDevice(
            provider=self.provider_name,
            external_id=clean_host,
            name=resolved_name,
            device_type="tv",
            room_name=record.room_name,
            online=info is not None,
            capabilities=["power", "audio_volume", "media_source"],
            state={
                "power": info.power_on if info is not None else False,
                "volume": 20,
                "muted": False,
                "source": active_source,
                "available_sources": available_sources,
            },
            metadata=metadata,
        )

    async def discover(self) -> list[DiscoveredDevice]:
        records = await self._ensure_records_loaded()

        candidate_hosts: list[str] = []
        seen: set[str] = set()
        for host in [*records.keys(), *self._configured_hosts]:
            if host and host not in seen:
                seen.add(host)
                candidate_hosts.append(host)

        try:
            ssdp_hosts = await self._transport.ssdp_discover(self._ssdp_timeout)
            for host in ssdp_hosts:
                if host not in seen:
                    seen.add(host)
                    candidate_hosts.append(host)
        except Exception as exc:
            logger.debug("Samsung SSDP discovery failed: %s", exc)

        discovered: list[DiscoveredDevice] = []
        for host in candidate_hosts:
            existing = records.get(host)
            info = await self._transport.probe_info(host, timeout=min(self._command_timeout, 2.5))
            if info is None and existing is None:
                continue

            resolved_name = (
                (info.name if info else None)
                or (existing.name if existing else None)
                or f"Samsung TV ({host})"
            )
            resolved_mac = (info.mac if info else None) or (existing.mac if existing else None)
            use_tls = (
                info.token_auth_support
                if info is not None
                else (existing.use_tls if existing else True)
            )

            record = SamsungTvConfigRecord(
                host=host,
                name=resolved_name,
                mac=resolved_mac,
                token=existing.token if existing else None,
                use_tls=use_tls,
                room_name=existing.room_name if existing else "Living Room",
            )
            await self._persist_record(record)

            metadata: dict[str, Any] = {
                "transport": "samsung_local_ws_and_wol",
                "host": host,
                "use_tls": use_tls,
                "paired": bool(record.token),
            }
            if resolved_mac:
                metadata["mac"] = resolved_mac
            if info and info.model_name:
                metadata["model"] = info.model_name

            available_sources = (
                ["HDMI", "Source", *info.installed_apps, "Home"]
                if (info and info.installed_apps)
                else list(DEFAULT_AVAILABLE_SOURCES)
            )
            active_source = resolve_active_source(
                visible_app=info.visible_app if info else None,
                last_source=existing.extra.get("last_source") if existing else None,
                power_on=info.power_on if info is not None else False,
            )

            discovered.append(
                DiscoveredDevice(
                    provider=self.provider_name,
                    external_id=host,
                    name=resolved_name,
                    device_type="tv",
                    room_name=record.room_name,
                    online=info is not None,
                    capabilities=["power", "audio_volume", "media_source"],
                    state={
                        "power": info.power_on if info is not None else False,
                        "volume": 20,
                        "muted": False,
                        "source": active_source,
                        "available_sources": available_sources,
                    },
                    metadata=metadata,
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
        records = await self._ensure_records_loaded()
        host = external_id.strip()
        record = records.get(host) or SamsungTvConfigRecord(host=host)
        new_state = dict(current_state)
        payloads: list[dict[str, Any]] = []
        send_wol_first = False

        if capability != "power" and not bool(new_state.get("power", False)):
            if record.mac:
                send_wol_first = True
            else:
                payloads.append(build_remote_key_payload("KEY_POWER"))
            new_state["power"] = True

        if capability == "power":
            if action == "turn_on":
                new_state["power"] = True
                if record.mac:
                    send_wol_first = True
                else:
                    payloads.append(build_remote_key_payload("KEY_POWER"))
            elif action == "turn_off":
                new_state["power"] = False
                payloads.append(build_remote_key_payload("KEY_POWER"))
            elif action == "toggle":
                target = not bool(new_state.get("power", False))
                new_state["power"] = target
                if target and record.mac:
                    send_wol_first = True
                else:
                    payloads.append(build_remote_key_payload("KEY_POWER"))
            else:
                raise ValueError(f"Unsupported power action: {action}")

        elif capability == "audio_volume":
            if action == "set_mute":
                new_state["muted"] = bool(params["muted"])
                payloads.append(build_remote_key_payload("KEY_MUTE"))
            elif action == "adjust":
                delta = int(params["delta"])
                current_vol = int(new_state.get("volume", 20))
                new_state["volume"] = max(0, min(100, current_vol + delta))
                if delta > 0:
                    new_state["muted"] = False
                steps = min(abs(delta), 10)
                key = "KEY_VOLUP" if delta >= 0 else "KEY_VOLDOWN"
                payloads.extend(build_remote_key_payload(key) for _ in range(max(1, steps)))
            elif action == "set":
                target_vol = max(0, min(100, int(params["volume"])))
                current_vol = int(new_state.get("volume", 20))
                diff = target_vol - current_vol
                new_state["volume"] = target_vol
                if target_vol > 0:
                    new_state["muted"] = False
                if diff != 0:
                    # Cap individual WS key presses so dragging slider never floods the TV
                    steps = max(1, min(abs(diff) // 2 or 1, 10))
                    key = "KEY_VOLUP" if diff > 0 else "KEY_VOLDOWN"
                    payloads.extend(build_remote_key_payload(key) for _ in range(steps))
            else:
                raise ValueError(f"Unsupported audio_volume action: {action}")

        elif capability == "media_source":
            if action == "select":
                source = str(params["source"]).strip()
                new_state["source"] = source
                new_state["power"] = True
                if source in SAMSUNG_TIZEN_APPS:
                    payloads.append(build_launch_app_payload(SAMSUNG_TIZEN_APPS[source]))
                elif source in SAMSUNG_SOURCE_KEYS:
                    payloads.append(build_remote_key_payload(SAMSUNG_SOURCE_KEYS[source]))
                else:
                    raise ValueError(f"Unsupported Samsung TV source/app: {source}")
            elif action == "send_key":
                key = str(params["key"]).strip().upper()
                if not key.startswith("KEY_"):
                    raise ValueError(f"Samsung remote key must start with 'KEY_': {key}")
                payloads.append(build_remote_key_payload(key))
            else:
                raise ValueError(f"Unsupported media_source action: {action}")
        else:
            raise ValueError(f"Unsupported Samsung TV capability: {capability}")

        async with self._get_lock(host):
            if send_wol_first and record.mac:
                try:
                    await self._transport.send_wol(record.mac, host=host)
                except Exception as exc:
                    raise RuntimeError(f"Wake-on-LAN failed for Samsung TV {host}: {exc}") from exc
                # Also try sending KEY_POWER if TV happens to be in network standby
                info = await self._transport.probe_info(host, timeout=1.5)
                if info is not None and not info.power_on:
                    payloads.insert(0, build_remote_key_payload("KEY_POWER"))
                if capability != "power":
                    # Wait briefly for TV to wake before sending app/source/volume command
                    for _ in range(8):
                        check = await self._transport.probe_info(host, timeout=1.0)
                        if check is not None and check.power_on:
                            break
                        await asyncio.sleep(0.5)

            if payloads:
                try:
                    new_token = await self._transport.send_ws_payloads(
                        host=host,
                        payloads=payloads,
                        app_name=self._app_name,
                        token=record.token,
                        use_tls=record.use_tls,
                        timeout=self._command_timeout,
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"Samsung TV command failed for {host}: {exc}. "
                        "Make sure the TV is powered on, on the same Wi-Fi/LAN, and 'Allow' was accepted on screen."
                    ) from exc

                if new_token and new_token != record.token:
                    record.token = new_token
                    await self._persist_record(record)

        return new_state
