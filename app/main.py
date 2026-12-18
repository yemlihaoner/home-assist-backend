from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from app.adapters.hue_ble_adapter import HueBleAdapter
from app.adapters.mock_adapter import MockSmartHomeAdapter
from app.adapters.phone_relay_adapter import PhoneRelayAdapter, PhoneRelayHub
from app.adapters.registry import AdapterRegistry
from app.adapters.samsung_tv_adapter import SamsungTvAdapter, SamsungTvConfigRecord
from app.api import alexa, auth, devices, rooms, scenes, ws
from app.config import Settings, get_settings
from app.database import create_engine_and_sessionmaker, init_db
from app.events import EventBus
from app.models import IntegrationCredential
from app.schemas import HealthResponse
from app.security import decrypt_json, encrypt_json
from app.tenancy import current_owner_id

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or get_settings()
    engine, session_factory = create_engine_and_sessionmaker(app_settings.database_url)
    event_bus = EventBus()
    phone_relay_hub = PhoneRelayHub(
        command_timeout_seconds=app_settings.phone_relay_timeout_seconds
    )
    registry = AdapterRegistry()
    registry.register(PhoneRelayAdapter("phone_ble", phone_relay_hub))
    registry.register(PhoneRelayAdapter("phone_samsung_tv", phone_relay_hub))

    if app_settings.seed_mock_devices:
        registry.register(MockSmartHomeAdapter())
    if app_settings.hue_ble_enabled:
        registry.register(
            HueBleAdapter(
                scan_timeout=app_settings.hue_ble_scan_timeout_seconds,
                connect_timeout=app_settings.hue_ble_connect_timeout_seconds,
                known_addresses=app_settings.hue_ble_known_addresses,
            )
        )
    if app_settings.samsung_tv_enabled:

        async def _load_samsung_records() -> list[SamsungTvConfigRecord]:
            owner_id = current_owner_id.get()
            if not owner_id:
                return []
            async with session_factory() as session:
                stmt = select(IntegrationCredential).where(
                    IntegrationCredential.owner_id == owner_id,
                    IntegrationCredential.provider.like("samsung_tv:%"),
                )
                rows = list((await session.scalars(stmt)).all())
                records: list[SamsungTvConfigRecord] = []
                for row in rows:
                    try:
                        payload = decrypt_json(row.encrypted_payload, app_settings)
                        records.append(
                            SamsungTvConfigRecord(
                                host=str(payload["host"]),
                                name=payload.get("name"),
                                mac=payload.get("mac"),
                                token=payload.get("token"),
                                use_tls=bool(payload.get("use_tls", True)),
                                room_name=payload.get("room_name"),
                            )
                        )
                    except Exception:
                        continue
                return records

        async def _save_samsung_record(record: SamsungTvConfigRecord) -> None:
            owner_id = current_owner_id.get()
            if not owner_id:
                raise RuntimeError("Cannot persist Samsung TV credentials without an owning user.")
            key = f"samsung_tv:{record.host}"
            encrypted = encrypt_json(
                {
                    "host": record.host,
                    "name": record.name,
                    "mac": record.mac,
                    "token": record.token,
                    "use_tls": record.use_tls,
                    "room_name": record.room_name,
                },
                app_settings,
            )
            async with session_factory() as session:
                existing = await session.scalar(
                    select(IntegrationCredential).where(
                        IntegrationCredential.owner_id == owner_id,
                        IntegrationCredential.provider == key,
                    )
                )
                if existing:
                    existing.encrypted_payload = encrypted
                else:
                    session.add(
                        IntegrationCredential(
                            owner_id=owner_id,
                            provider=key,
                            encrypted_payload=encrypted,
                        )
                    )
                await session.commit()

        registry.register(
            SamsungTvAdapter(
                configured_hosts=app_settings.samsung_tv_hosts,
                ssdp_timeout=app_settings.samsung_tv_ssdp_timeout_seconds,
                command_timeout=app_settings.samsung_tv_command_timeout_seconds,
                app_name=app_settings.samsung_tv_app_name,
                load_records=_load_samsung_records,
                save_record=_save_samsung_record,
            )
        )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        fatal_errors, security_warnings = app_settings.check_security_posture()
        for warning in security_warnings:
            logger.warning("Security posture warning: %s", warning)
        if fatal_errors:
            joined = "; ".join(fatal_errors)
            logger.error("Refusing to start in production mode: %s", joined)
            raise RuntimeError(f"Unsafe production configuration: {joined}")

        await init_db(engine)
        try:
            yield
        finally:
            await engine.dispose()

    application = FastAPI(
        title=app_settings.app_name,
        version="0.1.0",
        description="Self-hosted Home Assist Hub API with unified smart home device adapters, WebSockets, and Alexa Smart Home v3 bridge.",
        lifespan=lifespan,
    )

    application.state.settings = app_settings
    application.state.engine = engine
    application.state.session_factory = session_factory
    application.state.event_bus = event_bus
    application.state.phone_relay_hub = phone_relay_hub
    application.state.adapter_registry = registry

    application.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            app_name=app_settings.app_name,
            version=application.version,
            adapters=registry.list_providers(),
        )

    @application.get("/.well-known/assetlinks.json", tags=["system"])
    async def android_asset_links() -> list[dict[str, object]]:
        if not app_settings.android_sha256_cert_fingerprints:
            return []
        return [
            {
                "relation": [
                    "delegate_permission/common.handle_all_urls",
                    "delegate_permission/common.get_login_creds",
                ],
                "target": {
                    "namespace": "android_app",
                    "package_name": app_settings.android_package_name,
                    "sha256_cert_fingerprints": app_settings.android_sha256_cert_fingerprints,
                },
            }
        ]

    @application.get("/.well-known/apple-app-site-association", tags=["system"])
    async def apple_app_site_association() -> dict[str, object]:
        return {
            "webcredentials": {
                "apps": app_settings.apple_app_ids,
            }
        }

    application.include_router(auth.router)
    application.include_router(rooms.router)
    application.include_router(devices.router)
    application.include_router(scenes.router)
    application.include_router(alexa.router)
    application.include_router(ws.router)

    return application


app = create_app()
