"""The installed diagnostic proves Gateway v1 without relying on status alone."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import subprocess
from threading import Thread

import pytest

from mnerys_cli.config import profile_paths

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import _profile_env, live_env


@pytest.mark.parametrize("fixture_case", (
    "missing_catalog", "malformed_item", "refused", "configured_query",
    "working", "working_prefix", "explicit_profile",
    "build_prefix", "build_distinct", "build_unavailable", "build_invalid", "build_oversized", "build_refused",
))
def test_installed_doctor_reports_only_verified_gateway_status(live_env, tmp_path, fixture_case, monkeypatch):
    calls = []
    build_credentials = []
    prefixed = fixture_case in {"working_prefix", "build_prefix"}
    want_build = fixture_case.startswith("build_")
    marker = "fixture private diagnostic detail"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            calls.append(self.path)
            path = self.path.removeprefix("/mnerys") if prefixed else self.path
            if path == "/api/health":
                body, status = {"status": "ok"}, 200
            elif path == "/api/v1/models" and fixture_case == "missing_catalog":
                body, status = {"status": "ok"}, 200
            elif path == "/api/v1/models" and fixture_case == "malformed_item":
                body, status = {"models": [{}]}, 200
            elif path == "/api/v1/models" and fixture_case in {"refused", "build_refused"}:
                body, status = {"detail": marker}, 401
            elif path == "/api/v1/models":
                body, status = {"models": [{"id": "fixture-text"}]}, 200
            elif path == "/api/version":
                build_credentials.append(self.headers.get("Authorization"))
                if fixture_case == "build_prefix":
                    body, status = {"version": "1.2.3-rc.2", "build": "1.2.3-rc.2", "source_commit": "abcdef0123456789"}, 200
                elif fixture_case == "build_distinct":
                    body, status = {"version": "1.2.3", "build": "1.2.4", "source_commit": "unknown"}, 200
                elif fixture_case == "build_invalid":
                    body, status = {"version": "1.2.3\n" + marker, "build": marker, "source_commit": marker}, 200
                elif fixture_case == "build_oversized":
                    body, status = {"version": "1.2.3", "ignored": "x" * 6000}, 200
                else:
                    body, status = {"detail": marker}, 404
            else:
                body, status = {"detail": "not found"}, 404
            output = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            if fixture_case == "configured_query":
                endpoint += "/gateway?note=diagnostic-marker"
            if prefixed:
                endpoint += "/mnerys"
            env = {**os.environ, **_profile_env(tmp_path), "MNERYS_TOKEN": "local-fixture-token"}
            command = [live_env["entry"], "doctor"]
            if want_build:
                command.append("--server-build")
            if fixture_case == "explicit_profile":
                for name, value in _profile_env(tmp_path).items():
                    monkeypatch.setenv(name, value)
                profile_file, _ = profile_paths()
                profile_file.write_text(json.dumps({
                    "active": None, "profiles": {"fixture": {"endpoint": endpoint}},
                }), encoding="utf-8")
                env.pop("MNERYS_ENDPOINT", None)
                command.extend(["--profile", "fixture"])
            else:
                env["MNERYS_ENDPOINT"] = endpoint
            result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    output = result.stdout + result.stderr
    assert marker not in output
    assert "local-fixture-token" not in output
    assert "diagnostic-marker" not in output
    if fixture_case == "configured_query":
        assert not calls
        assert result.returncode != 0
        assert "without credentials, query or fragment" in output
    else:
        prefix = "/mnerys" if prefixed else ""
        expected = [prefix + "/api/health", prefix + "/api/v1/models"]
        if want_build and fixture_case != "build_refused":
            expected.append(prefix + "/api/version")
            assert build_credentials == [None]
        assert calls == expected
        if fixture_case in {
            "working", "working_prefix", "explicit_profile", "build_prefix", "build_distinct",
            "build_unavailable", "build_invalid", "build_oversized",
        }:
            assert result.returncode == 0 and "doctor: OK" in output
        else:
            assert result.returncode != 0 and "doctor: OK" not in output
    if fixture_case == "build_prefix":
        assert "server version: 1.2.3-rc.2" in output and "server source: abcdef012345" in output
        assert "server build: 1.2.3-rc.2" not in output
    if fixture_case == "build_distinct":
        assert "server version: 1.2.3" in output and "server build: 1.2.4" in output
        assert "server source:" not in output
    if fixture_case in {"build_unavailable", "build_invalid", "build_oversized"}:
        assert "server build: unavailable" in output


def test_installed_doctor_matches_native_web_build_metadata(live_env, tmp_path):
    account = {"username": "fixture-build-owner", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "Build fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        token = issued.json()["token"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
        version = web.get("/api/version")
        assert version.status_code == 200
        data = version.json()
        output = cli("doctor", "--server-build")
        assert f"server version: {data['version']}" in output
        if data["build"] not in ("unknown", data["version"]):
            assert f"server build: {data['build']}" in output
        if data["source_commit"] != "unknown":
            assert f"server source: {data['source_commit'][:12]}" in output
        assert "doctor: OK" in output and token not in output
