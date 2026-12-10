from __future__ import annotations

import hashlib
import json
import os
import struct
from pathlib import Path
from typing import Any

import cbor2
import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url

from app.config import Settings
from app.main import create_app


class _VirtualAuthenticator:
    """Minimal spec-compliant ECDSA P-256 FIDO2 virtual authenticator for tests."""

    def __init__(self, rp_id: str = "localhost") -> None:
        self.rp_id = rp_id
        self.credential_id = os.urandom(32)
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.sign_count = 0

    def _cose_public_key_bytes(self) -> bytes:
        numbers = self.private_key.public_key().public_numbers()
        x = numbers.x.to_bytes(32, "big")
        y = numbers.y.to_bytes(32, "big")
        cose_key = {
            1: 2,  # kty: EC2
            3: -7,  # alg: ES256
            -1: 1,  # crv: P-256
            -2: x,
            -3: y,
        }
        return cbor2.dumps(cose_key)

    def create_registration_credential(
        self,
        *,
        challenge: str,
        origin: str = "http://127.0.0.1:8000",
    ) -> dict[str, Any]:
        rp_id_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        # UP (0x01) | UV (0x04) | AT (0x40) = 0x45
        flags = bytes([0x45])
        sign_count_bytes = struct.pack(">I", self.sign_count)
        aaguid = bytes(16)
        cred_id_len = struct.pack(">H", len(self.credential_id))
        cose_pub = self._cose_public_key_bytes()

        auth_data = (
            rp_id_hash
            + flags
            + sign_count_bytes
            + aaguid
            + cred_id_len
            + self.credential_id
            + cose_pub
        )
        attestation_object = cbor2.dumps(
            {
                "fmt": "none",
                "attStmt": {},
                "authData": auth_data,
            }
        )
        client_data_json = json.dumps(
            {
                "type": "webauthn.create",
                "challenge": challenge,
                "origin": origin,
                "crossOrigin": False,
            }
        ).encode("utf-8")

        cred_id_b64 = bytes_to_base64url(self.credential_id)
        return {
            "id": cred_id_b64,
            "rawId": cred_id_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(client_data_json),
                "attestationObject": bytes_to_base64url(attestation_object),
                "transports": ["internal", "hybrid"],
            },
        }

    def create_authentication_credential(
        self,
        *,
        challenge: str,
        origin: str = "http://127.0.0.1:8000",
        increment_sign_count: bool = True,
    ) -> dict[str, Any]:
        if increment_sign_count:
            self.sign_count += 1
        rp_id_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        # UP (0x01) | UV (0x04) = 0x05
        flags = bytes([0x05])
        sign_count_bytes = struct.pack(">I", self.sign_count)
        authenticator_data = rp_id_hash + flags + sign_count_bytes

        client_data_json = json.dumps(
            {
                "type": "webauthn.get",
                "challenge": challenge,
                "origin": origin,
                "crossOrigin": False,
            }
        ).encode("utf-8")
        client_data_hash = hashlib.sha256(client_data_json).digest()
        signature = self.private_key.sign(
            authenticator_data + client_data_hash,
            ec.ECDSA(hashes.SHA256()),
        )

        cred_id_b64 = bytes_to_base64url(self.credential_id)
        return {
            "id": cred_id_b64,
            "rawId": cred_id_b64,
            "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(client_data_json),
                "authenticatorData": bytes_to_base64url(authenticator_data),
                "signature": bytes_to_base64url(signature),
            },
        }


@pytest.mark.asyncio
async def test_passkey_register_login_list_delete_and_replay_protection(
    client: httpx.AsyncClient,
) -> None:
    # 1. Create a normal account first
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "passkey@example.com",
            "password": "StrongPassword123!",
            "display_name": "Passkey Owner",
        },
    )
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 2. Request registration options
    reg_opts_resp = await client.post(
        "/api/v1/auth/passkeys/register/options",
        headers=headers,
    )
    assert reg_opts_resp.status_code == 200
    reg_opts = reg_opts_resp.json()
    challenge_id = reg_opts["challenge_id"]
    challenge = reg_opts["options"]["challenge"]
    assert reg_opts["options"]["rp"]["id"] == "localhost"

    # 3. Sign with virtual FIDO2 authenticator & verify registration
    auth = _VirtualAuthenticator(rp_id="localhost")
    reg_cred = auth.create_registration_credential(challenge=challenge)
    verify_reg = await client.post(
        "/api/v1/auth/passkeys/register/verify",
        headers=headers,
        json={
            "challenge_id": challenge_id,
            "credential": reg_cred,
            "device_name": "Samsung Galaxy S24",
            "transports": ["internal"],
        },
    )
    assert verify_reg.status_code == 201
    created_passkey = verify_reg.json()
    assert created_passkey["device_name"] == "Samsung Galaxy S24"
    assert "internal" in created_passkey["transports"]
    assert "hybrid" in created_passkey["transports"]

    # Reusing the same registration challenge must fail (replay protection)
    replay_reg = await client.post(
        "/api/v1/auth/passkeys/register/verify",
        headers=headers,
        json={
            "challenge_id": challenge_id,
            "credential": reg_cred,
            "device_name": "Replay",
        },
    )
    assert replay_reg.status_code == 400

    # /me now shows passkey_count == 1
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["passkey_count"] == 1

    # 4. Login with passkey (email-targeted)
    login_opts_resp = await client.post(
        "/api/v1/auth/passkeys/login/options",
        json={"email": "passkey@example.com"},
    )
    assert login_opts_resp.status_code == 200
    login_opts = login_opts_resp.json()
    assert len(login_opts["options"]["allowCredentials"]) == 1

    assertion = auth.create_authentication_credential(challenge=login_opts["options"]["challenge"])
    login_verify = await client.post(
        "/api/v1/auth/passkeys/login/verify",
        json={
            "challenge_id": login_opts["challenge_id"],
            "credential": assertion,
        },
    )
    assert login_verify.status_code == 200
    login_tokens = login_verify.json()
    assert login_tokens["access_token"]
    assert login_tokens["user"]["email"] == "passkey@example.com"

    # 5. Discoverable passkey login (no email supplied)
    disc_opts = (await client.post("/api/v1/auth/passkeys/login/options")).json()
    disc_assertion = auth.create_authentication_credential(
        challenge=disc_opts["options"]["challenge"]
    )
    disc_verify = await client.post(
        "/api/v1/auth/passkeys/login/verify",
        json={
            "challenge_id": disc_opts["challenge_id"],
            "credential": disc_assertion,
        },
    )
    assert disc_verify.status_code == 200

    # 6. Cloned authenticator detection (sign_count does not increment)
    clone_opts = (await client.post("/api/v1/auth/passkeys/login/options")).json()
    clone_assertion = auth.create_authentication_credential(
        challenge=clone_opts["options"]["challenge"],
        increment_sign_count=False,
    )
    clone_verify = await client.post(
        "/api/v1/auth/passkeys/login/verify",
        json={
            "challenge_id": clone_opts["challenge_id"],
            "credential": clone_assertion,
        },
    )
    assert clone_verify.status_code == 401

    # 7. List passkeys shows updated sign_count and last_used_at
    listed = await client.get("/api/v1/auth/passkeys", headers=headers)
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["sign_count"] == 2
    assert items[0]["last_used_at"] is not None

    # 8. Delete passkey
    deleted = await client.delete(
        f"/api/v1/auth/passkeys/{created_passkey['id']}",
        headers=headers,
    )
    assert deleted.status_code == 204

    me_after = await client.get("/api/v1/auth/me", headers=headers)
    assert me_after.json()["passkey_count"] == 0


@pytest.mark.asyncio
async def test_android_apk_key_hash_origin_and_well_known_endpoints(
    tmp_path: Path,
) -> None:
    sample_sha256_bytes = bytes(range(32))
    sample_fingerprint = ":".join(f"{b:02X}" for b in sample_sha256_bytes)
    expected_android_origin = f"android:apk-key-hash:{bytes_to_base64url(sample_sha256_bytes)}"

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'android_passkey.db'}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=False,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
        webauthn_rp_id="hub.example.com",
        webauthn_rp_name="Home Assist Hub",
        android_package_name="dev.yemliha.homeassist",
        android_sha256_cert_fingerprints=[sample_fingerprint],
        apple_app_ids=["TEAMID1234.dev.yemliha.homeassist"],
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # Well-known Digital Asset Links & Apple App Site Association
            assetlinks = await ac.get("/.well-known/assetlinks.json")
            assert assetlinks.status_code == 200
            links_body = assetlinks.json()
            assert links_body[0]["target"]["package_name"] == "dev.yemliha.homeassist"
            assert links_body[0]["target"]["sha256_cert_fingerprints"] == [sample_fingerprint]

            aasa = await ac.get("/.well-known/apple-app-site-association")
            assert aasa.status_code == 200
            assert aasa.json()["webcredentials"]["apps"] == ["TEAMID1234.dev.yemliha.homeassist"]

            # Register user & verify Android native origin is accepted
            reg = await ac.post(
                "/api/v1/auth/register",
                json={
                    "email": "android@example.com",
                    "password": "StrongPassword123!",
                    "display_name": "Android User",
                },
            )
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}
            opts = (await ac.post("/api/v1/auth/passkeys/register/options", headers=headers)).json()

            auth = _VirtualAuthenticator(rp_id="hub.example.com")
            cred = auth.create_registration_credential(
                challenge=opts["options"]["challenge"],
                origin=expected_android_origin,
            )
            verify = await ac.post(
                "/api/v1/auth/passkeys/register/verify",
                headers=headers,
                json={
                    "challenge_id": opts["challenge_id"],
                    "credential": cred,
                    "device_name": "Galaxy S24",
                },
            )
            assert verify.status_code == 201
            pk_id = verify.json()["id"]

            # Unknown passkey credential on login must fail with 401
            login_opts = (await ac.post("/api/v1/auth/passkeys/login/options")).json()
            unknown_auth = _VirtualAuthenticator(rp_id="hub.example.com")
            bad_login = await ac.post(
                "/api/v1/auth/passkeys/login/verify",
                json={
                    "challenge_id": login_opts["challenge_id"],
                    "credential": unknown_auth.create_authentication_credential(
                        challenge=login_opts["options"]["challenge"],
                        origin=expected_android_origin,
                    ),
                },
            )
            assert bad_login.status_code == 401

            # Passwordless lockout guard: removing password makes deleting last passkey fail with 400
            from sqlalchemy import update

            from app.models import User

            async with app.state.session_factory() as session:
                await session.execute(
                    update(User)
                    .where(User.email == "android@example.com")
                    .values(hashed_password=None)
                )
                await session.commit()

            blocked_delete = await ac.delete(
                f"/api/v1/auth/passkeys/{pk_id}",
                headers=headers,
            )
            assert blocked_delete.status_code == 400
            assert "last passkey" in blocked_delete.json()["detail"].lower()
