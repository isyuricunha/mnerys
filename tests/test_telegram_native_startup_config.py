"""Native Gateway restart checks for opt-in Telegram deployment configuration."""

from contextlib import contextmanager
import json
import os
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mnerys_cli_live_gateway import REPO, _free_port, _profile_env
from tests.test_telegram_cross_client import BOT_ID, _loopback_services, _until


def test_native_telegram_readiness_follows_operator_configuration_across_restarts(tmp_path):
    data = tmp_path / "native-data"
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    credential = f"{BOT_ID}:{uuid4().hex}"
    webhook = "https://webhook.example.invalid/fixture-private-path"
    settings = {
        "PATH": os.environ.get("PATH", os.defpath), **_profile_env(tmp_path),
        "PYTHONPATH": str(REPO), "PYTHON_DOTENV_DISABLED": "1",
        "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "SECURE_COOKIES": "false",
        "DATABASE_URL": f"sqlite:///{data / 'app.db'}", "ODYSSEUS_DATA_DIR": str(data),
        "ODYSSEUS_INPROCESS_TASKS": "0", "ODYSSEUS_DISABLE_MCP": "1", "ODYSSEUS_STARTUP_WARMUPS": "0",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9", "CHROMADB_CONNECT_TIMEOUT": "0.01",
        "MNERYS_TELEGRAM_BOT_TOKEN": credential,
    }
    log = tmp_path / "startup.log"
    headers = {"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}
    account = {"username": "telegram-operator-fixture", "password": new_fixture_password()}

    with httpx.Client(base_url=endpoint, headers=headers, trust_env=False, timeout=8) as web:

        @contextmanager
        def start(fixture_port, *, enabled, concurrency="1"):
            with log.open("ab") as output:
                p = subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", "tests.telegram_cross_client_native_fixture:app",
                     "--host", "127.0.0.1", "--port", str(port), "--workers", "1", "--log-level", "warning"],
                    env={
                        **settings, "MNERYS_CROSS_CLIENT_FIXTURE_PORT": str(fixture_port),
                        "MNERYS_TELEGRAM_ENABLED": enabled, "WEB_CONCURRENCY": concurrency,
                    },
                    cwd=tmp_path, stdout=output, stderr=subprocess.STDOUT,
                )
            try:
                def healthy():
                    assert p.poll() is None, "Gateway exited during startup"
                    try:
                        return web.get("/api/health", timeout=0.5).status_code == 200
                    except httpx.TransportError:
                        return False
                _until(healthy, "native startup", seconds=30)
                yield
            finally:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=4)
                    pytest.fail("Disposable Gateway ignored shutdown")

        def inventory():
            return web.get("/api/v1/telegram/links", params={"session_id": sid})

        with _loopback_services(webhook_url=webhook) as (service_port, stopped):
            with start(service_port, enabled="0"):
                assert web.post("/api/auth/setup", json=account).status_code == 200
                assert web.post("/api/auth/login", json=account).status_code == 200
                registered = web.post("/api/model-endpoints", data={
                    "name": "Synthetic operator setup", "base_url": f"http://127.0.0.1:{service_port}/v1",
                    "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
                    "shared": "false", "pinned_models": json.dumps(["native-text-fixture"]),
                })
                assert registered.status_code == 200
                session = web.post("/api/session", data={
                    "name": "Operator setup", "endpoint_id": registered.json()["id"],
                    "model": "native-text-fixture", "rag": "false", "skip_validation": "true",
                })
                assert session.status_code == 200
                sid = session.json()["id"]
                assert inventory().status_code == 503
            assert stopped.bot_requests() == []

            with start(service_port, enabled="1", concurrency="2"):
                assert inventory().status_code == 503
            assert stopped.bot_requests() == []

            with start(service_port, enabled="1"):
                _until(lambda: len(stopped.bot_requests()) >= 2, "read-only Bot API preflight")
                assert inventory().status_code == 503
            assert stopped.bot_requests() == ["getMe", "getWebhookInfo"]
            assert stopped.snapshot() == ([], [], [])

        # Switching the fixture's advertised mode represents an operator choosing
        # a correctly configured dedicated bot. The app never changes that mode.
        with _loopback_services() as (service_port, polling):
            with start(service_port, enabled="1"):
                def ready():
                    result = inventory()
                    return result if result.status_code == 200 else None

                result = _until(ready, "owner's verified Telegram inventory")
                assert result.headers["cache-control"] == "no-store"
                assert result.json()["links"] == []
                assert result.json()["notes_reviews_enabled"] is False
                _until(lambda: "getUpdates" in polling.bot_requests(), "verified idle polling")

            calls = polling.bot_requests()
            assert calls[:3] == ["getMe", "getWebhookInfo", "getUpdates"]
            assert set(calls[2:]) == {"getUpdates"}
            assert polling.snapshot()[0] == polling.snapshot()[2] == []
            with start(service_port, enabled="0"):
                assert inventory().status_code == 503
            assert polling.bot_requests() == calls

    assert credential not in log.read_text() and webhook not in log.read_text()
