from __future__ import annotations

import base64
import hashlib
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_SECRET_MARKERS = (
    "dev-only-secret",
    "dev-alexa",
    "change-me",
    "replace-with",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HOME_ASSIST_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["development", "production"] = "development"
    app_name: str = "Home Assist Hub"
    database_url: str = "sqlite+aiosqlite:///./data/home_assist.db"
    jwt_secret: str = "dev-only-secret-change-in-production-32bytes"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 30
    encryption_key: str = ""
    seed_mock_devices: bool = True
    alexa_client_id: str = "home-assist-alexa"
    alexa_client_secret: str = "dev-alexa-client-secret"
    alexa_allowed_redirect_hosts: list[str] = [
        "pitangui.amazon.com",
        "layla.amazon.com",
        "alexa.amazon.co.jp",
    ]
    phone_relay_timeout_seconds: float = 8.0
    cors_origins: list[str] = ["*"]

    # WebAuthn / Passkey (Phase 2)
    webauthn_rp_id: str = "localhost"
    webauthn_rp_name: str = "Home Assist Hub"
    webauthn_expected_origins: list[str] = [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "https://localhost",
    ]
    webauthn_challenge_ttl_seconds: int = 300
    android_package_name: str = "dev.yemliha.homeassist"
    android_sha256_cert_fingerprints: list[str] = []
    apple_app_ids: list[str] = []

    # Philips Hue BLE Adapter (Phase 2 - requires host Bluetooth, e.g. local Python on macOS/Linux)
    hue_ble_enabled: bool = False
    hue_ble_scan_timeout_seconds: float = 5.0
    hue_ble_connect_timeout_seconds: float = 10.0
    hue_ble_known_addresses: list[str] = []

    # Samsung TV Local WebSocket + Wake-on-LAN (Phase 2)
    samsung_tv_enabled: bool = True
    samsung_tv_hosts: list[str] = []
    samsung_tv_ssdp_timeout_seconds: float = 2.0
    samsung_tv_command_timeout_seconds: float = 5.0
    samsung_tv_app_name: str = "HomeAssistHub"

    def get_fernet_key(self) -> bytes:
        if self.encryption_key:
            return self.encryption_key.encode("utf-8")
        digest = hashlib.sha256(self.jwt_secret.encode("utf-8")).digest()
        return base64.urlsafe_b64encode(digest)

    def get_webauthn_expected_origins(self) -> list[str]:
        origins: list[str] = list(self.webauthn_expected_origins)
        https_rp = f"https://{self.webauthn_rp_id}"
        if https_rp not in origins:
            origins.append(https_rp)
        for fingerprint in self.android_sha256_cert_fingerprints:
            cleaned = fingerprint.replace(":", "").strip()
            if not cleaned:
                continue
            try:
                raw = bytes.fromhex(cleaned)
            except ValueError:
                continue
            b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
            android_origin = f"android:apk-key-hash:{b64}"
            if android_origin not in origins:
                origins.append(android_origin)
        return origins

    def check_security_posture(self) -> tuple[list[str], list[str]]:
        """Return (fatal_errors, warnings) for the current runtime environment."""
        errors: list[str] = []
        warnings: list[str] = []

        jwt_lower = self.jwt_secret.strip().lower()
        jwt_weak = len(self.jwt_secret.strip()) < 32 or any(
            marker in jwt_lower for marker in _INSECURE_SECRET_MARKERS
        )
        alexa_lower = self.alexa_client_secret.strip().lower()
        alexa_weak = len(self.alexa_client_secret.strip()) < 16 or any(
            marker in alexa_lower for marker in _INSECURE_SECRET_MARKERS
        )

        if self.environment == "production":
            if jwt_weak:
                errors.append(
                    "HOME_ASSIST_JWT_SECRET must be a random secret (>=32 chars) in production."
                )
            if alexa_weak:
                errors.append(
                    "HOME_ASSIST_ALEXA_CLIENT_SECRET must be changed from the default in production."
                )
            if self.webauthn_rp_id.strip().lower() in ("localhost", "127.0.0.1"):
                warnings.append(
                    "HOME_ASSIST_WEBAUTHN_RP_ID is set to localhost in production; native Passkeys require your HTTPS domain."
                )
            if self.cors_origins == ["*"]:
                warnings.append(
                    "HOME_ASSIST_CORS_ORIGINS is wildcard ['*'] in production; restrict to your app origins."
                )
            if self.seed_mock_devices:
                warnings.append(
                    "HOME_ASSIST_SEED_MOCK_DEVICES is true in production; set false to disable demo mock devices."
                )
        else:
            if jwt_weak:
                warnings.append(
                    "Using default/weak HOME_ASSIST_JWT_SECRET (fine for local development; set a 32+ byte secret and HOME_ASSIST_ENVIRONMENT=production for deployment)."
                )

        return errors, warnings

    def is_allowed_oauth_redirect_uri(self, redirect_uri: str) -> bool:
        """Validate OAuth redirect_uri against trusted Alexa hosts to prevent open redirects."""
        try:
            parsed = urlparse(redirect_uri.strip())
        except Exception:
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        allowed_hosts = {h.strip().lower() for h in self.alexa_allowed_redirect_hosts if h.strip()}
        if parsed.scheme == "https" and host in allowed_hosts:
            return True
        if (
            self.environment == "development"
            and parsed.scheme in ("http", "https")
            and host in ("localhost", "127.0.0.1")
        ):
            return True
        return False


@lru_cache
def get_settings() -> Settings:
    return Settings()
