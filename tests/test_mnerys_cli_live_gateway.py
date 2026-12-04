"""M3 live acceptance: the installed mnerys binary against a real uvicorn.

Builds the CLI wheel, installs it into a fresh venv, boots the Gateway
fixture server on loopback, and drives the installed binary over real
HTTP: chat streaming, discovery, doctor, auth failure and cancellation.
"""

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO / "packages" / "mnerys-cli"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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


@pytest.fixture(scope="module")
def live_env(tmp_path_factory):
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is required for live CLI acceptance")
    root = tmp_path_factory.mktemp("live")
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
        [sys.executable, "-m", "uvicorn", "tests.remote_gateway.cli_fixture_server:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=REPO, env={**os.environ, "PYTHONPATH": str(REPO),
                       "MNERYS_TEST_FIXTURE_PREFS_PATH": str(root / "fixture-prefs.json")},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ready = False
        for _ in range(60):
            try:
                probe = subprocess.run(
                    ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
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
            "bin_dir": str(bin_dir), "root": root,
        }
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


def _profile_env(root: Path) -> dict[str, str]:
    # An installed CLI test must not read or create the runner's real profile.
    home = root / "home"
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData" / "Roaming"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        # The fixture Gateway only listens on loopback. Do not initialize
        # a host proxy (including SOCKS extras) for its installed clients.
        "NO_PROXY": "*",
        "no_proxy": "*",
    }


def _cli(live_env, *args, token: str | None = "test-token",
         env=None, timeout=120, check=True):
    merged = {**_profile_env(live_env["root"]), "MNERYS_ENDPOINT": live_env["endpoint"]}
    if token is not None:
        merged["MNERYS_TOKEN"] = token
    if env:
        merged.update(env)
    return _run(
        [live_env["entry"], *args], live_env["root"], env=merged,
        timeout=timeout, check=check,
    )


def test_live_chat_streams_the_answer(live_env):
    result = _cli(live_env, "chat", "hello", "--session", "session-1")
    assert result.returncode == 0, result.stderr
    assert "Olá, CLI!" in result.stdout


def test_live_chat_writes_unicode(live_env):
    result = _cli(live_env, "chat", "Olá, mundo 你好", "--session", "session-1")
    assert result.returncode == 0, result.stderr
    assert "Olá, CLI!" in result.stdout


def test_live_discovery_commands(live_env):
    models = _cli(live_env, "models", "list")
    assert models.returncode == 0
    assert "m1" in models.stdout
    tools = _cli(live_env, "tools", "list")
    assert "manage_notes" in tools.stdout
    agents = _cli(live_env, "agents", "list")
    assert agents.returncode == 0


def test_installed_cli_lists_same_model_on_separate_registered_routes(live_env):
    import json

    all_models = _cli(live_env, "models", "list", "--json")
    assert all_models.returncode == 0, all_models.stderr
    assert [item["endpoint_id"] for item in json.loads(all_models.stdout)
            if item["id"] == "fixture-vision"] == ["native", "proxy"]
    proxy = _cli(live_env, "models", "list", "--endpoint-id", "proxy", "--json")
    assert proxy.returncode == 0, proxy.stderr
    assert json.loads(proxy.stdout) == [{"id": "fixture-vision", "endpoint_id": "proxy"}]


def test_live_image_catalog_filter_does_not_promote_a_model_alias(live_env):
    import json

    filtered = _cli(live_env, "models", "list", "--image-capable", "--json")
    assert json.loads(filtered.stdout) == [
        {"id": "fixture-vision", "endpoint_id": "native", "image_input_cached": True},
    ]


def test_live_doctor_reports_ok(live_env):
    result = _cli(live_env, "doctor")
    assert result.returncode == 0, result.stderr
    assert "doctor: OK" in result.stdout
    assert "models visible" in result.stdout


def test_live_invalid_token_is_rejected_with_exit_4(live_env):
    result = _cli(live_env, "chat", "hello", "--session", "session-1",
                  token="wrong-token", check=False)
    assert result.returncode == 4, result.stderr
    assert "rejected" in result.stderr or "401" in result.stderr


def test_live_cancellation_requests_the_exact_turn(live_env):
    """A stuck stream interrupted by SIGINT cancels the exact turn."""
    if os.name == "nt":
        pytest.skip("SIGINT delivery is POSIX-specific")
    process = subprocess.Popen(
        [live_env["entry"], "chat", "wait-turn", "--session", "session-1"],
        cwd=live_env["root"],
        env={
            **os.environ,
            **_profile_env(live_env["root"]),
            "PYTHONPATH": str(REPO),
            "MNERYS_ENDPOINT": live_env["endpoint"],
            "MNERYS_TOKEN": "test-token",
        },
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(3.0)
    process.send_signal(signal.SIGINT)
    _stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 5, stderr  # the CLI maps interrupted runs to exit 5
    assert "[cancelled]" in stderr or "cancelled" in stderr.lower()


def test_live_json_output_after_completion(live_env):
    import json

    result = _cli(live_env, "chat", "hello", "--session", "session-1", "--json")
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt == {
        "turn_id": receipt["turn_id"], "status": "completed", "text": "Olá, CLI!",
    }
    assert f"Turn: {receipt['turn_id']}" in result.stderr



def test_live_structured_chat_cancellation_has_no_partial_stdout(live_env, tmp_path):
    import re

    notices = tmp_path / "notices.txt"
    with notices.open("w", encoding="utf-8") as stderr:
        process = subprocess.Popen(
            [live_env["entry"], "chat", "wait-turn", "--session", "session-1", "--json"],
            cwd=live_env["root"],
            env={**_profile_env(live_env["root"]), "MNERYS_ENDPOINT": live_env["endpoint"],
                 "MNERYS_TOKEN": "test-token"},
            stdout=subprocess.PIPE, stderr=stderr, text=True,
        )
        try:
            deadline = time.monotonic() + 10
            match = None
            while process.poll() is None and time.monotonic() < deadline:
                match = re.search(r"Turn: ([a-z0-9_-]+)", notices.read_text(encoding="utf-8"))
                if match:
                    break
                time.sleep(0.05)
            assert match is not None
            _cli(live_env, "turns", "cancel", match.group(1), "--session", "session-1")
            stdout, _ = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    assert process.returncode == 5
    assert stdout == ""
    assert "turn cancelled on the Gateway" in notices.read_text(encoding="utf-8")

def test_local_serve_and_local_chat_share_the_gateway_contract(live_env, tmp_path):
    """mnerys serve boots the local runtime; local chat talks to it."""
    (tmp_path / "app.py").write_text(
        "from tests.remote_gateway.cli_fixture_server import app\n",
        encoding="utf-8",
    )
    port = _free_port()
    serve = subprocess.Popen(
        [live_env["entry"], "serve", "--port", str(port)],
        cwd=live_env["root"],
        env={
            **os.environ,
            **_profile_env(live_env["root"]),
            "MNERYS_APP_DIR": str(tmp_path),
            "MNERYS_APP_PYTHON": sys.executable,
            "PYTHONPATH": str(REPO),
        },
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ready = False
        for _ in range(40):
            import urllib.request
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/health", timeout=2,
                ) as response:
                    if response.status == 200:
                        ready = True
                        break
            except OSError:
                pass
            time.sleep(0.5)
        assert ready, "mnerys serve did not become ready"
        local = _cli(
            live_env, "chat", "hello", "--session", "session-1",
            env={"MNERYS_ENDPOINT": f"http://127.0.0.1:{port}"},
        )
        assert local.returncode == 0, local.stderr
        assert "Olá, CLI!" in local.stdout
    finally:
        serve.terminate()
        try:
            serve.wait(timeout=10)
        except subprocess.TimeoutExpired:
            serve.kill()


def test_serve_refuses_without_a_local_runtime(live_env):
    result = _cli(
        live_env, "serve", "--port", "7999", token=None,
        env={"MNERYS_APP_DIR": ""},
        check=False,
    )
    assert result.returncode == 3
    assert "MNERYS_APP_DIR" in result.stderr

def test_live_verified_connect_preserves_saved_profile_on_denial(live_env):
    profile = "verified-connection"
    saved = _cli(live_env, "connect", "--profile", profile, "--verify", check=False)
    assert saved.returncode == 0, saved.stderr
    assert "Gateway v1 connection verified" in saved.stdout
    assert "no inference run" in saved.stdout

    refused = _cli(
        live_env, "connect", "--profile", profile, "--verify",
        token="wrong-token", check=False,
    )
    assert refused.returncode == 4
    assert "profile unchanged" in refused.stderr
    assert "wrong-token" not in refused.stderr

    stored = _cli(
        live_env, "models", "--profile", profile,
        env={"MNERYS_ENDPOINT": "", "MNERYS_TOKEN": ""},
    )
    assert stored.returncode == 0



def test_installed_cli_reconnects_missing_managed_profile_credential(live_env):
    import json

    name = "credential-recovery"
    saved_env = {"MNERYS_ENDPOINT": "", "MNERYS_TOKEN": ""}
    assert _cli(live_env, "connect", "--profile", name, "--verify").returncode == 0
    profile_file, = [
        path for path in (live_env["root"] / "home").rglob("profiles.json")
        if name in json.loads(path.read_text(encoding="utf-8"))["profiles"]
    ]
    record = json.loads(profile_file.read_text(encoding="utf-8"))
    credential_id = record["profiles"][name]["credential_id"]
    (profile_file.parent / "credentials" / "v2" / (credential_id + ".token")).unlink()

    missing = _cli(live_env, "models", "--profile", name, env=saved_env, check=False)
    assert missing.returncode == 3
    assert "credential is missing; reconnect this profile" in missing.stderr
    assert credential_id not in missing.stderr
    assert json.loads(profile_file.read_text(encoding="utf-8")) == record

    assert _cli(live_env, "connect", "--profile", name, "--verify").returncode == 0
    assert _cli(live_env, "models", "--profile", name, env=saved_env).returncode == 0


def test_live_installed_cli_pauses_and_resumes_shared_onboarding(live_env):
    import json

    def progress(*args):
        return json.loads(_cli(live_env, "onboarding", *args, "--json").stdout)

    assert progress()["status"] == "not_started"
    assert progress("resume")["revision"] == 1
    assert progress("review", "identity")["reviewed"] == ["identity"]
    assert progress("skip")["status"] == "skipped"
    restored = progress("resume")
    assert restored["status"] == "in_progress" and restored["reviewed"] == ["identity"]

    unauthorized = _cli(live_env, "onboarding", "restart", token="wrong-token", check=False)
    assert unauthorized.returncode == 4
    stale = _cli(live_env, "onboarding", "restart", "--expected-revision", "1", check=False)
    assert stale.returncode == 1 and "Gateway error 409" in stale.stderr
    assert progress()["reviewed"] == ["identity"]
    restarted = progress("restart", "--expected-revision", str(restored["revision"]))
    assert restarted["reviewed"] == [] and restarted["revision"] == restored["revision"] + 1



def test_live_installed_cli_shows_only_owner_workflow_receipts(live_env):
    import json

    def view(*args):
        return json.loads(_cli(live_env, "workflows", *args, "--json").stdout)

    assert [row["id"] for row in view()["workflows"]] == ["reminder"]
    assert [row["id"] for row in view("runs", "reminder")["runs"]] == ["fixture-run"]
    assert view("notifications") == view("notifications")
    assert [row["id"] for row in view("notifications")["notifications"]] == ["fixture-notice"]
    foreign = _cli(live_env, "workflows", "runs", "foreign", check=False)
    assert foreign.returncode == 1 and "Workflow not found" in foreign.stderr



def test_live_installed_cli_schedules_replays_and_cancels_private_reminder(live_env):
    import json
    from datetime import datetime, timedelta, timezone

    due = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    env = {**os.environ, **_profile_env(live_env["root"]),
           "MNERYS_ENDPOINT": live_env["endpoint"], "MNERYS_TOKEN": "test-token"}
    request = [live_env["entry"], "reminders", "add", "--at", due, "--name", "Private Web fixture",
               "--message-stdin", "--key", "cli-fixture-stable-key", "--json"]

    def add():
        result = subprocess.run(request, env=env, cwd=live_env["root"], input="Fixture-only reminder text",
                                text=True, capture_output=True, timeout=20, check=False)
        assert result.returncode == 0, result.stderr
        assert "Fixture-only reminder text" not in result.stdout
        return json.loads(result.stdout)

    created = add()
    assert created["destination"] == "web" and created["status"] == "active"
    assert add() == created
    listed = json.loads(_cli(live_env, "reminders", "list", "--json").stdout)
    assert listed["reminders"] == [created]
    newer = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    move = ("reminders", "reschedule", created["id"], "--at", newer,
            "--expected-revision", str(created["revision"]), "--json")
    moved = json.loads(_cli(live_env, *move).stdout)
    assert moved["id"] == created["id"] and moved["revision"] == 1
    assert json.loads(_cli(live_env, *move).stdout) == moved
    assert add() == moved
    hold = ("reminders", "pause", created["id"], "--expected-revision", str(moved["revision"]), "--json")
    paused = json.loads(_cli(live_env, *hold).stdout)
    assert (paused["status"], paused["revision"]) == ("paused", 2)
    assert json.loads(_cli(live_env, *hold).stdout) == paused
    assert json.loads(_cli(live_env, "reminders", "list", "--json").stdout)["reminders"] == [paused]
    assert add() == paused
    resume = ("reminders", "resume", created["id"], "--at", newer, "--expected-revision", "2", "--json")
    moved = json.loads(_cli(live_env, *resume).stdout)
    assert (moved["status"], moved["revision"]) == ("active", 3)
    assert json.loads(_cli(live_env, *resume).stdout) == moved
    cancel = ("reminders", "cancel", created["id"], "--expected-revision")
    stale = _cli(live_env, *cancel, str(created["revision"]), check=False)
    assert stale.returncode == 1
    assert "Gateway error 409" in stale.stderr
    cancelled = json.loads(_cli(live_env, *cancel, str(moved["revision"]), "--json").stdout)
    assert cancelled["status"] == "cancelled" and cancelled["revision"] == moved["revision"]
    assert json.loads(_cli(live_env, *cancel, str(moved["revision"]), "--json").stdout) == cancelled
    assert json.loads(_cli(live_env, "reminders", "cancel", created["id"], "--json").stdout) == cancelled
    assert add() == cancelled



def test_live_installed_cli_lists_and_reads_existing_saved_conversation(live_env):
    import json

    result = json.loads(_cli(live_env, "sessions", "list", "--json").stdout)
    assert "session-1" in {row["id"] for row in result["sessions"]}
    page = json.loads(_cli(live_env, "sessions", "show", "session-1", "--limit", "5", "--json").stdout)
    assert page["session"]["name"] == "Acceptance"
    assert page["limit"] == 5
    assert page["history"] == [{"role": "user", "content": "Saved conversation text."}]
    assert "owner" not in page["session"]
    export = json.loads(_cli(live_env, "sessions", "export", "session-1").stdout)
    assert export["messages"] == page["history"]
    assert set(export) == {"name", "model", "exported", "messages"}
    refused = _cli(live_env, "sessions", "export", "session-1", token="wrong-token", check=False)
    assert refused.returncode == 4 and not refused.stdout



def test_live_installed_cli_settings_edit_is_revision_guarded(live_env):
    import json

    initial = json.loads(_cli(live_env, "sessions", "settings", "session-1", "--json").stdout)
    assert initial["revision"] == 0 and initial["name"] == "Acceptance"
    saved = _cli(live_env, "sessions", "edit", "session-1", "--name", "CLI edit",
                 "--reasoning", "high", "--json")
    assert json.loads(saved.stdout)["revision"] == 1
    again = json.loads(_cli(live_env, "sessions", "settings", "session-1", "--json").stdout)
    assert (again["name"], again["reasoning_effort"], again["revision"]) == ("CLI edit", "high", 1)
    conflict = _cli(live_env, "sessions", "edit", "session-1", "--name", "stale attempt",
                    "--expected-revision", "0", check=False)
    assert conflict.returncode == 1 and "changed since" in conflict.stderr
    ignored = _cli(live_env, "sessions", "edit", "session-1", "--name", "must not stick",
                   "--reasoning", "bad", check=False)
    assert ignored.returncode == 1
    assert json.loads(_cli(live_env, "sessions", "settings", "session-1", "--json").stdout) == again

    # The native Gateway commits even a repeated explicit setting as an
    # update. A genuine same-valued edit still returns the next revision.
    repeated = _cli(live_env, "sessions", "edit", "session-1", "--name", "CLI edit",
                    "--reasoning", "high", "--expected-revision", "1", "--json")
    assert json.loads(repeated.stdout)["revision"] == 2
    reread = json.loads(_cli(live_env, "sessions", "settings", "session-1", "--json").stdout)
    assert reread == again | {"revision": 2}


def test_native_cli_and_web_share_the_confirmed_saved_directory(live_env, tmp_path):
    import json

    from tests.helpers.accounts import new_fixture_password
    from tests.test_mcp_native_live import _native_app

    owner = {"username": "cwd-fixture-owner", "password": new_fixture_password()}
    workspace = tmp_path / "project with spaces"
    workspace.mkdir()
    requested = str(workspace) + "/."

    with _native_app(live_env["entry"], tmp_path / "gateway") as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=owner).status_code == 200
        assert web.post("/api/auth/login", json=owner).status_code == 200
        credential = web.post("/api/tokens", data={"name": "Fixture CLI", "profile": "chat"})
        assert credential.status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", secret=credential.json()["token"])
        registered = web.post("/api/model-endpoints", data={
            "name": "Inert CWD fixture", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": '["cwd-fixture-model"]',
        })
        assert registered.status_code == 200
        created = json.loads(cli("sessions", "new", "--model", "cwd-fixture-model",
                                 "--endpoint-id", registered.json()["id"], "--cwd", requested, "--json"))
        sid = created["id"]
        assert created["cwd"] == str(workspace.resolve())
        settings = f"/api/v1/sessions/{sid}/settings"
        assert web.get(settings).json()["cwd"] == created["cwd"]
        assert f"cwd (Gateway): {created['cwd']}" in cli("sessions", "settings", sid).splitlines()

        cleared = json.loads(cli("sessions", "edit", sid, "--clear-cwd", "--json"))
        assert cleared["cwd"] is None
        assert web.get(settings).json()["cwd"] is None
        assert "cwd (Gateway): no saved directory selected" in cli("sessions", "settings", sid)

        saved = json.loads(cli("sessions", "edit", sid, "--cwd", requested, "--json"))
        assert saved["cwd"] == web.get(settings).json()["cwd"] == created["cwd"]
        assert saved["revision"] == cleared["revision"] + 1


def test_live_installed_cli_can_reopen_a_finished_turn_without_starting_another(live_env):
    import json
    import re

    chat = _cli(live_env, "chat", "Fixture from a prior terminal", "--session", "session-1")
    token = re.search(r"Turn: ([a-z0-9_-]+)", chat.stderr)
    assert token, chat.stderr
    turn = token.group(1)
    status = json.loads(_cli(live_env, "turns", "status", turn, "--json").stdout)
    assert status["turn_id"] == turn and status["session_id"] == "session-1"
    assert status["status"] == "completed"
    first = json.loads(_cli(live_env, "turns", "replay", turn, "--limit", "1", "--json").stdout)
    assert len(first["events"]) == 1 and first["last_sequence"] > 0
    second = json.loads(_cli(live_env, "turns", "replay", turn, "--after",
                             str(first["last_sequence"]), "--json").stdout)
    assert all(event["sequence"] > first["last_sequence"] for event in second["events"])
    refused = _cli(live_env, "turns", "cancel", turn, "--session", "session-1", check=False)
    assert refused.returncode != 0
    assert json.loads(_cli(live_env, "turns", "status", turn, "--json").stdout) == status



def test_live_installed_cli_opens_the_same_saved_turn_on_web(live_env):
    import re

    import httpx

    result = _cli(live_env, "chat", "Web recovery fixture", "--session", "session-1")
    turn = re.search(r"Turn: ([a-z0-9_-]+)", result.stderr).group(1)
    assert "Olá, CLI!" in result.stdout
    link = _cli(live_env, "turns", "link", turn).stdout.strip()
    assert link == live_env["endpoint"] + f"/turns/{turn}"
    owner = {"Cookie": "odysseus_session=owner-cookie"}
    summary = _cli(live_env, "turns", "status", turn, "--json").stdout
    first = httpx.get(link, headers=owner)
    assert first.status_code == 200 and "Olá, CLI!" in first.text
    assert "Completed" in first.text and turn in first.text
    assert httpx.get(link, headers=owner).text == first.text
    assert _cli(live_env, "turns", "status", turn, "--json").stdout == summary
    assert httpx.get(link, headers={"Cookie": "odysseus_session=other-cookie"}).status_code == 404
    assert httpx.get(link, headers={"Authorization": "Bearer test-token"}).status_code == 401


@pytest.mark.skipif(os.name != "posix", reason="Fixture uses POSIX process-group cleanup")
def test_installed_cli_serves_fresh_native_app_and_reconnects_after_restart(live_env, tmp_path):
    from contextlib import contextmanager, suppress
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from threading import Event, Thread

    import httpx

    data = tmp_path / "data"
    home = tmp_path / "home"
    home.mkdir()
    sandbox = tmp_path / "loopback-only"
    sandbox.mkdir()
    (sandbox / "sitecustomize.py").write_text("""
import ipaddress
import socket

def allowed(host):
    if host in (None, 'localhost'):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except (TypeError, ValueError):
        return False

def guard_address(fn):
    def checked(self, address):
        if not isinstance(address, tuple) or not allowed(address[0]):
            raise OSError('Native acceptance allows only loopback network connections')
        return fn(self, address)
    return checked

socket.socket.connect = guard_address(socket.socket.connect)
socket.socket.connect_ex = guard_address(socket.socket.connect_ex)
resolve = socket.getaddrinfo

def checked_resolve(host, *args, **kwargs):
    if not allowed(host):
        raise OSError('Native acceptance disables external DNS')
    return resolve(host, *args, **kwargs)

socket.getaddrinfo = checked_resolve
""", encoding="utf-8")
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = {
        "PATH": os.environ.get("PATH", os.defpath), **_profile_env(tmp_path),
        "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "SECURE_COOKIES": "false",
        "MNERYS_APP_DIR": str(REPO), "MNERYS_APP_PYTHON": sys.executable,
        "PYTHONPATH": os.pathsep.join((str(sandbox), str(REPO))),
        "DATABASE_URL": f"sqlite:///{data / 'app.db'}",
        "ODYSSEUS_DATA_DIR": str(data), "ODYSSEUS_INPROCESS_TASKS": "0",
        "ODYSSEUS_DISABLE_MCP": "1", "ODYSSEUS_STARTUP_WARMUPS": "0",
        "MNERYS_M21_WEB_TEXT_ROUTING": "1", "MNERYS_M21_WEB_CORE_CUTOVER": "0",
        "PYTHON_DOTENV_DISABLED": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "CHROMADB_HOST": "127.0.0.1", "CHROMADB_PORT": "9", "CHROMADB_CONNECT_TIMEOUT": "0.01",
    }

    @contextmanager
    def loopback_provider():
        seen = []
        received_first_chunk, continue_answer = Event(), Event()

        class Provider(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path not in {"/", "/v1", "/v1/models", "/models"}:
                    self.send_error(404)
                    return
                body = json.dumps({"object": "list", "data": [{"id": "native-text-fixture"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append(data)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

                def send_chunk(chunk):
                    self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()

                for text, finish in (("Local native", None), (" reply.", "stop")):
                    frame = {"id": "local-test-completion", "object": "chat.completion.chunk",
                             "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}]}
                    send_chunk(("data: " + json.dumps(frame) + "\n\n").encode())
                    if finish is None:
                        received_first_chunk.set()
                        if not continue_answer.wait(timeout=20):
                            self.close_connection = True
                            return
                send_chunk(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
            thread = Thread(target=provider.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{provider.server_port}/v1", seen, received_first_chunk, continue_answer
            finally:
                continue_answer.set()
                provider.shutdown()
                thread.join(timeout=5)
                assert not thread.is_alive()

    @contextmanager
    def server(data_root=data, *, web_core=False):
        log = tmp_path / (data_root.name + "-server.log")
        runtime = {
            **env, "ODYSSEUS_DATA_DIR": str(data_root),
            "DATABASE_URL": f"sqlite:///{data_root / 'app.db'}",
            "MNERYS_M21_WEB_CORE_CUTOVER": "1" if web_core else "0",
        }
        with log.open("w", encoding="utf-8") as output:
            process = subprocess.Popen(
                [live_env["entry"], "serve", "--host", "127.0.0.1", "--port", str(port)],
                cwd=tmp_path, env=runtime, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )
        try:
            deadline = time.monotonic() + 35
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with httpx.Client(trust_env=False, timeout=1) as probe:
                        if probe.get(endpoint + "/api/health").status_code == 200:
                            break
                except httpx.TransportError:
                    pass
                time.sleep(0.2)
            else:
                pytest.fail("Native app did not become healthy in the isolated fixture")
            yield
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=4)
            # The installed CLI is the parent of uvicorn. Wait for the actual
            # listener to release the port, not just for the CLI to exit,
            # before reusing the same saved Gateway URL for the restart.
            shutdown = time.monotonic() + 10
            while time.monotonic() < shutdown:
                with socket.socket() as check:
                    check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        check.bind(("127.0.0.1", port))
                        break
                    except OSError:
                        time.sleep(0.1)
            else:
                pytest.fail("The isolated native listener did not shut down")

    def cli(*args, secret=None):
        result = subprocess.run(
            [live_env["entry"], *args], cwd=tmp_path, env=env,
            input=secret + "\n" if secret else None, capture_output=True, text=True, timeout=15,
        )
        if secret and secret in result.stdout + result.stderr:
            pytest.fail("The installed CLI exposed the fixture credential")
        assert result.returncode == 0, f"The installed CLI rejected {args[0]}"
        return result.stdout

    def check_web_origin(browser, provider_base, provider_calls, first_chunk, continue_answer, *, origin_fields):
        registered = browser.post("/api/model-endpoints", data={
            "name": "Loopback acceptance provider", "base_url": provider_base,
            "endpoint_kind": "local", "skip_probe": "true",
            "container_local": "true", "shared": "false",
            "pinned_models": '["native-text-fixture"]',
        })
        assert registered.status_code == 200, registered.text
        session = browser.post("/api/session", data={
            "name": "Native Web-origin turn", "endpoint_id": registered.json()["id"],
            "model": "native-text-fixture", "rag": "false", "skip_validation": "true",
        })
        assert session.status_code == 200, session.text
        with browser.stream("POST", "/api/chat_stream", data={
            "session": session.json()["id"], "message": "What is two plus two?",
            "no_memory": "true", "use_rag": "false", **origin_fields,
        }) as origin:
            assert origin.status_code == 200
            shared_id = origin.headers["x-odysseus-run-id"]
            assert origin.headers["x-mnerys-saved-turn"] == shared_id
            try:
                assert first_chunk.wait(timeout=8), "The simulated provider did not send its first chunk"
                # The native completion gate intentionally holds raw model
                # text until it has validated it. Neither client may surface
                # an unchecked provider chunk, even for the exact run owner.
                early = json.loads(cli("turns", "watch", shared_id, "--wait", "1", "--json"))
                assert early == {"turn_id": shared_id, "status": "running", "text": None, "timed_out": True}
                saved_view = browser.get(f"/api/v1/turns/{shared_id}/saved-view?after_text=0")
                assert saved_view.json() == {
                    "turn_id": shared_id, "status": "running", "text": None,
                    "preview": "", "next_after_text": 0,
                }
            finally:
                continue_answer.set()
            expected_saved = {
                "turn_id": shared_id, "status": "completed", "text": "Local native reply.", "timed_out": False,
            }
            assert json.loads(cli("turns", "watch", shared_id, "--wait", "8", "--json")) == expected_saved
            assert "Local native reply." in origin.read().decode()
        assert len(provider_calls) == 1
        return expected_saved, session.json()["id"]

    account = {"username": "native-owner-fixture", "password": "Fixture-Password-17!"}
    browser_headers = {"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}
    checklist = "/api/v1/onboarding"
    private_profile = "/api/v1/agent-profiles/native-private"
    private_documents = {"SOUL.md": "Private persona fixture for opt-in use only."}
    private_entry = {"text": "Owner-only memory fixture.", "category": "project"}
    with loopback_provider() as (provider_base, provider_calls, first_chunk, continue_answer), server():
        with httpx.Client(base_url=endpoint, headers=browser_headers, trust_env=False, timeout=12) as browser:
            assert browser.get(checklist).status_code == 401
            assert browser.post("/api/auth/setup", json=account).status_code == 200
            assert browser.post("/api/auth/login", json=account).status_code == 200
            credentials = browser.post("/api/tokens", data={"name": "native acceptance", "profile": "chat"})
            assert credentials.status_code == 200
            scope_names = credentials.json()["scopes"]
            assert scope_names == ["chat"]
            token = credentials.json()["token"]
            assert "verified" in cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
            assert json.loads(cli("models", "list", "--json")) == []  # No provider is configured.
            progress = json.loads(cli("onboarding", "resume", "--json"))
            assert progress["status"] == "in_progress" and browser.get(checklist).json() == progress

            expected_saved, strict_session_id = check_web_origin(
                browser, provider_base, provider_calls, first_chunk, continue_answer,
                origin_fields={"mode": "chat", "gateway_profile": "text_v1", "active_doc_state": "none"},
            )
            created_profile = browser.put(private_profile, json={
                "name": "Private profile fixture", "documents": private_documents, "make_default": True,
            })
            assert created_profile.status_code == 200, created_profile.text
            opted_in = browser.put(private_profile + "/memory-consent", json={
                "enabled": True, "expected_revision": created_profile.json()["revision"],
            })
            assert opted_in.status_code == 200 and opted_in.json()["enabled"] is True
            remembered = browser.post(private_profile + "/memories", json={
                **private_entry, "expected_revision": opted_in.json()["revision"],
            })
            assert remembered.status_code == 201
            expected_private_profile = browser.get(private_profile).json()
            expected_memory = browser.get(private_profile + "/memories").json()
            assert expected_memory["memories"] == [remembered.json()]

    with loopback_provider() as (provider_base, provider_calls, first_chunk, continue_answer), server(web_core=True):
        with httpx.Client(base_url=endpoint, headers=browser_headers, trust_env=False, timeout=12) as browser:
            assert browser.post("/api/auth/login", json=account).status_code == 200
            loaded = json.loads(cli("onboarding", "--json"))
            assert loaded == browser.get(checklist).json() == progress
            shared_id = expected_saved["turn_id"]
            assert json.loads(cli("turns", "watch", shared_id, "--json")) == expected_saved
            ordinary_saved, ordinary_session_id = check_web_origin(
                browser, provider_base, provider_calls, first_chunk, continue_answer,
                origin_fields={"mode": "agent"},
            )
            assert ordinary_saved["turn_id"] != shared_id
            model_route = next(row for row in json.loads(cli("models", "--json"))
                               if row["id"] == "native-text-fixture")
            cli_created = json.loads(cli(
                "sessions", "new", "--name", "Created in installed CLI",
                "--endpoint-id", model_route["endpoint_id"], "--model", model_route["id"], "--json",
            ))
            cli_session_id = cli_created["id"]
            assert cli_session_id not in {strict_session_id, ordinary_session_id}
            # Use the Web export endpoint and the exact same durable session.
            web_export = browser.get(f"/api/session/{cli_session_id}/export", params={"fmt": "json"})
            assert web_export.status_code == 200
            assert web_export.json()["name"] == cli_created["name"] == "Created in installed CLI"
            assert web_export.json()["model"] == cli_created["model"] == "native-text-fixture"
            assert web_export.json()["messages"] == []
            web_context = browser.get(f"/api/session/{cli_session_id}/context")
            assert web_context.status_code == 200, (web_context.status_code, web_context.text)
            cli_context = json.loads(cli("limits", "--session", cli_session_id, "--json"))
            fields = ("session_id", "model", "endpoint_id", "revision", "context_length",
                      "context_source", "max_output_tokens", "max_output_source")
            assert {key: web_context.json()[key] for key in fields} == {key: cli_context[key] for key in fields}
            assert cli_context["endpoint_id"] == model_route["endpoint_id"]
            assert "endpoint_url" not in web_context.json() and "endpoint_url" not in cli_context
            link = json.loads(cli("sessions", "link", cli_session_id, "--json"))["url"]
            assert link == f"{endpoint}/#conversation={cli_session_id}"
            if (node := shutil.which("node")) and (REPO / "node_modules/playwright").is_dir():
                cookie = browser.cookies.get("odysseus_session")
                assert cookie
                checked = subprocess.run(
                    [node, "--test", "tests/conversationLinkBrowser.test.mjs"], cwd=REPO,
                    env={
                        **os.environ, "MNERYS_CONVERSATION_LINK_FIXTURE": link,
                        "MNERYS_CONVERSATION_LINK_COOKIE": cookie,
                        "MNERYS_CONVERSATION_LINK_CLI": live_env["entry"],
                        **_profile_env(tmp_path),
                    },
                    capture_output=True, text=True, timeout=45,
                )
                assert checked.returncode == 0, checked.stdout + checked.stderr
                prefix = "# Verified history command: "
                copied = next(line.removeprefix(prefix) for line in checked.stdout.splitlines()
                              if line.startswith(prefix))
                assert copied == f"mnerys sessions show {cli_session_id}"
                copied_result = json.loads(cli(*copied.split()[1:], "--json"))
                assert copied_result["session"]["id"] == cli_session_id and copied_result["history"] == []
            assert len(provider_calls) == 1  # Creating or opening a session does not generate a reply.
            # The normal composer did not explicitly select private context.
            assert private_documents["SOUL.md"] not in json.dumps(provider_calls)
            assert private_entry["text"] not in json.dumps(provider_calls)
            assert browser.get(private_profile).json() == expected_private_profile
            assert browser.get(private_profile + "/memories").json() == expected_memory

    archive = tmp_path / "native-backup.tar.gz"
    restored = tmp_path / "restored-data"
    backup_entry = REPO / "scripts" / "odysseus-backup"
    for target, arguments in (
        (data, ("snapshot", "--out", str(archive))),
        (restored, ("restore", str(archive), "--yes", "--writer-stopped")),
    ):
        result = subprocess.run(
            [sys.executable, str(backup_entry), *arguments], cwd=tmp_path,
            env={**env, "ODYSSEUS_DATA_DIR": str(target), "DATABASE_URL": f"sqlite:///{target / 'app.db'}"},
            capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0, f"Native fixture {arguments[0]} failed"
    assert archive.is_file() and (data / "app.db").exists() and (restored / "app.db").exists()

    with server(restored):
        with httpx.Client(base_url=endpoint, headers=browser_headers, trust_env=False, timeout=8) as browser:
            assert browser.post("/api/auth/login", json=account).status_code == 200
            assert json.loads(cli("onboarding", "--json")) == browser.get(checklist).json() == progress
            assert json.loads(cli("turns", "watch", shared_id, "--json")) == expected_saved
            assert json.loads(cli("turns", "watch", ordinary_saved["turn_id"], "--json")) == ordinary_saved
            restored_created = json.loads(cli("sessions", "settings", cli_session_id, "--json"))
            assert restored_created["name"] == cli_created["name"]
            assert restored_created["model"] == cli_created["model"]
            for known, conversation in ((expected_saved, strict_session_id), (ordinary_saved, ordinary_session_id)):
                restored_index = json.loads(cli("turns", "list", "--session", conversation, "--json"))
                assert [row["turn_id"] for row in restored_index["turns"]] == [known["turn_id"]]
            assert browser.get(private_profile).json() == expected_private_profile
            assert browser.get(private_profile + "/memories").json() == expected_memory
            with httpx.Client(base_url=endpoint, trust_env=False, timeout=8, headers={
                "Authorization": "Bearer " + token,
            }) as delegated:
                for path in (private_profile, private_profile + "/memories"):
                    denied = delegated.get(path)
                    assert denied.status_code == 403 and private_entry["text"] not in denied.text
            opted_out = browser.put(private_profile + "/memory-consent", json={
                "enabled": False, "expected_revision": expected_private_profile["revision"],
            })
            assert opted_out.status_code == 200 and opted_out.json()["enabled"] is False
            id_to_forget = expected_memory["memories"][0]["id"]
            forgotten = browser.delete(private_profile + "/memories/" + id_to_forget, params={
                "expected_revision": opted_out.json()["revision"],
            })
            assert forgotten.status_code == 204
            assert browser.get(private_profile + "/memories").json()["memories"] == []

    from src.agent_profiles import AgentProfileStore
    from src.profile_memory import ProfileMemoryStore

    original = ProfileMemoryStore(AgentProfileStore(data))
    assert original.export(account["username"], "native-private") == expected_memory


def test_installed_cli_sends_only_selected_image_after_model_preflight(live_env, tmp_path):
    from PIL import Image

    image = tmp_path / "private-filename.png"
    with Image.new("RGB", (11, 8), (44, 55, 66)) as fixture:
        fixture.save(image)
    local_rejection = _cli(live_env, "chat", "Caption.", "--image", str(image), check=False)
    assert local_rejection.returncode == 2 and "private-filename" not in local_rejection.stderr
    unavailable = _cli(live_env, "chat", "Caption.", "--image", str(image), "--session", "session-1", check=False)
    assert unavailable.returncode == 1 and "registered vision model" in unavailable.stderr
    accepted = _cli(live_env, "chat", "Caption.", "--image", str(image), "--session", "image-session")
    assert "Fixture image came through the CLI." in accepted.stdout
    assert "private-filename" not in accepted.stdout + accepted.stderr


def test_live_watch_is_read_only_and_reports_final_saved_response(live_env):
    import json

    import httpx

    created = httpx.post(live_env["endpoint"] + "/api/v1/turns", headers={"Authorization": "Bearer test-token"},
                         json={"session_id":"session-1", "message":"wait-for-saved-view"})
    assert created.status_code == 201
    turn = created.json()["turn_id"]
    quick = json.loads(_cli(live_env, "turns", "watch", turn, "--wait", "1", "--json").stdout)
    assert quick == {"turn_id": turn, "status": "running", "text": None, "timed_out": True}
    terminal = json.loads(_cli(live_env, "turns", "watch", turn, "--wait", "8", "--json").stdout)
    assert terminal == {"turn_id": turn, "status": "completed", "text": "Olá, CLI! <em>literal</em>", "timed_out": False}
    forbidden = httpx.get(
        live_env["endpoint"] + f"/api/v1/turns/{turn}/saved-view",
        headers={"Cookie": "odysseus_session=other-cookie"},
    )
    assert forbidden.status_code == 404 and "literal" not in forbidden.text
    discovered = json.loads(_cli(live_env, "turns", "list", "--session", "session-1", "--limit", "1", "--json").stdout)
    assert discovered["session_id"] == "session-1"
    assert len(discovered["turns"]) == 1
    row = discovered["turns"][0]
    assert row["turn_id"] == turn and row["status"] == "completed"
    assert set(row) == {"turn_id", "status", "created_at"} and row["created_at"].endswith("Z")
    foreign = httpx.get(live_env["endpoint"] + "/api/v1/sessions/session-1/turns",
                        headers={"Cookie": "odysseus_session=other-cookie"})
    assert foreign.status_code == 404 and turn not in foreign.text


def test_live_watch_reports_interrupted_effects_without_replaying(live_env):
    import json

    import httpx

    with httpx.Client(base_url=live_env["endpoint"], cookies={"odysseus_session": "owner-cookie"}) as owner:
        seeded = owner.post("/__fixture__/saved-review")
        assert seeded.status_code == 200
        turn = seeded.json()["turn_id"]
        assert owner.post("/__fixture__/reconcile-saved-review").json() == {"interrupted": 1}
        before = json.loads(_cli(live_env, "turns", "replay", turn, "--json").stdout)
        result = _cli(live_env, "turns", "watch", turn, "--wait", "1", "--live")
        assert result.stdout.splitlines() == [
            "Status: interrupted",
            "Effects could not be confirmed. Verify what happened before trying again.",
        ]
        assert "Live preview" not in result.stderr
        assert json.loads(_cli(live_env, "turns", "watch", turn, "--wait", "1", "--json").stdout) == {
            "turn_id": turn, "status": "interrupted", "text": None, "timed_out": False,
        }
        assert json.loads(_cli(live_env, "turns", "replay", turn, "--json").stdout) == before
        assert owner.post("/__fixture__/reconcile-saved-review").json() == {"interrupted": 0}


@pytest.mark.parametrize("script", ["turnWatchBrowser.test.mjs", "imageCatalogBrowser.test.mjs", "savedTurnLinkBrowser.test.mjs"])
def test_real_browser_checks_web_cli_parity(live_env, script):
    node = shutil.which("node")
    if not node or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    result = subprocess.run(
        [node, "--test", f"tests/{script}"], cwd=REPO,
        env={
            **os.environ, **_profile_env(live_env["root"]),
            "MNERYS_WATCH_BROWSER_FIXTURE": live_env["endpoint"],
            "MNERYS_WATCH_CLI_FIXTURE": live_env["entry"],
        },
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_live_cli_approval_show_recovers_durable_superseded_review(live_env):
    import json

    import httpx

    with httpx.Client(base_url=live_env["endpoint"], cookies={"odysseus_session": "owner-cookie"}) as owner:
        seeded = owner.post("/__fixture__/saved-review")
        assert seeded.status_code == 200
        turn = seeded.json()["turn_id"]
        history = json.loads(_cli(live_env, "approvals", "list", "--session", "session-1", "--json").stdout)
        approval, = [row for row in history["approvals"] if row["turn_id"] == turn]
        assert approval["status"] == "pending"
        assert owner.post("/__fixture__/reconcile-saved-review").json() == {"interrupted": 1}
        result = _cli(live_env, "approvals", "show", approval["approval_id"], "--session", "session-1")
        assert result.stdout.splitlines() == [
            f"{approval['approval_id']}  superseded  fixture_review",
            "Read-only history. This approval can no longer be decided.",
        ]
        saved = json.loads(_cli(live_env, "approvals", "list", "--session", "session-1", "--json").stdout)
        same, = [row for row in saved["approvals"] if row["turn_id"] == turn]
        assert same == {**approval, "status": "superseded"}


def test_concurrent_installed_connects_preserve_both_named_profiles(live_env, tmp_path):
    """Hold the first writer before commit while a second CLI process starts."""
    import json

    isolated = {**os.environ, **_profile_env(tmp_path)}
    for name in ("MNERYS_ENDPOINT", "MNERYS_PROFILE", "MNERYS_TOKEN"):
        isolated.pop(name, None)
    isolated.pop("PYTHONPATH", None)
    python = Path(live_env["bin_dir"]) / ("python.exe" if os.name == "nt" else "python")
    worker = r"""
import os
from pathlib import Path
import sys
import time
from mnerys_cli import config
from mnerys_cli.cli import main

control, profile, endpoint = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
replace = config.os.replace
save = config.save_profile

def hold_metadata(source, target):
    if Path(target).name == config.PROFILES_FILE:
        (control / 'first-ready').touch()
        deadline = time.monotonic() + 20
        while not (control / 'release').exists():
            if time.monotonic() >= deadline:
                raise RuntimeError('test never released the first writer')
            time.sleep(0.025)
    return replace(source, target)

if profile == 'first':
    config.os.replace = hold_metadata
else:
    from mnerys_cli import commands
    def announce(*args, **kwargs):
        (control / 'second-ready').touch()
        return save(*args, **kwargs)
    commands.save_profile = announce

raise SystemExit(main(['connect', '--profile', profile, '--endpoint', endpoint, '--token-stdin', '--verify']))
"""

    def start(profile):
        return subprocess.Popen(
            [str(python), "-c", worker, str(tmp_path), profile, live_env["endpoint"]],
            cwd=tmp_path, env=isolated, text=True, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def feed_fixture_token(process):
        process.stdin.write("test-token\n")
        process.stdin.close()
        process.stdin = None

    def wait_signal(name, process):
        deadline = time.monotonic() + 10
        while not (tmp_path / name).exists():
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline, f"never reached {name}"
            time.sleep(0.025)

    first = start("first")
    second = None
    try:
        feed_fixture_token(first)
        wait_signal("first-ready", first)
        second = start("second")
        feed_fixture_token(second)
        wait_signal("second-ready", second)
        # Without writer serialization, the second process finishes here,
        # then the first replaces profiles.json with its earlier snapshot.
        try:
            second.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        (tmp_path / "release").touch()
        for child in (first, second):
            stdout, stderr = child.communicate(timeout=15)
            assert child.returncode == 0, (stdout, stderr)
            assert "no inference run" in stdout
            assert "test-token" not in stdout + stderr
    finally:
        (tmp_path / "release").touch()
        for child in (first, second):
            if child is not None and child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    for profile in ("first", "second"):
        models = subprocess.run(
            [live_env["entry"], "models", "list", "--profile", profile, "--json"],
            cwd=tmp_path, env=isolated, text=True, capture_output=True, timeout=15,
        )
        assert models.returncode == 0, models.stderr
        assert "m1" in {model["id"] for model in json.loads(models.stdout)}
