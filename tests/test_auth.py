from __future__ import annotations

import httpx
import pytest


@pytest.mark.asyncio
async def test_register_login_refresh_and_me(client: httpx.AsyncClient) -> None:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "user@example.com",
            "password": "StrongPassword123!",
            "display_name": "Home Owner",
        },
    )
    assert reg.status_code == 201
    reg_body = reg.json()
    assert reg_body["user"]["email"] == "user@example.com"
    assert reg_body["user"]["has_password"] is True
    assert reg_body["user"]["passkey_count"] == 0
    assert reg_body["access_token"]
    assert reg_body["refresh_token"]

    # Duplicate email should fail with 409
    dup = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "user@example.com",
            "password": "AnotherPassword123!",
            "display_name": "Duplicate",
        },
    )
    assert dup.status_code == 409

    # Wrong password fails with 401
    bad_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "user@example.com", "password": "wrong"},
    )
    assert bad_login.status_code == 401

    # Valid login succeeds
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "user@example.com", "password": "StrongPassword123!"},
    )
    assert login.status_code == 200
    tokens = login.json()

    # /me returns user profile
    me = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json()["display_name"] == "Home Owner"

    # Refresh token issues fresh access token
    refreshed = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"]


@pytest.mark.asyncio
async def test_alexa_oauth2_account_linking_flow(client: httpx.AsyncClient) -> None:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "alexa-owner@example.com",
            "password": "StrongPassword123!",
            "display_name": "Owner",
        },
    )
    user_token = reg.json()["access_token"]

    authz = await client.post(
        "/api/v1/oauth/authorize",
        headers={"Authorization": f"Bearer {user_token}"},
        json={
            "client_id": "test-alexa-client",
            "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
            "state": "xyz123",
        },
    )
    assert authz.status_code == 200
    code = authz.json()["code"]
    assert authz.json()["state"] == "xyz123"

    token_resp = await client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": "test-alexa-client",
            "client_secret": "test-alexa-secret",
            "code": code,
            "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
        },
    )
    assert token_resp.status_code == 200
    oauth_tokens = token_resp.json()
    assert oauth_tokens["access_token"]
    assert oauth_tokens["refresh_token"]

    # Reusing the same authorization code must fail
    reuse = await client.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": "test-alexa-client",
            "client_secret": "test-alexa-secret",
            "code": code,
            "redirect_uri": "https://pitangui.amazon.com/api/skill/link/TEST",
        },
    )
    assert reuse.status_code == 400
