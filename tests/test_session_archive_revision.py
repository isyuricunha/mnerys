"""Archive transitions invalidate exact reviews without granting new client authority."""

import json

import httpx

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


def test_native_web_archive_roundtrip_rejects_a_stale_cli_review(live_env, tmp_path):
    account = {"username": "archive-revision-fixture", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "revision fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        token = issued.json()["token"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
        route = web.post("/api/model-endpoints", data={
            "name": "Synthetic route", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert route.status_code == 200
        created = web.post("/api/v1/sessions", json={
            "name": "Before the archive transition", "endpoint_id": route.json()["id"], "model": "fixture-model",
        })
        assert created.status_code == 201
        sid = created.json()["id"]
        settings_path = f"/api/v1/sessions/{sid}/settings"

        def check_settings(expected_archived):
            response = web.get(settings_path)
            assert response.status_code == 200
            settings = json.loads(cli("sessions", "settings", sid, "--json"))
            assert settings == response.json()
            assert settings["archived"] is expected_archived
            return settings

        original = check_settings(False)
        for _ in range(2):
            result = web.post(f"/api/session/{sid}/archive")
            assert result.status_code == 200 and result.json()["status"] == "archived"
        archived = check_settings(True)
        assert archived == {**original, "archived": True, "revision": original["revision"] + 1}
        assert json.loads(cli("sessions", "list", "--json"))["sessions"] == []
        authority = {"Authorization": f"Bearer {token}"}
        with httpx.Client(base_url=endpoint, headers=authority, trust_env=False, timeout=4) as terminal:
            queued = terminal.post("/api/v1/turns", json={
                "session_id": sid, "message": "Archived synthetic message", "mode": "chat",
            })
            assert queued.status_code == 409 and "Restore" in queued.json()["detail"]
        request = {"session": sid, "message": "Archived synthetic message", "mode": "chat"}
        streamed = web.post("/api/chat_stream", data=request)
        assert streamed.status_code == 409 and "Restore" in streamed.json()["detail"]
        ordinary = web.post("/api/chat", json=request)
        assert ordinary.status_code == 409 and "Restore" in ordinary.json()["detail"]

        for _ in range(2):
            result = web.post(f"/api/session/{sid}/unarchive")
            assert result.status_code == 200 and result.json()["status"] == "unarchived"

        authority = {"Authorization": f"Bearer {token}"}
        with httpx.Client(base_url=endpoint, headers=authority, trust_env=False, timeout=4) as terminal:
            rejected = terminal.patch(f"/api/v1/sessions/{sid}", json={
                "name": "Stale review cannot rename this chat", "expected_revision": original["revision"],
            })
            assert rejected.status_code == 409
        readback = web.get(f"/api/v1/sessions/{sid}")
        assert readback.status_code == 200 and readback.json()["history"] == []
        restored = check_settings(False)
        assert restored == {**original, "revision": original["revision"] + 2}
        updated = json.loads(cli("sessions", "edit", sid, "--name", "Reviewed after restore",
                                 "--expected-revision", str(restored["revision"]), "--json"))
        assert updated["revision"] == restored["revision"] + 1
        current = web.get(f"/api/v1/sessions/{sid}/settings")
        assert current.status_code == 200 and current.json()["name"] == "Reviewed after restore"
        assert check_settings(False) == current.json()
