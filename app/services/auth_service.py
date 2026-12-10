from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import OAuthAuthorizationCode, PasskeyCredential, User
from app.schemas import AuthTokenResponse, OAuthTokenResponse, UserResponse
from app.security import create_token, decode_token, hash_password, verify_password


async def build_user_response(session: AsyncSession, user: User) -> UserResponse:
    passkey_count_stmt = select(func.count(PasskeyCredential.id)).where(
        PasskeyCredential.user_id == user.id
    )
    passkey_count = int((await session.execute(passkey_count_stmt)).scalar_one() or 0)
    return UserResponse(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        has_password=user.hashed_password is not None,
        passkey_count=passkey_count,
        created_at=user.created_at,
    )


async def issue_auth_tokens(
    session: AsyncSession, user: User, settings: Settings
) -> AuthTokenResponse:
    access_delta = timedelta(minutes=settings.access_token_expire_minutes)
    refresh_delta = timedelta(days=settings.refresh_token_expire_days)

    access_token = create_token(
        subject=user.id,
        token_type="access",
        settings=settings,
        expires_delta=access_delta,
        extra_claims={"email": user.email},
    )
    refresh_token = create_token(
        subject=user.id,
        token_type="refresh",
        settings=settings,
        expires_delta=refresh_delta,
    )
    user_dto = await build_user_response(session, user)
    return AuthTokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=int(access_delta.total_seconds()),
        user=user_dto,
    )


async def register_user(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    display_name: str,
    settings: Settings,
) -> AuthTokenResponse:
    normalized_email = email.strip().lower()
    existing = await session.scalar(select(User).where(User.email == normalized_email))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    user = User(
        email=normalized_email,
        display_name=display_name.strip(),
        hashed_password=hash_password(password),
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return await issue_auth_tokens(session, user, settings)


async def authenticate_user_model(
    session: AsyncSession,
    *,
    email: str,
    password: str,
) -> User:
    normalized_email = email.strip().lower()
    user = await session.scalar(select(User).where(User.email == normalized_email))
    if not user or not user.is_active or not verify_password(password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    return user


async def authenticate_user(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    settings: Settings,
) -> AuthTokenResponse:
    user = await authenticate_user_model(session, email=email, password=password)
    return await issue_auth_tokens(session, user, settings)


async def refresh_user_tokens(
    session: AsyncSession, *, refresh_token: str, settings: Settings
) -> AuthTokenResponse:
    try:
        payload = decode_token(refresh_token, settings, expected_type="refresh")
        user_id = str(payload["sub"])
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token.",
        ) from exc

    user = await session.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
        )
    return await issue_auth_tokens(session, user, settings)


async def create_oauth_code(
    session: AsyncSession,
    *,
    user: User,
    client_id: str,
    redirect_uri: str,
    scope: str,
    settings: Settings,
) -> str:
    if not secrets.compare_digest(client_id, settings.alexa_client_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unknown OAuth client_id.",
        )
    if not settings.is_allowed_oauth_redirect_uri(redirect_uri):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Untrusted OAuth redirect_uri.",
        )
    code = secrets.token_urlsafe(32)
    record = OAuthAuthorizationCode(
        code=code,
        user_id=user.id,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    session.add(record)
    await session.commit()
    return code


async def exchange_oauth_token(
    session: AsyncSession,
    *,
    grant_type: str,
    client_id: str,
    client_secret: str,
    settings: Settings,
    code: str | None = None,
    redirect_uri: str | None = None,
    refresh_token: str | None = None,
) -> OAuthTokenResponse:
    if not secrets.compare_digest(
        client_id, settings.alexa_client_id
    ) or not secrets.compare_digest(client_secret, settings.alexa_client_secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid OAuth client credentials.",
        )

    if grant_type == "authorization_code":
        if not code:
            raise HTTPException(status_code=400, detail="Missing authorization code.")
        record = await session.get(OAuthAuthorizationCode, code)
        now = datetime.now(UTC)
        if not record or record.used or record.client_id != client_id:
            raise HTTPException(status_code=400, detail="Invalid authorization code.")
        expires_at = (
            record.expires_at
            if record.expires_at.tzinfo is not None
            else record.expires_at.replace(tzinfo=UTC)
        )
        if expires_at < now:
            raise HTTPException(status_code=400, detail="Authorization code expired.")
        if redirect_uri and record.redirect_uri != redirect_uri:
            raise HTTPException(status_code=400, detail="Mismatched redirect_uri.")

        record.used = True
        await session.commit()
        user = await session.get(User, record.user_id)
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="User inactive.")
        tokens = await issue_auth_tokens(session, user, settings)
        return OAuthTokenResponse(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            expires_in=tokens.expires_in,
        )

    if grant_type == "refresh_token":
        if not refresh_token:
            raise HTTPException(status_code=400, detail="Missing refresh_token.")
        tokens = await refresh_user_tokens(session, refresh_token=refresh_token, settings=settings)
        return OAuthTokenResponse(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            expires_in=tokens.expires_in,
        )

    raise HTTPException(status_code=400, detail=f"Unsupported grant_type: {grant_type}")
