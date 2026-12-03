"""The installed diagnostic proves Gateway v1 without relying on status alone."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import subprocess
from threading import Thread

import pytest

from mnerys_cli.config import profile_paths

from tests.test_mnerys_cli_live_gateway import _profile_env, live_env


@pytest.mark.parametrize("fixture_case", ("missing_catalog", "malformed_item", "refused", "configured_query", "working", "working_prefix", "explicit_profile"))
def test_installed_doctor_reports_only_verified_gateway_status(live_env, tmp_path, fixture_case, monkeypatch):
    calls = []
    marker = "fixture private diagnostic detail"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            calls.append(self.path)
            path = self.path.removeprefix("/mnerys") if fixture_case == "working_prefix" else self.path
            if path == "/api/health":
                body, status = {"status": "ok"}, 200
            elif path == "/api/v1/models" and fixture_case == "missing_catalog":
                body, status = {"status": "ok"}, 200
            elif path == "/api/v1/models" and fixture_case == "malformed_item":
                body, status = {"models": [{}]}, 200
            elif path == "/api/v1/models" and fixture_case == "refused":
                body, status = {"detail": marker}, 401
            elif path == "/api/v1/models":
                body, status = {"models": [{"id": "fixture-text"}]}, 200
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
            if fixture_case == "working_prefix":
                endpoint += "/mnerys"
            env = {**os.environ, **_profile_env(tmp_path), "MNERYS_TOKEN": "local-fixture-token"}
            command = [live_env["entry"], "doctor"]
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
        prefix = "/mnerys" if fixture_case == "working_prefix" else ""
        assert calls == [prefix + "/api/health", prefix + "/api/v1/models"]
        if fixture_case in {"working", "working_prefix", "explicit_profile"}:
            assert result.returncode == 0 and "doctor: OK" in output
        else:
            assert result.returncode != 0 and "doctor: OK" not in output
