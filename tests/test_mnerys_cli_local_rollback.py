"""A tagged remote client can be upgraded and rolled back in place."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from tests.test_mnerys_cli_live_gateway import REPO, _profile_env, live_env


def test_cli_source_wheel_upgrade_and_rollback_preserve_the_saved_profile(live_env, tmp_path):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for the offline wheel install rehearsal")
    tag = "v0.19.0"
    confirmed_tag = subprocess.run(["git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"],
                                   cwd=REPO, text=True, capture_output=True, timeout=5)
    if confirmed_tag.returncode != 0:
        pytest.skip(f"Local Git tag {tag} is required for the release-source rollback test")

    def run(args, *, cwd=tmp_path, environment=None, secret=None, timeout=90):
        completed = subprocess.run(
            args, cwd=cwd, input=secret, text=True, env=environment, capture_output=True, timeout=timeout,
        )
        assert completed.returncode == 0, completed.stderr
        assert "test-token" not in completed.stdout + completed.stderr
        return completed.stdout

    source = tmp_path / "tagged"
    run(["git", "clone", "--quiet", "--shared", "--single-branch", "--branch", tag, str(REPO), str(source)])
    assert run(["git", "rev-parse", "HEAD"], cwd=source).strip() == confirmed_tag.stdout.strip()
    rollback_dist = tmp_path / "tagged-wheel"
    run([uv, "build", "--wheel", "--out-dir", str(rollback_dist)], cwd=source / "packages/mnerys-cli")
    old_wheel, = rollback_dist.glob("*.whl")
    new_wheel, = (live_env["root"] / "dist").glob("*.whl")
    assert old_wheel.name.startswith("mnerys_cli-0.19.0-") and old_wheel.name != new_wheel.name

    environment = {**os.environ, **_profile_env(tmp_path)}
    for key in ("MNERYS_ENDPOINT", "MNERYS_TOKEN", "MNERYS_PROFILE", "MNERYS_SESSION_ID", "PYTHONPATH"):
        environment.pop(key, None)
    venv = tmp_path / "upgrade-target"
    run([sys.executable, "-m", "venv", str(venv)])
    windows = os.name == "nt"
    bindir = venv / ("Scripts" if windows else "bin")
    entry = str(bindir / ("mnerys.exe" if windows else "mnerys"))
    python = str(bindir / ("python.exe" if windows else "python"))

    def install(wheel):
        run([uv, "pip", "install", "--python", python, str(wheel)])

    def cli(*args, secret=None):
        return run([entry, *args], environment=environment, secret=secret, timeout=15)

    def verified_models():
        assert any(row["id"] == "m1" for row in json.loads(cli("models", "list", "--profile", "work", "--json")))

    install(old_wheel)
    assert cli("--version").strip() == "mnerys 0.19.0"
    cli("connect", "--profile", "work", "--endpoint", live_env["endpoint"], "--token-stdin",
        secret="test-token\n")
    verified_models()

    install(new_wheel)
    assert cli("--version").strip() != "mnerys 0.19.0"
    verified_models()
    page = json.loads(cli("sessions", "show", "session-1", "--profile", "work", "--json"))
    assert page["session"]["id"] == "session-1"
    assert page["history"][0]["content"] == "Saved conversation text."

    install(old_wheel)
    assert cli("--version").strip() == "mnerys 0.19.0"
    verified_models()
    assert "Olá, CLI!" in cli("chat", "Rollback acceptance fixture", "--session", "session-1", "--profile", "work")
