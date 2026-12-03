"""Local M5.5 acceptance through real app authentication and an installed CLI."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
import os
import socket
import subprocess
import sys
from threading import Event, Thread
import time

import httpx
from mcp import types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
import uvicorn

from tests.helpers.accounts import new_fixture_password
from tests.test_mnerys_cli_live_gateway import REPO, _free_port, _profile_env, live_env


@contextmanager
def _catalog_fixture():
    class CatalogServer(Server):
        def create_initialization_options(self, notification_options=None, experimental_capabilities=None):
            return super().create_initialization_options(
                notification_options or NotificationOptions(tools_changed=True),
                experimental_capabilities,
            )

    fixture = CatalogServer("inert-catalog-fixture")
    # Metadata only: no call_tool handler, provider, credentials or side effects.
    catalog = ["fixture_version"]
    sessions = []
    event_loops = []
    refresh_started = Event()
    allow_refresh = asyncio.Event()

    @fixture.list_tools()
    async def list_tools():
        session = fixture.request_context.session
        if session not in sessions:
            sessions.append(session)
        if "fixture_health" in catalog and not allow_refresh.is_set():
            refresh_started.set()
            await asyncio.wait_for(allow_refresh.wait(), timeout=8)
        return [types.Tool(
            name=name, description="Inert fixture metadata",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ) for name in catalog]

    transport = StreamableHTTPSessionManager(app=fixture, json_response=True)

    @asynccontextmanager
    async def lifespan(_app):
        async with transport.run():
            event_loops.append(asyncio.get_running_loop())
            yield

    class CatalogEndpoint:
        async def __call__(self, scope, receive, send):
            await transport.handle_request(scope, receive, send)

    app = Starlette(routes=[Mount("/mcp", app=CatalogEndpoint())], lifespan=lifespan)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    endpoint = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()

    async def notify():
        assert len(sessions) == 1
        catalog.append("fixture_health")
        await asyncio.wait_for(sessions[0].send_tool_list_changed(), timeout=3)

    try:
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        def signal_change():
            asyncio.run_coroutine_threadsafe(notify(), event_loops[0]).result(5)
            assert refresh_started.wait(5), "The existing MCP connection did not request refreshed metadata"

        def release_refresh():
            event_loops[0].call_soon_threadsafe(allow_refresh.set)

        yield endpoint, sessions, signal_change, release_refresh
    finally:
        server.should_exit = True
        thread.join(timeout=8)
        listener.close()
        assert not thread.is_alive()


@contextmanager
def _native_app(entry, tmp_path, *, source_root=REPO, data_dir=None):
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    tmp_path.mkdir(parents=True, exist_ok=True)
    data = data_dir if data_dir is not None else tmp_path / "native"
    guard = tmp_path / "loopback-only"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text("""
import socket

def loopback_only(host):
    if host not in (None, "localhost", "127.0.0.1", "::1"):
        raise OSError("Only loopback is permitted in this fixture")

resolve = socket.getaddrinfo
def resolve_local(host, *args, **kwargs):
    loopback_only(host)
    return resolve(host, *args, **kwargs)
socket.getaddrinfo = resolve_local

def restrict(connect):
    def connect_local(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            loopback_only(address[0])
        return connect(sock, address)
    return connect_local

socket.socket.connect = restrict(socket.socket.connect)
socket.socket.connect_ex = restrict(socket.socket.connect_ex)
""", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", os.defpath), **_profile_env(tmp_path),
        "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "SECURE_COOKIES": "false",
        "MNERYS_APP_DIR": str(source_root), "MNERYS_APP_PYTHON": sys.executable,
        "PYTHONPATH": os.pathsep.join((str(guard), str(source_root))), "DATABASE_URL": f"sqlite:///{data / 'app.db'}",
        "ODYSSEUS_DATA_DIR": str(data), "ODYSSEUS_DISABLE_MCP": "1",
        "ODYSSEUS_INPROCESS_TASKS": "0", "ODYSSEUS_STARTUP_WARMUPS": "0",
        "ODYSSEUS_TOOL_INDEX_PREWARM": "0", "PYTHON_DOTENV_DISABLED": "1",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "CHROMADB_HOST": "127.0.0.1", "CHROMADB_PORT": "9", "CHROMADB_CONNECT_TIMEOUT": "0.01",
    }

    with (tmp_path / "app.log").open("w", encoding="utf-8") as log:
        app = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
            env=env, cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT,
        )
    try:
        with httpx.Client(base_url=endpoint, headers={"Origin": endpoint, "Sec-Fetch-Site": "same-origin"},
                          trust_env=False, timeout=10) as browser:
            deadline = time.monotonic() + 35
            while app.poll() is None and time.monotonic() < deadline:
                try:
                    if browser.get("/api/health", timeout=0.5).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.1)
            else:
                pytest.fail("Isolated Mnerys native application did not start")

            def cli(*args, secret=None):
                result = subprocess.run([entry, *args], cwd=tmp_path, env=env, timeout=20,
                                        input=secret + "\n" if secret else None, capture_output=True, text=True)
                if secret:
                    assert secret not in result.stdout + result.stderr
                assert result.returncode == 0, f"Installed CLI failed for {args[:2]}"
                return result.stdout

            yield browser, cli, endpoint
    finally:
        if app.poll() is None:
            app.terminate()
            try:
                app.wait(timeout=10)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait(timeout=4)


def test_native_admin_mcp_hot_reload_preserves_web_and_installed_cli_session(live_env, tmp_path):
    admin = {"username": "fixture-mcp-owner", "password": new_fixture_password()}
    origin = "/api/mcp/servers"
    with _catalog_fixture() as fixture, _native_app(live_env["entry"], tmp_path) as live:
        fixture_url, connections, notify, release_refresh = fixture
        browser, cli, endpoint = live
        assert browser.post("/api/auth/setup", json=admin).status_code == 200
        assert browser.post("/api/auth/login", json=admin).status_code == 200
        issued = browser.post("/api/tokens", data={"name": "fixture CLI", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        token = issued.json()["token"]
        assert "verified" in cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
        assert browser.get(origin).json() == []
        with httpx.Client(base_url=endpoint, headers={"Authorization": f"Bearer {token}"},
                          trust_env=False, timeout=5) as delegated:
            assert delegated.get(origin).status_code in (401, 403)

        model = browser.post("/api/model-endpoints", data={
            "name": "Inert route", "base_url": f"{fixture_url}/unused", "endpoint_kind": "local",
            "skip_probe": "true", "container_local": "true", "shared": "false",
            "pinned_models": '["fixture-model"]',
        })
        assert model.status_code == 200
        session = browser.post("/api/v1/sessions", json={
            "name": "Exact persisted conversation", "endpoint_id": model.json()["id"], "model": "fixture-model",
        })
        assert session.status_code == 201
        session_id = session.json()["session_id"]
        settings = f"/api/v1/sessions/{session_id}/settings"
        original = browser.get(settings).json()

        def verify_conversation(expected):
            assert (saved := browser.get(settings)).status_code == 200
            assert saved.json() == expected
            assert json.loads(cli("sessions", "settings", session_id, "--json")) == expected

        verify_conversation(original)
        configured = browser.post(origin, data={
            "name": "Inert MCP", "transport": "http", "url": f"{fixture_url}/mcp/",
        })
        assert configured.status_code == 200 and configured.json()["connected"] is True
        identifier = configured.json()["id"]
        target = f"{origin}/{identifier}"
        assert {row["name"] for row in browser.get(f"{target}/tools").json()} == {"fixture_version"}
        assert len(connections) == 1
        assert browser.patch(f"{target}/tools", json={"disabled": ["fixture_version"]}).status_code == 200
        try:
            notify()
            assert browser.get(f"{target}/tools").json() == []
            server = browser.get(origin).json()[0]
            assert server["catalog_status"] == "refreshing" and server["tool_count"] == 0
        finally:
            release_refresh()
        deadline = time.monotonic() + 6
        while True:
            response = browser.get(f"{target}/tools")
            assert response.status_code == 200
            state = {row["name"]: row["is_disabled"] for row in response.json()}
            if state == {"fixture_version": True, "fixture_health": False}:
                break
            assert time.monotonic() < deadline, f"Catalog did not update: {state}"
            time.sleep(0.04)
        assert len(connections) == 1
        verify_conversation(original)

        changed = browser.patch(f"/api/v1/sessions/{session_id}", json={
            "name": "Edited while the new catalog is active",
            "expected_revision": original["revision"],
        })
        assert changed.status_code == 200
        current = browser.get(settings).json()
        assert current == {**original, "name": "Edited while the new catalog is active",
                           "revision": original["revision"] + 1}
        verify_conversation(current)

        disabled = browser.patch(target, data={"is_enabled": "false"})
        assert disabled.status_code == 200 and disabled.json()["is_enabled"] is False
        assert browser.get("/api/mcp/tools").json() == []
        verify_conversation(current)
        enabled = browser.patch(target, data={"is_enabled": "true"})
        assert enabled.status_code == 200 and enabled.json()["is_enabled"] is True
        assert {row["name"]: row["is_disabled"] for row in browser.get(f"{target}/tools").json()} == state
        assert len(connections) == 2  # Only explicit re-enable reconnects.
        verify_conversation(current)
        assert browser.delete(target).status_code == 200
        assert browser.get(origin).json() == []
        verify_conversation(current)
