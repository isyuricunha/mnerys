"""Terminal consumers distinguish absent inventory from confirmed empty inventory."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.client import GatewayClient
from mnerys_cli.errors import MnerysCliError

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import _cli, live_env


@pytest.mark.parametrize("catalog, payload, unavailable, expected", (
    ("agents", {}, True, None),
    ("agents", {"agents": None}, True, None),
    ("agents", {"agents": [{"name": "not an ID"}]}, True, None),
    ("agents", {"agents": [{"id": "chat", "modes": "agent"}]}, True, None),
    ("agents", {"agents": [{"id": "chat "}]}, True, None),
    ("agents", {"agents": [{"id": "chat", "modes": ["agent", "agent"]}]}, True, None),
    ("agents", {"agents": [{"id": "chat", "modes": ["agent "]}]}, True, None),
    ("agents", {"agents": [{"id": "chat", "modes": ["agent"]}, {"id": "chat", "modes": ["chat"]}]},
     True, None),
    ("agents", {"agents": []}, False, []),
    ("agents", {"agents": [{"id": "chat"}]}, False, [{"id": "chat"}]),
    ("agents", {"agents": [{"id": "chat", "modes": ["chat", "agent"], "unrelated": "ignored"}]},
     False, [{"id": "chat", "modes": ["chat", "agent"]}]),
    ("tools", {}, True, None),
    ("tools", {"tools": [" "]}, True, None),
    ("tools", {"tools": [""]}, True, None),
    ("tools", {"tools": [{"name": "manage_notes"}]}, True, None),
    ("tools", {"tools": ["manage_notes", "manage_notes"]}, True, None),
    ("tools", {"tools": [" manage_notes"]}, True, None),
    ("tools", {"tools": []}, False, []),
    ("tools", {"tools": ["manage_notes"]}, False, ["manage_notes"]),
))
async def test_advertised_catalog_is_confirmed_not_assumed(catalog, payload, unavailable, expected):
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=payload)

    def client_config():
        return {"transport": httpx.MockTransport(respond)}

    with GatewayClient("https://fixture.invalid", "fixture", **client_config()) as sync:
        if unavailable:
            with pytest.raises(MnerysCliError, match="did not confirm"):
                getattr(sync, catalog)()
        else:
            assert getattr(sync, catalog)() == expected

    async with AsyncGatewayClient("https://fixture.invalid", "fixture", **client_config()) as terminal:
        if unavailable:
            with pytest.raises(MnerysCliError, match="did not confirm"):
                await getattr(terminal, catalog)()
        else:
            assert await getattr(terminal, catalog)() == expected

    assert calls == [("GET", f"/api/v1/{catalog}")] * 2



def test_installed_discovery_matches_the_native_signed_in_gateway_without_private_profiles(live_env, tmp_path):
    account = {"username": "inventory-owner", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        assert web.put("/api/v1/agent-profiles/private-orchard", json={
            "name": "Private orchard", "make_default": True, "documents": {"SOUL.md": "Fixture-only context"},
        }).status_code == 200
        grant = web.post("/api/tokens", data={"name": "Inventory read", "profile": "chat"})
        assert grant.status_code == 200 and grant.json()["scopes"] == ["chat"]
        token = grant.json()["token"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
        for category in ("agents", "tools"):
            advertised = web.get(f"/api/v1/{category}")
            assert advertised.status_code == 200
            terminal = cli(category, "list", "--json")
            assert json.loads(terminal) == advertised.json()[category]
            assert not any(private in terminal for private in ("Private orchard", "private-orchard", "Fixture-only context"))
        human = cli("agents", "list")
        assert "chat  [modes: chat, agent]" in human
        with httpx.Client(base_url=endpoint, trust_env=False, timeout=5) as paired:
            assert paired.get("/api/v1/agent-profiles", headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_installed_inventory_rejects_ambiguous_identifiers_without_partial_stdout(live_env):
    inventories = {
        "/api/v1/tools": {"tools": ["manage_notes", "manage_notes"]},
        "/api/v1/agents": {"agents": [{"id": "chat", "modes": ["agent"]},
                                     {"id": "chat", "modes": ["chat"]}]},
    }
    calls = []
    witness = new_fixture_password()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            authenticated = self.headers.get("Authorization") == f"Bearer {witness}"
            calls.append((self.command, self.path, authenticated))
            catalog = inventories.get(self.path)
            status = 401 if not authenticated else 404 if catalog is None else 200
            body = json.dumps(catalog if status == 200 else {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for category in ("tools", "agents"):
                result = _cli(live_env, category, "list", "--json", token=witness,
                              env={"MNERYS_ENDPOINT": endpoint}, check=False)
                assert (result.returncode, result.stdout) == (1, "")
                assert f"Gateway did not confirm advertised {category}" in result.stderr
            inventories["/api/v1/tools"] = {"tools": ["manage_notes", "[b]literal[/b]"]}
            inventories["/api/v1/agents"] = {"agents": []}
            for category in ("tools", "agents"):
                result = _cli(live_env, category, "list", "--json", token=witness,
                              env={"MNERYS_ENDPOINT": endpoint})
                assert json.loads(result.stdout) == inventories[f"/api/v1/{category}"][category]
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert calls == [
        ("GET", "/api/v1/tools", True), ("GET", "/api/v1/agents", True),
        ("GET", "/api/v1/tools", True), ("GET", "/api/v1/agents", True),
    ]
