"""A live CLI rename is visible to the authenticated Web sidebar on refresh."""

import json

from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


def test_refreshed_web_sidebar_uses_exact_cli_name_and_current_revision(live_env, tmp_path):
    account = {"username": "rename-fixture-owner", "password": "Rename-Fixture-Only-19!"}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "rename fixture", "profile": "chat"})
        assert issued.status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
        route = web.post("/api/model-endpoints", data={
            "name": "Unused fixture route", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert route.status_code == 200
        created = web.post("/api/v1/sessions", json={
            "name": "First title", "endpoint_id": route.json()["id"], "model": "fixture-model",
        })
        assert created.status_code == 201
        sid = created.json()["id"]

        def sidebar_row():
            response = web.get("/api/sessions")
            assert response.status_code == 200
            return next(row for row in response.json() if row["id"] == sid)

        open_row = sidebar_row()
        assert open_row["name"] == "First title"
        name = "Revisão: ação & café ☕"
        cli_edit = json.loads(cli(
            "sessions", "edit", sid, "--name", name, "--expected-revision", str(open_row["revision"]), "--json",
        ))
        assert cli_edit["id"] == sid and cli_edit["name"] == name
        assert cli_edit["revision"] == open_row["revision"] + 1

        path = f"/api/session/{sid}"
        stale = web.patch(path, data={"name": "Stale sidebar edit", "expected_revision": open_row["revision"]})
        assert stale.status_code == 409
        refreshed = sidebar_row()
        assert (refreshed["name"], refreshed["revision"]) == (name, cli_edit["revision"])

        web_name = "Ata de revisão — decisão"
        saved = web.patch(path, data={"name": web_name, "expected_revision": refreshed["revision"]})
        assert saved.status_code == 200
        assert saved.json() == {"id": sid, "name": web_name, "revision": refreshed["revision"] + 1}
        settings = json.loads(cli("sessions", "settings", sid, "--json"))
        assert (settings["id"], settings["name"], settings["revision"]) == (
            sid, web_name, saved.json()["revision"],
        )
