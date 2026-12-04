"""Real browser workspace controls reflect the same persisted setting as the CLI."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, _profile_env, live_env


@pytest.mark.parametrize("mobile", (False, True), ids=("desktop", "phone"))
def test_workspace_control_is_per_saved_conversation(live_env, tmp_path, mobile):
    node = shutil.which("node")
    if not node or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")
    account = {"username": "fixture-workspace-picker", "password": new_fixture_password()}
    paths = {field: tmp_path / folder for field, folder in (
        ("firstPath", "gardening"), ("secondPath", "library"), ("replacement", "lavender"),
    )}
    for directory in paths.values():
        directory.mkdir()
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "Workspace fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
        route = web.post("/api/model-endpoints", data={
            "name": "Inert workspace browser fixture", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert route.status_code == 200
        sessions = {}
        for field in ("first", "second"):
            created = json.loads(cli(
                "sessions", "new", "--name", field.title(), "--endpoint-id", route.json()["id"],
                "--model", "fixture-model", "--cwd", str(paths[field + "Path"]), "--json",
            ))
            sessions[field] = created["id"]
        browser = subprocess.run(
            [node, "--test", str(Path(__file__).with_name("workspaceParityBrowser.test.mjs"))],
            cwd=REPO, env={
                **os.environ, **_profile_env(tmp_path), "MNERYS_WORKSPACE_TEST_ORIGIN": endpoint,
                "MNERYS_WORKSPACE_TEST_CLI": live_env["entry"],
                "MNERYS_WORKSPACE_TEST_MOBILE": "1" if mobile else "0",
                "MNERYS_WORKSPACE_TEST_ACCOUNT": json.dumps(account),
                "MNERYS_WORKSPACE_TEST_SETTINGS": json.dumps({
                    **sessions, **{k: str(v) for k, v in paths.items()},
                }),
            }, capture_output=True, text=True, timeout=60,
        )
        assert browser.returncode == 0, browser.stdout + browser.stderr
        assert "# pass 1" in browser.stdout and "# skipped 0" in browser.stdout, browser.stdout
        first = json.loads(cli("sessions", "settings", sessions["first"], "--json"))
        second = json.loads(cli("sessions", "settings", sessions["second"], "--json"))
        assert first["cwd"] == str(paths["replacement"]), browser.stdout
        assert second["cwd"] is None
        for sid in sessions.values():
            history = web.get(f"/api/v1/sessions/{sid}").json()["history"]
            assert history == []
