from __future__ import annotations

import socket
import threading
import time
from collections.abc import AsyncGenerator, Generator
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.main import create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "test_home_assist.db"
    return Settings(
        app_name="Home Assist Test Hub",
        database_url=f"sqlite+aiosqlite:///{db_file}",
        jwt_secret="test-jwt-secret-key-at-least-32-bytes-long",
        seed_mock_devices=True,
        hue_ble_enabled=False,
        samsung_tv_enabled=False,
        alexa_client_id="test-alexa-client",
        alexa_client_secret="test-alexa-secret",
    )


@pytest.fixture
async def client(test_settings: Settings) -> AsyncGenerator[httpx.AsyncClient, None]:
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield ac


@pytest.fixture
def live_server_url(test_settings: Settings) -> Generator[str, None, None]:
    """Starts a real Uvicorn server on an ephemeral port for true HTTP + WebSocket + Lambda E2E tests."""
    port = _find_free_port()
    app = create_app(test_settings)
    config = uvicorn.Config(app=app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=0.5)
            if resp.status_code == 200:
                break
        except Exception:
            time.sleep(0.05)
    else:
        server.should_exit = True
        raise RuntimeError("Live test server failed to start within 10 seconds.")

    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
