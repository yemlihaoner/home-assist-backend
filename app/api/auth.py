from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings, get_current_user, get_db_session
from app.config import Settings
from app.models import User
from app.schemas import (
    AuthTokenResponse,
    LoginRequest,
    OAuthAuthorizeRequest,
    OAuthAuthorizeResponse,
    OAuthTokenResponse,
    PasskeyCredentialResponse,
    PasskeyLoginOptionsRequest,
    PasskeyLoginVerifyRequest,
    PasskeyOptionsResponse,
    PasskeyRegisterVerifyRequest,
    RefreshTokenRequest,
    RegisterRequest,
    UserResponse,
)
from app.services import auth_service, passkey_service

router = APIRouter(tags=["auth"])


@router.post(
    "/api/v1/auth/register",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    body: RegisterRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> AuthTokenResponse:
    return await auth_service.register_user(
        session,
        email=body.email,
        password=body.password,
        display_name=body.display_name,
        settings=settings,
    )


@router.post("/api/v1/auth/login", response_model=AuthTokenResponse)
async def login(
    body: LoginRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> AuthTokenResponse:
    return await auth_service.authenticate_user(
        session,
        email=body.email,
        password=body.password,
        settings=settings,
    )


@router.post("/api/v1/auth/refresh", response_model=AuthTokenResponse)
async def refresh(
    body: RefreshTokenRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> AuthTokenResponse:
    return await auth_service.refresh_user_tokens(
        session,
        refresh_token=body.refresh_token,
        settings=settings,
    )


@router.get("/api/v1/auth/me", response_model=UserResponse)
async def me(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> UserResponse:
    return await auth_service.build_user_response(session, user)


# --- Passkeys / WebAuthn (Phase 2) ---


@router.post(
    "/api/v1/auth/passkeys/register/options",
    response_model=PasskeyOptionsResponse,
)
async def passkey_register_options(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> PasskeyOptionsResponse:
    return await passkey_service.create_registration_options(
        session,
        user=user,
        settings=settings,
    )


@router.post(
    "/api/v1/auth/passkeys/register/verify",
    response_model=PasskeyCredentialResponse,
    status_code=status.HTTP_201_CREATED,
)
async def passkey_register_verify(
    body: PasskeyRegisterVerifyRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> PasskeyCredentialResponse:
    return await passkey_service.verify_registration(
        session,
        user=user,
        challenge_id=body.challenge_id,
        credential=body.credential,
        device_name=body.device_name,
        transports=body.transports,
        settings=settings,
    )


@router.post(
    "/api/v1/auth/passkeys/login/options",
    response_model=PasskeyOptionsResponse,
)
async def passkey_login_options(
    body: PasskeyLoginOptionsRequest | None = None,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> PasskeyOptionsResponse:
    return await passkey_service.create_authentication_options(
        session,
        email=body.email if body else None,
        settings=settings,
    )


@router.post(
    "/api/v1/auth/passkeys/login/verify",
    response_model=AuthTokenResponse,
)
async def passkey_login_verify(
    body: PasskeyLoginVerifyRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> AuthTokenResponse:
    return await passkey_service.verify_authentication(
        session,
        challenge_id=body.challenge_id,
        credential=body.credential,
        settings=settings,
    )


@router.get(
    "/api/v1/auth/passkeys",
    response_model=list[PasskeyCredentialResponse],
)
async def list_passkeys(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[PasskeyCredentialResponse]:
    return await passkey_service.list_user_passkeys(session, user=user)


@router.delete(
    "/api/v1/auth/passkeys/{passkey_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_passkey(
    passkey_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    await passkey_service.delete_user_passkey(session, user=user, passkey_id=passkey_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- OAuth 2.0 Server Endpoints (Alexa Account Linking) ---


@router.post("/api/v1/oauth/authorize", response_model=OAuthAuthorizeResponse)
async def oauth_authorize(
    body: OAuthAuthorizeRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> OAuthAuthorizeResponse:
    code = await auth_service.create_oauth_code(
        session,
        user=user,
        client_id=body.client_id,
        redirect_uri=body.redirect_uri,
        scope=body.scope,
        settings=settings,
    )
    return OAuthAuthorizeResponse(
        code=code,
        state=body.state,
        redirect_uri=body.redirect_uri,
    )


@router.post("/api/v1/oauth/token", response_model=OAuthTokenResponse)
async def oauth_token(
    grant_type: str = Form(...),
    client_id: str = Form(...),
    client_secret: str = Form(...),
    code: str | None = Form(default=None),
    redirect_uri: str | None = Form(default=None),
    refresh_token: str | None = Form(default=None),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> OAuthTokenResponse:
    return await auth_service.exchange_oauth_token(
        session,
        grant_type=grant_type,
        client_id=client_id,
        client_secret=client_secret,
        code=code,
        redirect_uri=redirect_uri,
        refresh_token=refresh_token,
        settings=settings,
    )
