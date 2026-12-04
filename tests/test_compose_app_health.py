"""Behavior of the probe Docker runs without admin credentials."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import subprocess
import sys
from threading import Thread

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def _healthcheck():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    return services["odysseus"]["healthcheck"]


def test_app_healthcheck_tracks_the_http_server_not_the_entrypoint():
    health = _healthcheck()
    assert health["test"][:3] == ["CMD", "python", "-c"]
    assert health["timeout"] == "5s"
    assert health["start_period"] == "40s"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b'{"status":"healthy"}', 0),
        (200, b'{"status":"starting"}', 1),
        (200, b"not JSON", 1),
        (200, b"[]", 1),
        (302, b'{"status":"healthy"}', 1),
        (503, b'{"status":"healthy"}', 1),
    ],
)
def test_probe_verifies_status_and_uses_the_configured_bind(
    status, body, expected,
):
    requests = []

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/should-not-follow")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    probe = _healthcheck()["test"][-1]
    with ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {
                **os.environ,
                "APP_BIND": "0.0.0.0",
                "APP_PORT": str(server.server_port),
                "HTTP_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "",
            }
            result = subprocess.run(
                [sys.executable, "-c", probe], env=env,
                check=False, capture_output=True, timeout=7,
            )
        finally:
            server.shutdown()
            thread.join(timeout=4)
    assert result.returncode == expected, result.stderr
    assert requests == [("/api/health", None)]
