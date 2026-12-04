"""An installed TUI must reopen only the active named account's local state."""

from contextlib import closing
import json
import os
import sqlite3
import subprocess

import httpx

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import _profile_env, live_env
from tests.test_mnerys_tui_packaged_live import install_tui_wheel


_PILOT = """
import asyncio
import json
import os
from pathlib import Path
import sys

import mnerys_cli
from mnerys_cli import cli, tui
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput, ChatScreen
from mnerys_cli.tui.widgets import UserMessage
from textual.widgets import Select

assert Path(mnerys_cli.__file__).is_relative_to(Path(sys.prefix))
accounts = json.loads(os.environ["MNERYS_FIXTURE_ACCOUNTS"])


async def inspect(endpoint, token, profile):
    session_id, own, foreign, effort = accounts[profile]
    async with AsyncGatewayClient(endpoint, token) as client:
        requests = []

        async def expect_read(request):
            requests.append(request.method)
            assert request.method == "GET", (request.method, request.url.path)
            assert request.url.port == int(endpoint.rsplit(":", 1)[1])

        client._client.event_hooks["request"].append(expect_read)
        app = MnerysTui(client, endpoint, profile=profile)
        async with app.run_test(size=(84, 24)):
            async with asyncio.timeout(8):
                while True:
                    screen = app.screen
                    if isinstance(screen, ChatScreen):
                        rows = [str(row.render()) for row in screen.query(UserMessage)]
                        selector = screen.query_one("#reasoning-choice", Select)
                        if rows and not selector.disabled:
                            break
                    await asyncio.sleep(0.02)
            assert screen.session_id == session_id
            assert selector.value == effort
            assert rows == [own]
            assert foreign not in rows
            composer = screen.query_one(ChatInput)
            assert composer.text == ""
            composer.load_text("never submitted " + profile)
            assert composer.text == "never submitted " + profile
        assert requests and set(requests) == {"GET"}


def pilot(endpoint, token, *, profile=None):
    assert endpoint == os.environ["MNERYS_FIXTURE_ENDPOINT"]
    asyncio.run(inspect(endpoint, token, profile))
    return 0


# Keep real CLI parsing, credential/profile selection and TUI widgets. Replace
# only the interactive launcher so Textual can run its native headless pilot.
tui.run_tui = pilot
for name in ("alice-fixture", "bob-fixture", "alice-fixture"):
    assert cli.main(["tui", "--profile", name]) == 0
"""


def test_installed_tui_switches_named_owners_on_the_same_native_gateway(live_env, tmp_path):
    entry = live_env["entry"]
    install = tmp_path / "wheel-install"
    install.mkdir()
    python = install_tui_wheel(live_env, install)
    instance = tmp_path / "service"
    alice = {"username": "terminal-fixture-alice", "password": new_fixture_password()}
    bob = {"username": "terminal-fixture-bob", "password": new_fixture_password()}

    def seed(web, cli, profile, endpoint, provider_id, message, effort):
        credential = web.post("/api/tokens", data={"name": "Isolated fixture", "profile": "chat"})
        assert credential.status_code == 200
        cli("connect", "--profile", profile, "--endpoint", endpoint, "--token-stdin", "--verify",
            secret=credential.json()["token"])
        saved = web.post("/api/v1/sessions", json={
            "name": profile, "endpoint_id": provider_id, "model": "fixture-identity",
        })
        assert saved.status_code == 201
        sid = saved.json()["session_id"]
        assert web.put("/api/v1/reasoning", json={"effort": effort}).status_code == 200
        with closing(sqlite3.connect(instance / "native" / "app.db", timeout=10)) as db:
            db.execute(
                "INSERT INTO chat_messages (id, session_id, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
                (profile, sid, "user", message, "2026-02-03 10:00:00"),
            )
            db.commit()
        return sid

    with _native_app(entry, instance) as (web, cli, endpoint), httpx.Client(
        base_url=endpoint, trust_env=False, timeout=5,
        headers={"Origin": endpoint, "Sec-Fetch-Site": "same-origin"},
    ) as other:
        assert web.post("/api/auth/setup", json=alice).status_code == 200
        assert web.post("/api/auth/login", json=alice).status_code == 200
        assert web.post("/api/auth/users", json=bob | {"is_admin": True}).status_code == 200
        assert other.post("/api/auth/login", json=bob).status_code == 200
        provider = web.post("/api/model-endpoints", data={
            "name": "Inert fixture", "base_url": "http://127.0.0.1:9/v1", "endpoint_kind": "local",
            "skip_probe": "true", "container_local": "true", "shared": "true",
            "pinned_models": '["fixture-identity"]',
        })
        assert provider.status_code == 200
        provider_id = provider.json()["id"]
        sid_a = seed(web, cli, "alice-fixture", endpoint, provider_id, "Alice saved fixture text", "high")
        sid_b = seed(other, cli, "bob-fixture", endpoint, provider_id, "Bob saved fixture text", "low")
        paths = [f"/api/v1/sessions/{sid}" for sid in (sid_a, sid_b)]
        before = [browser.get(path).json() for browser, path in zip((web, other), paths)]
        env = {
            **_profile_env(instance), "PATH": os.environ.get("PATH", os.defpath),
            "MNERYS_FIXTURE_ENDPOINT": endpoint,
            "MNERYS_FIXTURE_ACCOUNTS": json.dumps({
                "alice-fixture": [sid_a, "Alice saved fixture text", "Bob saved fixture text", "high"],
                "bob-fixture": [sid_b, "Bob saved fixture text", "Alice saved fixture text", "low"],
            }),
        }
        run = subprocess.run([str(python), "-I", "-c", _PILOT], cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=35)
        assert run.returncode == 0, run.stdout + run.stderr
        assert [browser.get(path).json() for browser, path in zip((web, other), paths)] == before
        assert other.get(paths[0]).status_code == 404
        assert web.get(paths[1]).status_code == 404
