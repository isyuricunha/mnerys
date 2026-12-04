"""A supervisor stopping the installed POSIX launcher must stop its server."""

from contextlib import suppress
import os
import signal
import subprocess
import sys
import time

import httpx
import pytest

from tests.test_mnerys_cli_live_gateway import _free_port, _profile_env, live_env


@pytest.mark.skipif(os.name != "posix", reason="POSIX supervisor signal contract")
def test_installed_serve_shuts_down_its_listener_when_supervisor_signals_cli_pid(live_env, tmp_path):
    (tmp_path / "app.py").write_text(
        """
import json
import os
from pathlib import Path


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            event = await receive()
            if event["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            if event["type"] == "lifespan.shutdown":
                Path("shutdown").write_text("complete", encoding="utf-8")
                await send({"type": "lifespan.shutdown.complete"})
                return
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": json.dumps({"pid": os.getpid()}).encode()})
""",
        encoding="utf-8",
    )
    port = _free_port()
    env = {
        "PATH": os.getenv("PATH", os.defpath),
        **_profile_env(tmp_path),
        "MNERYS_APP_DIR": str(tmp_path),
        "MNERYS_APP_PYTHON": sys.executable,
    }
    with (tmp_path / "serve.log").open("wb") as log:
        server = subprocess.Popen(
            [live_env["entry"], "serve", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=0.5) as client:
            deadline = time.monotonic() + 10
            while server.poll() is None and time.monotonic() < deadline:
                try:
                    response = client.get("/api/health")
                    if response.status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                pytest.fail("The supervised installed server never became ready")

            # Stop only the tracked process, not its entire process group.
            # A wrapper that leaves a child behind must fail this assertion.
            server.terminate()
            server.wait(timeout=10)
            assert (tmp_path / "shutdown").is_file(), "The actual server was left running"
            assert (tmp_path / "shutdown").read_text(encoding="utf-8") == "complete"
            assert response.json()["pid"] == server.pid
            with pytest.raises(httpx.ConnectError):
                client.get("/api/health")
    finally:
        # Clean up a baseline orphan without signalling any unrelated task.
        with suppress(ProcessLookupError):
            os.killpg(server.pid, signal.SIGKILL)
        server.wait(timeout=4)


def test_installed_serve_reports_missing_runtime_executable_without_claiming_health(live_env, tmp_path):
    (tmp_path / "app.py").touch()
    missing = tmp_path / "no-python"
    result = subprocess.run(
        [live_env["entry"], "serve", "--port", "0"],
        cwd=live_env["root"], env={
            "PATH": os.getenv("PATH", os.defpath),
            **_profile_env(tmp_path),
            "MNERYS_APP_DIR": str(tmp_path),
            "MNERYS_APP_PYTHON": str(missing),
        },
        capture_output=True, text=True, timeout=8,
    )
    assert result.returncode == 3
    assert "Check MNERYS_APP_PYTHON" in result.stderr
    assert "Could not launch the configured runtime" in result.stderr
    assert "Traceback" not in result.stderr
