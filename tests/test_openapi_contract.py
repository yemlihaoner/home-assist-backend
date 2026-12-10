from __future__ import annotations

import json
from pathlib import Path

from app.main import create_app


def test_openapi_schema_contains_required_mobile_and_alexa_contracts() -> None:
    app = create_app()
    schema = app.openapi()
    paths = schema["paths"]

    required_paths = [
        "/health",
        "/api/v1/auth/register",
        "/api/v1/auth/login",
        "/api/v1/auth/refresh",
        "/api/v1/auth/me",
        "/api/v1/auth/passkeys/register/options",
        "/api/v1/auth/passkeys/register/verify",
        "/api/v1/auth/passkeys/login/options",
        "/api/v1/auth/passkeys/login/verify",
        "/api/v1/auth/passkeys",
        "/api/v1/auth/passkeys/{passkey_id}",
        "/api/v1/oauth/authorize",
        "/api/v1/oauth/token",
        "/api/v1/rooms",
        "/api/v1/devices",
        "/api/v1/devices/discover",
        "/api/v1/devices/samsung-tv",
        "/api/v1/devices/{device_id}",
        "/api/v1/devices/{device_id}/commands",
        "/api/v1/scenes",
        "/api/v1/scenes/{scene_id}/execute",
        "/api/v1/alexa/directives",
    ]
    for path in required_paths:
        assert path in paths, f"Missing expected contract path: {path}"

    contract_file = Path(__file__).resolve().parent.parent / "contracts" / "openapi.json"
    if contract_file.exists():
        committed = json.loads(contract_file.read_text(encoding="utf-8"))
        assert set(required_paths).issubset(set(committed["paths"].keys()))
