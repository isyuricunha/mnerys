"""Web skill revision recovery preserves the installed client's session and scope."""

import json

import httpx

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


def test_native_skill_restore_is_owner_only_and_preserves_installed_cli_session(live_env, tmp_path):
    alice = {"username": "skill-fixture-owner", "password": new_fixture_password()}
    bob = {"username": "skill-fixture-other", "password": new_fixture_password()}
    data = tmp_path / "data"
    path = "/api/skills/fixture-garden"
    history = f"{path}/revisions"
    entry = live_env["entry"]

    def verify_terminal(cli):
        observed = json.loads(cli("sessions", "settings", session_id, "--json"))
        # Accept both old and new terminal projections: when an archive flag
        # is exposed, it must agree with the authenticated Gateway.
        assert observed.pop("archived", False) is False
        assert observed == terminal_saved

    def verify_cli_skill_boundary(cli, endpoint, credential, revision):
        # The installed discovery command is not the owner's private skill
        # catalog. Probe the exact Web-only reads separately, with the
        # same chat token and no browser cookies.
        assert json.loads(cli("tools", "list", "--json")) == builtin_tools
        with httpx.Client(base_url=endpoint, trust_env=False, timeout=5, headers={
            "Authorization": f"Bearer {credential}",
        }) as delegated:
            for route in (history, f"{history}/{revision}", f"{path}/markdown"):
                response = delegated.get(route)
                assert response.status_code == 404
                assert "fixture-garden" not in response.text
                assert "Describe the" not in response.text

    def attach(cli, endpoint, credential):
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=credential)
        verify_terminal(cli)

    with _native_app(entry, tmp_path / "original", data_dir=data) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=alice).status_code == 200
        assert web.post("/api/auth/login", json=alice).status_code == 200
        assert web.post("/api/auth/users", json=bob).status_code == 200
        credential = web.post("/api/tokens", data={"name": "Fixture CLI", "profile": "chat"})
        assert credential.status_code == 200
        token = credential.json()["token"]
        provider = web.post("/api/model-endpoints", data={
            "name": "Inert fixture", "base_url": "http://127.0.0.1:9/v1", "endpoint_kind": "local",
            "skip_probe": "true", "container_local": "true", "shared": "false",
            "pinned_models": '["fixture-identity"]',
        })
        assert provider.status_code == 200
        session = web.post("/api/v1/sessions", json={
            "name": "Unchanged skill fixture session",
            "endpoint_id": provider.json()["id"], "model": "fixture-identity",
        })
        assert session.status_code == 201
        session_id = session.json()["session_id"]
        settings = f"/api/v1/sessions/{session_id}/settings"
        response = web.get(settings)
        assert response.status_code == 200
        saved = response.json()
        assert saved["archived"] is False
        # The terminal's settings projection does not expose the archive flag.
        terminal_saved = {key: value for key, value in saved.items() if key != "archived"}
        attach(cli, endpoint, token)
        builtin_tools = json.loads(cli("tools", "list", "--json"))
        assert "manage_skills" in builtin_tools
        assert "fixture-garden" not in builtin_tools

        added = web.post("/api/skills/add", json={
            "name": "fixture-garden", "description": "Inert local sample",
            "procedure": ["Describe the old garden"], "version": "1.0.0", "status": "draft",
        })
        assert added.status_code == 200
        assert web.put(path, json={"procedure": ["Describe the revised garden"]}).status_code == 200
        listing = web.get(history)
        assert listing.status_code == 200
        first = listing.json()
        revision = first["revisions"][0]["id"]
        assert web.get(f"{history}/{revision}").status_code == 200
        verify_cli_skill_boundary(cli, endpoint, token, revision)
        restore = f"{history}/{revision}/restore"
        with httpx.Client(base_url=endpoint, trust_env=False, timeout=5, headers={
            "Origin": endpoint, "Sec-Fetch-Site": "same-origin",
        }) as other:
            assert other.post("/api/auth/login", json=bob).status_code == 200
            assert other.get(f"{history}/{revision}").status_code == 404
            assert other.post(restore, json={
                "expected_current_revision": first["current_revision"],
            }).status_code == 404

        assert web.put(path, json={"procedure": ["Describe the newest garden"]}).status_code == 200
        assert web.post(restore, json={
            "expected_current_revision": first["current_revision"],
        }).status_code == 409
        current = web.get(history).json()["current_revision"]
        restored = web.post(restore, json={"expected_current_revision": current})
        assert restored.status_code == 200
        assert restored.json()["status"] == "draft"
        restored_revision = restored.json()["current_revision"]
        assert restored_revision != current
        assert web.get(path).json()["procedure"] == ["Describe the old garden"]
        assert web.get(settings).json() == saved
        verify_terminal(cli)

    with _native_app(entry, tmp_path / "restarted", data_dir=data) as (web, cli, endpoint):
        assert web.post("/api/auth/login", json=alice).status_code == 200
        assert web.get(history).json()["current_revision"] == restored_revision
        skill = web.get(path).json()
        assert skill["status"] == "draft" and skill["procedure"] == ["Describe the old garden"]
        assert all(row["name"] != "fixture-garden" for row in web.get("/api/skills/index").json()["index"])
        assert web.get(settings).json() == saved
        attach(cli, endpoint, token)
        assert web.get(f"{history}/{current}").status_code == 200
        verify_cli_skill_boundary(cli, endpoint, token, current)
