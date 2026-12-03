"""The native Web archive and installed CLI see the same durable chat state."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


@pytest.mark.parametrize("mobile", (False, True), ids=("desktop", "phone"))
def test_web_library_restores_only_confirmed_sessions_visible_to_cli(live_env, tmp_path, mobile):
    node = shutil.which("node")
    if not node or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")
    account = {"username": "fixture-archive-owner", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "archive comparison", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
        endpoint_row = web.post("/api/model-endpoints", data={
            "name": "Inert archived fixture", "base_url": "http://127.0.0.1:9/v1", "endpoint_kind": "local",
            "skip_probe": "true", "container_local": "true", "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert endpoint_row.status_code == 200
        archived = {}
        for name in ("Confirmed archive fixture", "Unconfirmed archive fixture", "Fallback archive fixture"):
            response = web.post("/api/v1/sessions", json={
                "name": name, "endpoint_id": endpoint_row.json()["id"], "model": "fixture-model",
            })
            assert response.status_code == 201
            sid = response.json()["id"]
            assert web.post(f"/api/session/{sid}/archive").json() == {"status": "archived"}
            archived[name] = sid
        assert json.loads(cli("sessions", "list", "--json"))["sessions"] == []
        test_env = {
            **os.environ, "MNERYS_ARCHIVE_TEST_ORIGIN": endpoint,
            "MNERYS_ARCHIVE_TEST_MOBILE": "1" if mobile else "0",
            "MNERYS_ARCHIVE_TEST_ACCOUNT": json.dumps(account),
            "MNERYS_ARCHIVE_TEST_SESSIONS": json.dumps(archived),
        }
        result = subprocess.run(
            [node, "--test", str(Path(__file__).with_name("sessionArchiveBrowser.test.mjs"))],
            cwd=REPO, env=test_env, text=True, capture_output=True, timeout=65,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "# pass 1" in result.stdout and "# skipped 0" in result.stdout, result.stdout
        active = json.loads(cli("sessions", "list", "--json"))["sessions"]
        wanted_active = {archived["Confirmed archive fixture"]}
        wanted_archived = {archived["Unconfirmed archive fixture"]}
        if mobile:
            wanted_archived.add(archived["Fallback archive fixture"])
        else:
            wanted_active.add(archived["Fallback archive fixture"])
        assert {row["id"] for row in active} == wanted_active
        remaining = web.get("/api/sessions/archived")
        assert remaining.status_code == 200
        assert {row["id"] for row in remaining.json()["sessions"]} == wanted_archived
