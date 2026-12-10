from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings
from app.main import create_app


@pytest.mark.asyncio
async def test_production_mode_refuses_default_secrets(tmp_path: Path) -> None:
    unsafe_prod = Settings(
        environment="production",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'unsafe.db'}",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
    )
    app = create_app(unsafe_prod)
    with pytest.raises(RuntimeError, match="Unsafe production configuration"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.asyncio
async def test_production_mode_starts_with_strong_secrets_and_reports_warnings(
    tmp_path: Path,
) -> None:
    safe_prod = Settings(
        environment="production",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'safe.db'}",
        jwt_secret="super-strong-random-production-jwt-secret-key-64-bytes-long",
        alexa_client_secret="super-strong-alexa-secret-value-2026",
        webauthn_rp_id="hub.example.com",
        cors_origins=["https://hub.example.com"],
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
    )
    errors, warnings = safe_prod.check_security_posture()
    assert errors == []
    assert warnings == []

    app = create_app(safe_prod)
    async with app.router.lifespan_context(app):
        assert app.state.settings.environment == "production"


def test_development_mode_warns_without_blocking_default_secret() -> None:
    dev = Settings(environment="development")
    errors, warnings = dev.check_security_posture()
    assert errors == []
    assert any("HOME_ASSIST_JWT_SECRET" in w for w in warnings)
