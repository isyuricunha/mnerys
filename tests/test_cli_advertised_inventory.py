"""Terminal consumers distinguish absent inventory from confirmed empty inventory."""

import json

import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.client import GatewayClient
from mnerys_cli.errors import MnerysCliError

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


@pytest.mark.parametrize("catalog, payload, unavailable, expected", (
    ("agents", {}, True, None),
    ("agents", {"agents": None}, True, None),
    ("agents", {"agents": [{"name": "not an ID"}]}, True, None),
    ("agents", {"agents": [{"id": "chat", "modes": "agent"}]}, True, None),
    ("agents", {"agents": []}, False, []),
    ("agents", {"agents": [{"id": "chat"}]}, False, [{"id": "chat"}]),
    ("agents", {"agents": [{"id": "chat", "modes": ["chat", "agent"], "unrelated": "ignored"}]},
     False, [{"id": "chat", "modes": ["chat", "agent"]}]),
    ("tools", {}, True, None),
    ("tools", {"tools": [" "]}, True, None),
    ("tools", {"tools": [{"name": "manage_notes"}]}, True, None),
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
