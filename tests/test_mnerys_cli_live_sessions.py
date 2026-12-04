"""M4.1 live acceptance: the installed CLI creates sessions over real HTTP.

Starts the loopback fixture with an EMPTY session cache, so `mnerys chat`
must create its session through the real Gateway v1 router (the exact latent
gap this submilestone closes). Server-side session state is asserted through
the same public v1 API.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO / "packages" / "mnerys-cli"


def _run(args, cwd, *, env=None, timeout=300, check=True):
    merged = dict(os.environ)
    merged.pop("PYTHONPATH", None)
    merged["PYTHONPATH"] = str(REPO)
    if env:
        merged.update(env)
    result = subprocess.run(
        args, cwd=cwd, capture_output=True, text=True, timeout=timeout,
        env=merged, check=check,
    )
    return result


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def empty_live_env(tmp_path_factory):
    """Installed wheel + fixture server with no pre-seeded sessions."""
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is required for live CLI acceptance")
    root = tmp_path_factory.mktemp("live-sessions")
    dist = root / "dist"
    _run([uv, "build", "--out-dir", str(dist)], PACKAGE_DIR)
    wheels = list(dist.glob("*.whl"))
    assert wheels
    venv = root / "venv"
    _run([sys.executable, "-m", "venv", str(venv)], root)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    wheel_python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    _run([uv, "pip", "install", "--python", str(wheel_python), str(wheels[0])], root)
    entry = bin_dir / ("mnerys" + (".exe" if os.name == "nt" else ""))
    assert entry.is_file()

    port = _free_port()
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn",
         "tests.remote_gateway.cli_fixture_server:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO), "FIXTURE_SEED_SESSION": "0"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ready = False
        for _ in range(60):
            try:
                probe = subprocess.run(
                    ["curl", "--noproxy", "*", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                     f"http://127.0.0.1:{port}/api/health"],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                if probe.stdout.strip() == "200":
                    ready = True
                    break
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass
            time.sleep(0.5)
        if not ready:
            server.kill()
            pytest.skip("fixture server did not become ready")
        yield {
            "entry": str(entry), "endpoint": f"http://127.0.0.1:{port}",
            "root": root,
        }
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


def _cli(empty_live_env, *args, timeout=120, check=True):
    return _run(
        [empty_live_env["entry"], *args], empty_live_env["root"],
        env={
            "MNERYS_ENDPOINT": empty_live_env["endpoint"],
            "MNERYS_TOKEN": "test-token",
            "MNERYS_SESSION_ID": "",
            "NO_PROXY": "*",
            "no_proxy": "*",
            "XDG_CONFIG_HOME": str(Path(empty_live_env["root"]) / "xdg-config"),
        },
        timeout=timeout, check=check,
    )


def _listed_sessions(endpoint: str) -> list[dict]:
    with httpx.Client(
        base_url=endpoint,
        headers={"Authorization": "Bearer test-token"}, timeout=10, trust_env=False,
    ) as client:
        return client.get("/api/v1/sessions").json().get("sessions", [])


def test_chat_without_a_session_creates_one_through_the_real_router(
    empty_live_env,
):
    assert _listed_sessions(empty_live_env["endpoint"]) == []
    result = _cli(empty_live_env, "chat", "2+2")
    assert result.returncode == 0, result.stderr
    assert "Olá, CLI!" in result.stdout
    sessions = _listed_sessions(empty_live_env["endpoint"])
    assert len(sessions) == 1
    assert sessions[0]["name"].startswith("cli-")
    assert sessions[0]["model"] == "vendor/m3-flash"


def test_a_repeat_turn_reuses_the_created_session(empty_live_env):
    first = _cli(empty_live_env, "chat", "2+2")
    assert first.returncode == 0, first.stderr
    second = _cli(empty_live_env, "chat", "2+3")
    assert second.returncode == 0, second.stderr
    assert "Olá, CLI!" in second.stdout
    # With one session listed, the CLI reuses it instead of creating another.
    assert len(_listed_sessions(empty_live_env["endpoint"])) == 1


def test_ambiguous_chat_leaves_existing_conversations_and_new_chat_untouched(empty_live_env):
    if not _listed_sessions(empty_live_env["endpoint"]):
        _cli(empty_live_env, "sessions", "new", "--name", "Existing plan")
    new_chat = json.loads(_cli(empty_live_env, "sessions", "new", "--name", "Separate plan", "--json").stdout)
    ids = {row["id"] for row in _listed_sessions(empty_live_env["endpoint"])}
    assert len(ids) >= 2 and new_chat["id"] in ids

    def turn_ids():
        return {
            session_id: json.loads(_cli(
                empty_live_env, "turns", "list", "--session", session_id, "--json",
            ).stdout)["turns"] for session_id in ids
        }

    before = turn_ids()
    denied = _cli(empty_live_env, "chat", "Do not dispatch", check=False)
    assert denied.returncode == 2 and "Use --session ID" in denied.stderr
    assert turn_ids() == before
    resumed = _cli(empty_live_env, "chat", "Send to this chat", "--session", new_chat["id"])
    assert "Olá, CLI!" in resumed.stdout
    after = turn_ids()
    assert len(after[new_chat["id"]]) == len(before[new_chat["id"]]) + 1
    assert {sid: events for sid, events in after.items() if sid != new_chat["id"]} == {
        sid: events for sid, events in before.items() if sid != new_chat["id"]
    }
