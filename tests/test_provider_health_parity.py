"""Installed CLI and signed-in Web see only the same private observations."""

import json

import httpx
import pytest

from mnerys_cli.client import GatewayClient
from mnerys_cli.errors import MnerysCliError
from tests.smoke.stub_provider import MODEL_PRIMARY, REPLY_MARKER, StubProvider
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


def test_new_health_command_never_accepts_legacy_aggregate():
    old = {"accounts": [{"account_fingerprint": "abababab", "state": "healthy",
                        "cooldown_seconds_remaining": 0}]}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=old))
    with GatewayClient("http://gateway.fixture.invalid", "fixture", transport=transport) as gateway:
        with pytest.raises(MnerysCliError, match="did not confirm private"):
            gateway.provider_observations()


def test_native_provider_observations_follow_the_authenticated_account(live_env, tmp_path):
    alice = {"username": "health-fixture-owner", "password": "Health-Fixture-Only-39!"}
    bob = {"username": "health-fixture-other", "password": "Health-Other-Only-39!"}
    with StubProvider() as provider, _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=alice).status_code == 200
        assert web.post("/api/auth/login", json=alice).status_code == 200
        assert web.post("/api/auth/users", json=bob).status_code == 200
        token = web.post("/api/tokens", data={"name": "Health fixture", "profile": "chat"})
        assert token.status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token.json()["token"])
        assert json.loads(cli("models", "health", "--json")) == {
            "scope": "account_observations", "accounts": [],
        }
        registered = web.post("/api/model-endpoints", data={
            "name": "Private health fixture", "base_url": provider.base_url,
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": json.dumps([MODEL_PRIMARY]),
        })
        assert registered.status_code == 200
        created = web.post("/api/v1/sessions", json={
            "name": "Private health fixture", "endpoint_id": registered.json()["id"], "model": MODEL_PRIMARY,
        })
        assert created.status_code == 201
        prompt = "Say hello to the health fixture garden."
        assert REPLY_MARKER in cli("chat", "--session", created.json()["id"], prompt)
        called = provider.recorder.prompts()
        assert prompt in called

        cli_view = json.loads(cli("models", "health", "--json"))
        response = web.get("/api/v1/provider-accounts")
        assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
        web_view = response.json()
        assert cli_view["scope"] == web_view["scope"] == "account_observations"
        assert len(cli_view["accounts"]) == len(web_view["accounts"]) == 1
        item = cli_view["accounts"][0]
        assert item["state"] == "healthy"
        assert item == {key: web_view["accounts"][0][key] for key in item}
        assert provider.base_url not in response.text

        with httpx.Client(base_url=endpoint, trust_env=False, timeout=5,
                          headers={"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}) as other:
            assert other.post("/api/auth/login", json=bob).status_code == 200
            assert other.get("/api/v1/provider-accounts").json()["accounts"] == []
        assert provider.recorder.prompts() == called
