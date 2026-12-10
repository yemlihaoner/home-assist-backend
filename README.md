# Home Assist Backend

Self-hosted Python (FastAPI) smart home hub powering **Home Assist Mobile** and **Amazon Alexa Smart Home Skill v3**.

## Features

- **Authentication & Native Passkeys (WebAuthn / FIDO2):** Email/password JWT auth (`scrypt` + access/refresh tokens) plus full W3C WebAuthn Passkey registration, login, sign-count clone detection, lockout protection, and `/.well-known/assetlinks.json` / `/.well-known/apple-app-site-association` endpoints.
- **Pluggable Device Adapters:**
  - **Philips Hue BLE (`hue_ble`):** Live Bluetooth Low Energy discovery (`0xFE0F` / Signify) and GATT control for power, brightness, mired color temperature, and CIE XY color via `bleak`.
  - **Samsung Smart TV (`samsung_tv`):** LAN SSDP discovery, `http://<ip>:8001/api/v2/` info & installed-app probing, Wake-on-LAN (102-byte magic packet), Tizen REST + WebSocket (`wss://:8002`) app launching & remote keys, and encrypted token persistence.
  - **Mock Adapter (`mock`):** Deterministic virtual Hue lights and Samsung TV for local demos and automated E2E tests.
- **Real-time Sync & Scenes:** Authenticated REST API (`/api/v1/*`), WebSocket event bus (`/ws/v1/events`), and multi-device scenes.
- **Alexa Smart Home v3 Bridge:** OAuth 2.0 server endpoints + zero-dependency AWS Lambda proxy in [`alexa_lambda/`](alexa_lambda/).

---

## Tested Toolchain & Versions

| Tool / Runtime | Verified Version | Requirement |
|---|---|---|
| Python | `3.11.9` | `>= 3.11` |
| FastAPI | `0.115+` | `>= 0.115.0, < 1.0.0` |
| SQLAlchemy (async) | `2.0+` | `>= 2.0.35, < 3.0.0` |
| `webauthn` (Duo Labs) | `2.8.0` | `>= 2.5.0, < 3.0.0` |
| `bleak` (BLE) | `2.1.1` | `>= 0.22.0, < 3.0.0` |
| `websockets` | `13+` | `>= 13.0, < 16.0` |
| Ruff (linter/formatter) | `0.17.7` | `>= 0.8.0, < 1.0.0` |
| Pytest | `8.4.2` | `>= 8.3.0, < 9.0.0` |
| Docker | `29.10.1` | `>= 24.0` |
| Docker Compose | `v5.8.1` | `>= 2.20` |

---

## Configuration

Copy the sample config file to `.env` (gitignored) before running:

```bash
cp .env.example .env
```

Key settings in `.env`:

| Variable | Default | Purpose |
|---|---|---|
| `HOME_ASSIST_ENVIRONMENT` | `development` | Set to `production` to fail-fast at startup if default/weak secrets are still configured. |
| `HOME_ASSIST_JWT_SECRET` | dev fallback | **Required in production.** Random 32+ byte secret for JWT signing. |
| `HOME_ASSIST_ENCRYPTION_KEY` | derived | Optional Fernet key for encrypting stored TV/integration tokens. |
| `HOME_ASSIST_SEED_MOCK_DEVICES` | `true` | Seed virtual Hue/TV devices for demos (`false` in production). |
| `HOME_ASSIST_WEBAUTHN_RP_ID` | `localhost` | Your HTTPS domain (e.g. `hub.example.com`) for native Passkeys. |
| `HOME_ASSIST_ANDROID_SHA256_CERT_FINGERPRINTS` | `[]` | JSON list of Android signing SHA-256 fingerprints (`keytool -list -v`). |
| `HOME_ASSIST_APPLE_APP_IDS` | `[]` | JSON list of Apple App IDs (`TEAMID.bundle.id`) for iOS Passkeys. |
| `HOME_ASSIST_HUE_BLE_ENABLED` | `false` | Enable host Bluetooth Hue BLE adapter (local macOS / Linux host). |
| `HOME_ASSIST_SAMSUNG_TV_ENABLED` | `true` | Enable Samsung TV LAN WS + Wake-on-LAN adapter. |
| `HOME_ASSIST_SAMSUNG_TV_HOSTS` | `[]` | Optional JSON list of static TV LAN IPs (e.g. `["192.168.1.42"]`). |
| `CLOUDFLARE_TUNNEL_TOKEN` | empty | Token for optional `cloudflared` HTTPS tunnel profile. |

---

## Deployment

### Option 1: Docker Compose (Recommended)

```bash
cp .env.example .env
# Edit .env and set a strong HOME_ASSIST_JWT_SECRET
docker compose up -d --build
```

Verify health & open interactive Swagger UI:

```bash
curl http://127.0.0.1:8000/health
# Swagger docs: http://127.0.0.1:8000/docs
```

### Option 2: HTTPS Tunnel for Remote Access, Passkeys & Alexa

To expose your local hub securely over HTTPS without port-forwarding (required for Amazon Alexa account linking and production Android/iOS Passkeys):

1. Create a Cloudflare Tunnel pointing to `http://home-assist-hub:8000`.
2. Set `CLOUDFLARE_TUNNEL_TOKEN`, `HOME_ASSIST_WEBAUTHN_RP_ID`, and `HOME_ASSIST_ANDROID_SHA256_CERT_FINGERPRINTS` in `.env`.
3. Start with the `tunnel` profile:

```bash
docker compose --profile tunnel up -d --build
```

### Option 3: Local Python (macOS / Linux Host Bluetooth BLE)

Docker Desktop on macOS cannot pass host Bluetooth hardware into Linux containers. To run hub-side Hue BLE on macOS (or bare-metal Raspberry Pi):

```bash
python3.11 -m venv .venv
source .venv/bin/activate
# Hash-verified install (protects against upstream package tampering)
pip install --require-hashes --no-deps -r requirements-dev.lock
pip install --no-deps --no-build-isolation -e .
cp .env.example .env
HOME_ASSIST_HUE_BLE_ENABLED=true uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> **Supply-Chain Security:** Both `Dockerfile` (`python:3.11-slim@sha256:...` + `pip install --require-hashes`) and GitHub Actions CI enforce SHA-256 hash verification via `requirements.lock` and `requirements-dev.lock`. Regenerate lockfiles after editing `pyproject.toml` with `./scripts/update_locks.sh`.

### Option 4: Amazon Alexa Smart Home Skill Lambda

See [`alexa_lambda/README.md`](alexa_lambda/README.md) for deploying the zero-dependency AWS Lambda proxy connected to your hub's `/api/v1/alexa/directives` and `/api/v1/oauth/*` endpoints.

---

## Development, Linting & Git Hooks

Install the versioned Git hooks once after cloning:

```bash
./scripts/install_hooks.sh
```

- **`pre-commit`:** Blocks accidental commits of `.env` / `*.db` / private keys and runs `ruff check` + `ruff format --check` on staged Python files.
- **`pre-push`:** Runs `ruff check .`, `ruff format --check .`, and the full `pytest -v` test suite before allowing a push.

Manual commands:

```bash
# Lint & format
.venv/bin/ruff check .
.venv/bin/ruff format --check .

# Run full test suite (unit, WebAuthn crypto, Hue BLE, Samsung TV, WebSocket & Alexa E2E)
.venv/bin/pytest -v

# Re-export OpenAPI schema contract (shared with home-assist-mobile)
.venv/bin/python scripts/export_openapi.py
```
