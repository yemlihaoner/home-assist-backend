from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.config import Settings
from app.models import PasskeyCredential, User, WebAuthnChallenge
from app.schemas import AuthTokenResponse, PasskeyCredentialResponse, PasskeyOptionsResponse
from app.services.auth_service import issue_auth_tokens

logger = logging.getLogger(__name__)


def _extract_client_origin(credential: dict[str, Any]) -> str | None:
    try:
        raw_b64 = credential.get("response", {}).get("clientDataJSON")
        if not isinstance(raw_b64, str):
            return None
        decoded = json.loads(base64url_to_bytes(raw_b64).decode("utf-8"))
        origin = decoded.get("origin")
        return str(origin) if origin is not None else None
    except Exception:
        return None


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _parse_transports(raw_transports: list[str] | None) -> list[AuthenticatorTransport]:
    parsed: list[AuthenticatorTransport] = []
    for item in raw_transports or []:
        try:
            parsed.append(AuthenticatorTransport(item))
        except ValueError:
            continue
    return parsed


def _to_descriptor(cred: PasskeyCredential) -> PublicKeyCredentialDescriptor:
    transports = _parse_transports(cred.transports)
    return PublicKeyCredentialDescriptor(
        id=base64url_to_bytes(cred.credential_id),
        transports=transports or None,
    )


async def _consume_challenge(
    session: AsyncSession,
    *,
    challenge_id: str,
    expected_flow: str,
    expected_user_id: str | None = None,
) -> WebAuthnChallenge:
    record = await session.get(WebAuthnChallenge, challenge_id)
    now = datetime.now(UTC)
    if not record or record.used or record.flow != expected_flow:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or already used WebAuthn challenge.",
        )
    if _as_utc(record.expires_at) < now:
        record.used = True
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="WebAuthn challenge has expired.",
        )
    if expected_user_id is not None and record.user_id != expected_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="WebAuthn challenge does not belong to the authenticated user.",
        )
    record.used = True
    await session.flush()
    return record


async def create_registration_options(
    session: AsyncSession,
    *,
    user: User,
    settings: Settings,
) -> PasskeyOptionsResponse:
    existing_stmt = select(PasskeyCredential).where(PasskeyCredential.user_id == user.id)
    existing_creds = list((await session.scalars(existing_stmt)).all())

    options = generate_registration_options(
        rp_id=settings.webauthn_rp_id,
        rp_name=settings.webauthn_rp_name,
        user_id=user.id.encode("utf-8"),
        user_name=user.email,
        user_display_name=user.display_name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=[_to_descriptor(cred) for cred in existing_creds],
    )

    challenge_record = WebAuthnChallenge(
        challenge=bytes_to_base64url(options.challenge),
        flow="registration",
        user_id=user.id,
        expires_at=datetime.now(UTC) + timedelta(seconds=settings.webauthn_challenge_ttl_seconds),
    )
    session.add(challenge_record)
    await session.commit()
    await session.refresh(challenge_record)

    return PasskeyOptionsResponse(
        challenge_id=challenge_record.id,
        options=json.loads(options_to_json(options)),
    )


async def verify_registration(
    session: AsyncSession,
    *,
    user: User,
    challenge_id: str,
    credential: dict[str, Any],
    device_name: str | None,
    transports: list[str],
    settings: Settings,
) -> PasskeyCredentialResponse:
    challenge_record = await _consume_challenge(
        session,
        challenge_id=challenge_id,
        expected_flow="registration",
        expected_user_id=user.id,
    )

    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge_record.challenge),
            expected_rp_id=settings.webauthn_rp_id,
            expected_origin=settings.get_webauthn_expected_origins(),
            require_user_verification=False,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        await session.commit()  # persist challenge consumption
        logger.warning(
            "Passkey registration failed: %s (client_origin=%s, expected_origins=%s, rp_id=%s)",
            exc,
            _extract_client_origin(credential),
            settings.get_webauthn_expected_origins(),
            settings.webauthn_rp_id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Passkey registration verification failed: {exc}",
        ) from exc

    cred_id_b64 = bytes_to_base64url(verified.credential_id)
    duplicate = await session.scalar(
        select(PasskeyCredential).where(PasskeyCredential.credential_id == cred_id_b64)
    )
    if duplicate:
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This passkey credential is already registered.",
        )

    raw_response = credential.get("response") if isinstance(credential, dict) else None
    response_transports: list[str] = []
    if isinstance(raw_response, dict) and isinstance(raw_response.get("transports"), list):
        response_transports = [str(t) for t in raw_response["transports"]]
    merged_transports = sorted({*transports, *response_transports})

    saved = PasskeyCredential(
        user_id=user.id,
        credential_id=cred_id_b64,
        public_key=bytes_to_base64url(verified.credential_public_key),
        sign_count=int(verified.sign_count),
        device_name=(device_name or "").strip() or None,
        transports=merged_transports,
    )
    session.add(saved)
    await session.commit()
    await session.refresh(saved)
    return PasskeyCredentialResponse.model_validate(saved)


async def create_authentication_options(
    session: AsyncSession,
    *,
    email: str | None,
    settings: Settings,
) -> PasskeyOptionsResponse:
    allow_credentials: list[PublicKeyCredentialDescriptor] | None = None
    bound_user_id: str | None = None

    if email:
        normalized_email = email.strip().lower()
        user = await session.scalar(select(User).where(User.email == normalized_email))
        if user:
            bound_user_id = user.id
            if user.is_active:
                creds = list(
                    (
                        await session.scalars(
                            select(PasskeyCredential).where(PasskeyCredential.user_id == user.id)
                        )
                    ).all()
                )
                if creds:
                    allow_credentials = [_to_descriptor(cred) for cred in creds]

    options = generate_authentication_options(
        rp_id=settings.webauthn_rp_id,
        allow_credentials=allow_credentials,
        user_verification=UserVerificationRequirement.PREFERRED,
    )

    challenge_record = WebAuthnChallenge(
        challenge=bytes_to_base64url(options.challenge),
        flow="authentication",
        user_id=bound_user_id,
        expires_at=datetime.now(UTC) + timedelta(seconds=settings.webauthn_challenge_ttl_seconds),
    )
    session.add(challenge_record)
    await session.commit()
    await session.refresh(challenge_record)

    return PasskeyOptionsResponse(
        challenge_id=challenge_record.id,
        options=json.loads(options_to_json(options)),
    )


async def verify_authentication(
    session: AsyncSession,
    *,
    challenge_id: str,
    credential: dict[str, Any],
    settings: Settings,
) -> AuthTokenResponse:
    challenge_record = await _consume_challenge(
        session,
        challenge_id=challenge_id,
        expected_flow="authentication",
    )

    cred_id = credential.get("id") or credential.get("rawId")
    if not isinstance(cred_id, str) or not cred_id:
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing passkey credential id.",
        )

    passkey = await session.scalar(
        select(PasskeyCredential).where(PasskeyCredential.credential_id == cred_id)
    )
    if not passkey:
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown passkey credential.",
        )

    if challenge_record.user_id is not None and passkey.user_id != challenge_record.user_id:
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Passkey does not match requested account.",
        )

    user = await session.get(User, passkey.user_id)
    if not user or not user.is_active:
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account not found or inactive.",
        )

    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge_record.challenge),
            expected_rp_id=settings.webauthn_rp_id,
            expected_origin=settings.get_webauthn_expected_origins(),
            credential_public_key=base64url_to_bytes(passkey.public_key),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=False,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        await session.commit()
        logger.warning(
            "Passkey authentication failed: %s (client_origin=%s, expected_origins=%s, rp_id=%s)",
            exc,
            _extract_client_origin(credential),
            settings.get_webauthn_expected_origins(),
            settings.webauthn_rp_id,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Passkey authentication verification failed: {exc}",
        ) from exc

    passkey.sign_count = int(verified.new_sign_count)
    passkey.last_used_at = datetime.now(UTC)
    await session.commit()
    return await issue_auth_tokens(session, user, settings)


async def list_user_passkeys(
    session: AsyncSession, *, user: User
) -> list[PasskeyCredentialResponse]:
    stmt = (
        select(PasskeyCredential)
        .where(PasskeyCredential.user_id == user.id)
        .order_by(PasskeyCredential.created_at.desc())
    )
    creds = list((await session.scalars(stmt)).all())
    return [PasskeyCredentialResponse.model_validate(cred) for cred in creds]


async def delete_user_passkey(session: AsyncSession, *, user: User, passkey_id: str) -> None:
    passkey = await session.get(PasskeyCredential, passkey_id)
    if not passkey or passkey.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Passkey not found.",
        )

    if user.hashed_password is None:
        count_stmt = select(func.count(PasskeyCredential.id)).where(
            PasskeyCredential.user_id == user.id
        )
        total = int((await session.execute(count_stmt)).scalar_one() or 0)
        if total <= 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot remove the last passkey on a passwordless account.",
            )

    await session.delete(passkey)
    await session.commit()
