"""Native source server upgrade and rollback against a stopped-writer SQLite snapshot."""

import hashlib
import json
import os
import subprocess
import sys

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.smoke.stub_provider import MODEL_PRIMARY, REPLY_MARKER, StubProvider
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, _profile_env, live_env


def test_native_tagged_server_upgrade_and_stopped_snapshot_rollback(live_env, tmp_path):
    tag = "v0.19.0"
    tagged = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"], cwd=REPO,
        text=True, capture_output=True, timeout=5,
    )
    if tagged.returncode:
        pytest.skip(f"Local Git tag {tag} is required for the source server rollback rehearsal")

    def run(args, *, env=None, timeout=50):
        proc = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=timeout)
        assert proc.returncode == 0, proc.stderr[-1600:]
        return proc.stdout

    release_source = tmp_path / "tag-source"
    run(["git", "clone", "--quiet", "--shared", "--single-branch", "--branch", tag, str(REPO), str(release_source)])
    assert run(["git", "-C", str(release_source), "rev-parse", "HEAD"]).strip() == tagged.stdout.strip()
    prior_data = tmp_path / "release-data"
    upgraded_data = tmp_path / "candidate-data"
    restored_data = tmp_path / "rollback-data"
    archive = tmp_path / "before-upgrade.tar.gz"
    account = {"username": "rehearsal-only", "password": new_fixture_password()}
    old_name = "Original from the tagged server"
    new_name = "Candidate-only edit"
    message = "Say hello from the isolated pre-upgrade fixture."

    def maintain(data, *args):
        env = {
            "PATH": os.environ.get("PATH", os.defpath), **_profile_env(tmp_path),
            "ODYSSEUS_DATA_DIR": str(data), "DATABASE_URL": f"sqlite:///{data / 'app.db'}",
            "PYTHON_DOTENV_DISABLED": "1",
        }
        return run([sys.executable, str(REPO / "scripts/odysseus-backup"), *args], env=env)

    def login(http):
        assert http.post("/api/auth/login", json=account).status_code == 200

    def connect(cli, endpoint):
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)

    def current_snapshot(http, cli):
        data = json.loads(cli("sessions", "show", session_id, "--json"))
        assert data["session"]["id"] == session_id
        visible = [(row["role"], row["content"]) for row in data["history"]]
        web_export = http.get(f"/api/session/{session_id}/export", params={"fmt": "json"})
        assert web_export.status_code == 200
        body = web_export.json()
        assert body["name"] == data["session"]["name"]
        assert body["model"] == data["session"]["model"] == MODEL_PRIMARY
        assert [(row["role"], row["content"]) for row in body["messages"]] == visible
        return data["session"]["name"], visible

    with StubProvider() as provider:
        with _native_app(live_env["entry"], tmp_path / "old", source_root=release_source,
                         data_dir=prior_data) as (http, cli, endpoint):
            assert http.post("/api/auth/setup", json=account).status_code == 200
            login(http)
            issued = http.post("/api/tokens", data={"name": "Rollback rehearsal", "profile": "chat"})
            assert issued.status_code == 200
            token = issued.json()["token"]
            connect(cli, endpoint)
            endpoint_row = http.post("/api/model-endpoints", data={
                "name": "Offline upgrade fixture", "base_url": provider.base_url,
                "endpoint_kind": "local", "container_local": "true", "skip_probe": "true",
                "shared": "false", "pinned_models": json.dumps([MODEL_PRIMARY]),
            })
            assert endpoint_row.status_code == 200
            created = http.post("/api/v1/sessions", json={
                "name": old_name, "endpoint_id": endpoint_row.json()["id"], "model": MODEL_PRIMARY,
            })
            assert created.status_code == 201
            session_id = created.json()["id"]
            assert REPLY_MARKER in cli("chat", "--session", session_id, message)
            before = current_snapshot(http, cli)
            assert before[0] == old_name
            assert [role for role, _ in before[1]] == ["user", "assistant"]
            assert before[1][0][1] == message and REPLY_MARKER in before[1][1][1]

        calls = provider.recorder.prompts()
        assert calls.count(message) == 1
        maintain(prior_data, "snapshot", "--out", str(archive))
        maintain(prior_data, "verify", str(archive))
        archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
        maintain(upgraded_data, "restore", str(archive), "--yes", "--writer-stopped")

        with _native_app(live_env["entry"], tmp_path / "new", data_dir=upgraded_data) as (http, cli, endpoint):
            login(http)
            connect(cli, endpoint)
            assert current_snapshot(http, cli) == before
            updated = http.patch(f"/api/v1/sessions/{session_id}", json={"name": new_name})
            assert updated.status_code == 200
            assert current_snapshot(http, cli) == (new_name, before[1])

        maintain(restored_data, "restore", str(archive), "--yes", "--writer-stopped")
        with _native_app(live_env["entry"], tmp_path / "rolled-back", source_root=release_source,
                         data_dir=restored_data) as (http, cli, endpoint):
            login(http)
            connect(cli, endpoint)
            assert current_snapshot(http, cli) == before

        with _native_app(live_env["entry"], tmp_path / "candidate-kept", data_dir=upgraded_data) as (http, cli, endpoint):
            login(http)
            connect(cli, endpoint)
            assert current_snapshot(http, cli) == (new_name, before[1])
        assert provider.recorder.prompts() == calls
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive_hash
