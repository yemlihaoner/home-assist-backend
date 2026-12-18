from __future__ import annotations

import base64
import html
import secrets
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.registry import AdapterRegistry
from app.api.deps import (
    get_adapter_registry,
    get_app_settings,
    get_current_user,
    get_db_session,
    get_event_bus,
)
from app.config import Settings
from app.events import EventBus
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
from app.services.device_service import seed_mock_devices_for_user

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
    registry: AdapterRegistry = Depends(get_adapter_registry),
    event_bus: EventBus = Depends(get_event_bus),
) -> AuthTokenResponse:
    tokens = await auth_service.register_user(
        session,
        email=body.email,
        password=body.password,
        display_name=body.display_name,
        settings=settings,
    )
    if settings.seed_mock_devices:
        await seed_mock_devices_for_user(session, registry, event_bus, owner_id=tokens.user.id)
    return tokens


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

_OAUTH_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
)


def _render_oauth_login_html(
    *,
    app_name: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    state: str,
    email: str = "",
    error: str | None = None,
) -> str:
    safe_app = html.escape(app_name)
    safe_client = html.escape(client_id)
    safe_redirect = html.escape(redirect_uri)
    safe_scope = html.escape(scope)
    safe_state = html.escape(state)
    safe_email = html.escape(email)
    error_block = f'<div class="error" role="alert">{html.escape(error)}</div>' if error else ""
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Link {safe_app} with Alexa</title>
  <style>
    body {{
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0f172a; color: #e2e8f0; display: flex; min-height: 100vh;
      align-items: center; justify-content: center; padding: 16px;
    }}
    .card {{
      width: 100%; max-width: 400px; background: #1e293b; border-radius: 16px;
      padding: 28px; box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
      border: 1px solid rgba(148, 163, 184, 0.18);
    }}
    h1 {{ margin: 0 0 8px; font-size: 1.35rem; color: #f8fafc; }}
    p {{ margin: 0 0 20px; color: #94a3b8; font-size: 0.92rem; line-height: 1.45; }}
    label {{ display: block; font-size: 0.85rem; margin: 12px 0 6px; color: #cbd5e1; }}
    input[type="email"], input[type="password"] {{
      width: 100%; box-sizing: border-box; padding: 11px 12px; border-radius: 10px;
      border: 1px solid #334155; background: #0f172a; color: #f8fafc; font-size: 1rem;
    }}
    button {{
      width: 100%; margin-top: 20px; padding: 12px; border: 0; border-radius: 10px;
      background: #38bdf8; color: #082f49; font-weight: 700; font-size: 1rem; cursor: pointer;
    }}
    .error {{
      background: rgba(239, 68, 68, 0.16); border: 1px solid rgba(248, 113, 113, 0.5);
      color: #fecaca; padding: 10px 12px; border-radius: 10px; margin-bottom: 14px;
      font-size: 0.9rem;
    }}
    .meta {{ margin-top: 16px; font-size: 0.78rem; color: #64748b; text-align: center; }}
  </style>
</head>
<body>
  <main class="card">
    <h1>Link {safe_app}</h1>
    <p>Sign in with your Home Assist account to authorize Amazon Alexa to discover and control your smart devices and scenes.</p>
    {error_block}
    <form method="post" action="/api/v1/oauth/authorize/submit">
      <input type="hidden" name="client_id" value="{safe_client}" />
      <input type="hidden" name="redirect_uri" value="{safe_redirect}" />
      <input type="hidden" name="scope" value="{safe_scope}" />
      <input type="hidden" name="state" value="{safe_state}" />
      <label for="email">Email</label>
      <input id="email" name="email" type="email" value="{safe_email}" required autocomplete="username" />
      <label for="password">Password</label>
      <input id="password" name="password" type="password" required autocomplete="current-password" />
      <button type="submit">Authorize Alexa</button>
    </form>
    <div class="meta">Requested scope: {safe_scope}</div>
  </main>
</body>
</html>"""


def _build_oauth_redirect_url(redirect_uri: str, *, code: str, state: str | None) -> str:
    parsed = urlparse(redirect_uri)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    params["code"] = code
    if state:
        params["state"] = state
    return urlunparse(parsed._replace(query=urlencode(params)))


def _extract_basic_credentials(authorization: str | None) -> tuple[str | None, str | None]:
    if not authorization or not authorization.lower().startswith("basic "):
        return None, None
    encoded = authorization[6:].strip()
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
    except Exception:
        return None, None
    if ":" not in decoded:
        return None, None
    cid, csec = decoded.split(":", 1)
    return cid, csec


@router.get("/api/v1/oauth/authorize", response_class=HTMLResponse)
async def oauth_authorize_page(
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    response_type: str = Query(default="code"),
    scope: str = Query(default="smart_home"),
    state: str = Query(default=""),
    settings: Settings = Depends(get_app_settings),
) -> HTMLResponse:
    if response_type != "code":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only response_type=code is supported.",
        )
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
    content = _render_oauth_login_html(
        app_name=settings.app_name,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        state=state,
    )
    return HTMLResponse(content=content, headers={"Content-Security-Policy": _OAUTH_CSP})


@router.post("/api/v1/oauth/authorize/submit", response_model=None)
async def oauth_authorize_submit(
    email: str = Form(...),
    password: str = Form(...),
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    scope: str = Form(default="smart_home"),
    state: str = Form(default=""),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> Response:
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
    try:
        user = await auth_service.authenticate_user_model(
            session,
            email=email,
            password=password,
        )
    except HTTPException:
        content = _render_oauth_login_html(
            app_name=settings.app_name,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            state=state,
            email=email,
            error="Invalid email or password. Please try again.",
        )
        return HTMLResponse(
            content=content,
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"Content-Security-Policy": _OAUTH_CSP},
        )

    code = await auth_service.create_oauth_code(
        session,
        user=user,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        settings=settings,
    )
    target = _build_oauth_redirect_url(redirect_uri, code=code, state=state or None)
    return RedirectResponse(url=target, status_code=status.HTTP_302_FOUND)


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
    client_id: str | None = Form(default=None),
    client_secret: str | None = Form(default=None),
    code: str | None = Form(default=None),
    redirect_uri: str | None = Form(default=None),
    refresh_token: str | None = Form(default=None),
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_app_settings),
) -> OAuthTokenResponse:
    basic_id, basic_secret = _extract_basic_credentials(authorization)
    resolved_client_id = client_id or basic_id or ""
    resolved_client_secret = client_secret or basic_secret or ""
    return await auth_service.exchange_oauth_token(
        session,
        grant_type=grant_type,
        client_id=resolved_client_id,
        client_secret=resolved_client_secret,
        code=code,
        redirect_uri=redirect_uri,
        refresh_token=refresh_token,
        settings=settings,
    )
