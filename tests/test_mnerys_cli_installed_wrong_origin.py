"""Fresh-wheel remote-client acceptance with a healthy, wrong backend."""

import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from tests.test_mnerys_cli_live_gateway import _cli, _profile_env, live_env


@contextmanager
def _generic_backend():
    seen = []

    class GenericBackend(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/api/health":
                response = b'{"status":"ok"}'
            else:
                # A proxy may have a broad health/status route but serve an
                # HTML page for an unknown API, even with HTTP 200.
                response = b"<html>private-fixture-backend-body</html>"
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if self.path.endswith("/health") else "text/html")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), GenericBackend) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_installed_remote_client_rejects_wrong_healthy_backend_without_sending_saved_token(live_env):
    profile = "wrong-backend-rehearsal"
    saved_only = {"MNERYS_ENDPOINT": "", "MNERYS_TOKEN": ""}
    accepted = _cli(live_env, "connect", "--profile", profile, "--verify")
    assert "Gateway v1 connection verified" in accepted.stdout

    with _generic_backend() as (wrong_origin, seen):
        doctor = _cli(live_env, "doctor", "--profile", profile,
                      env={**saved_only, "MNERYS_ENDPOINT": wrong_origin}, check=False)
        assert doctor.returncode == 1
        assert "health: HTTP 200" in doctor.stdout
        assert "did not confirm the Gateway v1 model catalog" in doctor.stdout
        assert "doctor: OK" not in doctor.stdout
        assert seen == [("/api/health", None), ("/api/v1/models", None)]

        reconnect = _cli(live_env, "connect", "--profile", profile, "--verify",
                         "--endpoint", wrong_origin, env=saved_only, check=False)
        assert reconnect.returncode == 1
        assert "profile unchanged" in reconnect.stderr
        assert seen[-1] == ("/api/v1/models", None)
        assert len(seen) == 3
        for result in (doctor, reconnect):
            assert "private-fixture-backend-body" not in result.stdout + result.stderr
            assert "test-token" not in result.stdout + result.stderr

    recovered = _cli(live_env, "doctor", "--profile", profile, env=saved_only)
    assert f"endpoint: {live_env['endpoint']}" in recovered.stdout
    assert "gateway auth: OK" in recovered.stdout
    assert "doctor: OK" in recovered.stdout


def test_installed_connect_uses_stdin_instead_of_an_inherited_token(live_env):
    profile = "explicit-credential"
    _cli(live_env, "connect", "--profile", profile, "--verify")
    saved_only = {"MNERYS_ENDPOINT": "", "MNERYS_TOKEN": ""}

    # The replacement is not a Gateway. We should send only the explicitly
    # requested credential, and the rejected verification must preserve the
    # original profile (including when stdin explicitly requests anonymity).
    with _generic_backend() as (replacement, seen):
        for stdin, expected in (
            ("replacement-fixture\n", "Bearer replacement-fixture"),
            ("\n", None),
        ):
            result = subprocess.run(
                [live_env["entry"], "connect", "--profile", profile, "--verify",
                 "--endpoint", replacement, "--token-stdin"],
                input=stdin, capture_output=True, text=True, timeout=20,
                env={**_profile_env(live_env["root"]),
                     "MNERYS_TOKEN": "inherited-fixture"},
            )
            assert result.returncode == 1
            assert "profile unchanged" in result.stderr
            assert seen[-1] == ("/api/v1/models", expected)
            assert "inherited-fixture" not in result.stdout + result.stderr
            assert "replacement-fixture" not in result.stdout + result.stderr
        conflict = subprocess.run(
            [live_env["entry"], "connect", "--profile", profile, "--verify",
             "--endpoint", replacement, "--token-stdin", "--token", "explicit-fixture"],
            input="unused-fixture\n", capture_output=True, text=True, timeout=20,
            env=_profile_env(live_env["root"]),
        )
        assert conflict.returncode == 2
        assert "not allowed" in conflict.stderr
        assert "explicit-fixture" not in conflict.stdout + conflict.stderr
        assert len(seen) == 2  # Conflicting sources are rejected before connecting.

    recovered = _cli(live_env, "doctor", "--profile", profile, env=saved_only)
    assert f"endpoint: {live_env['endpoint']}" in recovered.stdout
    assert "gateway auth: OK" in recovered.stdout
