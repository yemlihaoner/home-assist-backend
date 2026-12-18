from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

# --- Auth ---


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(min_length=1, max_length=120)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: EmailStr
    display_name: str
    has_password: bool = True
    passkey_count: int = 0
    created_at: datetime


class AuthTokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserResponse


class OAuthAuthorizeRequest(BaseModel):
    client_id: str
    redirect_uri: str
    scope: str = "smart_home"
    state: str | None = None


class OAuthAuthorizeResponse(BaseModel):
    code: str
    state: str | None = None
    redirect_uri: str


class OAuthTokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "Bearer"
    expires_in: int


# --- Passkeys / WebAuthn (Phase 2) ---


class PasskeyOptionsResponse(BaseModel):
    challenge_id: str
    options: dict[str, Any]


class PasskeyRegisterVerifyRequest(BaseModel):
    challenge_id: str
    credential: dict[str, Any]
    device_name: str | None = Field(default=None, max_length=120)
    transports: list[str] = Field(default_factory=list)


class PasskeyLoginOptionsRequest(BaseModel):
    email: EmailStr | None = None


class PasskeyLoginVerifyRequest(BaseModel):
    challenge_id: str
    credential: dict[str, Any]


class PasskeyCredentialResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    credential_id: str
    device_name: str | None = None
    transports: list[str] = Field(default_factory=list)
    sign_count: int = 0
    created_at: datetime
    last_used_at: datetime | None = None


# --- Rooms ---


class RoomCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    icon: str = Field(default="home", max_length=64)


class RoomResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    icon: str
    created_at: datetime


# --- Devices ---

CapabilityName = Literal[
    "power",
    "brightness",
    "color_temp",
    "color_xy",
    "audio_volume",
    "media_source",
]


class DeviceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    provider: str
    external_id: str
    name: str
    device_type: str
    room_id: str | None = None
    online: bool
    capabilities: list[str]
    state: dict[str, Any]
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime


class DeviceUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    room_id: str | None = None

    @field_validator("name")
    @classmethod
    def _strip_non_empty_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("Device name cannot be blank.")
        return stripped


class DeviceCommandRequest(BaseModel):
    capability: CapabilityName
    action: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)


class DeviceCommandResponse(BaseModel):
    device: DeviceResponse
    accepted: bool = True


class SamsungTvAddRequest(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    mac: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=120)
    room_name: str | None = Field(default="Living Room", max_length=120)


# --- Scenes ---


class SceneAction(BaseModel):
    device_id: str
    capability: CapabilityName
    action: str
    params: dict[str, Any] = Field(default_factory=dict)


class SceneCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    icon: str = Field(default="sparkles", max_length=64)
    actions: list[SceneAction] = Field(default_factory=list)


class SceneResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    icon: str
    actions: list[dict[str, Any]]
    created_at: datetime


class SceneExecuteResponse(BaseModel):
    scene_id: str
    executed_actions: int
    updated_devices: list[DeviceResponse]


# --- Health & WebSocket Events ---


class HealthResponse(BaseModel):
    status: str = "ok"
    app_name: str
    version: str = "0.1.0"
    adapters: list[str]


class AlexaStatusResponse(BaseModel):
    relay_connected: bool
    relay_connections: int
    relay_device_count: int
    discoverable_devices: int
    discoverable_scenes: int
    accept_grant_linked: bool
    alexa_client_id: str
    oauth_authorize_path: str = "/api/v1/oauth/authorize"
    oauth_token_path: str = "/api/v1/oauth/token"
    directives_path: str = "/api/v1/alexa/directives"
