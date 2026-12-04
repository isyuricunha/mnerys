"""An installed CLI explains an empty saved-history page after a Web edit."""

import json

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


def test_installed_history_recovers_from_an_offset_after_web_removes_message(live_env, tmp_path):
    account = {"username": "fixture-history-reader", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "History fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
        registered = web.post("/api/model-endpoints", data={
            "name": "Inert history fixture", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "container_local": "true", "skip_probe": "true",
            "shared": "false", "pinned_models": '["fixture-history-model"]',
        })
        assert registered.status_code == 200
        made = web.post("/api/v1/sessions", json={
            "name": "Garden history", "endpoint_id": registered.json()["id"],
            "model": "fixture-history-model",
        })
        assert made.status_code == 201
        session_id = made.json()["id"]
        show = ("sessions", "show", session_id, "--limit", "1")
        empty = cli(*show)
        for content in ("Choose a site.", "Water the garden.", "Remove this draft."):
            response = web.post(f"/api/session/{session_id}/message", json={
                "role": "user", "content": content,
            })
            assert response.status_code == 200
        prior = cli(*show, "--offset", "2")
        assert "user: Remove this draft." in prior
        history = web.get(f"/api/history/{session_id}").json()["history"]
        assert history[-1]["content"] == "Remove this draft."
        deleted = web.post(f"/api/session/{session_id}/delete-messages", json={
            "msg_ids": [history[-1]["metadata"]["_db_id"]],
        })
        assert deleted.status_code == 200 and deleted.json()["deleted"] == 1

        stale = cli(*show, "--offset", "2")
        assert "No visible messages on this page." in stale
        assert "Latest available page: use --offset 1." in stale
        assert "Remove this draft." not in stale
        assert "Water the garden." not in stale
        machine = json.loads(cli(*show, "--offset", "2", "--json"))
        assert machine["session"]["id"] == session_id
        assert machine["offset"] == machine["total"] == 2
        assert machine["history"] == [] and machine["has_more_before"] and not machine["has_more_after"]
        assert "user: Water the garden." in cli(*show, "--offset", "1")
        assert web.get(f"/api/v1/sessions/{session_id}/turns").json()["turns"] == []
        assert "No saved messages." in empty
