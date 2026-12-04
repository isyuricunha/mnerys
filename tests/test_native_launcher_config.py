"""Installed launcher handles ordinary install misconfiguration before Uvicorn."""

import os
import subprocess
import sys

import pytest

from tests.test_mnerys_cli_live_gateway import _profile_env, live_env


@pytest.mark.parametrize("scenario", ("missing_directory", "not_an_application", "missing_python", "invalid_port"))
def test_installed_serve_reports_invalid_local_runtime_without_traceback(live_env, tmp_path, scenario):
    app_dir = tmp_path / "app"
    python = sys.executable
    if scenario != "missing_directory":
        app_dir.mkdir()
    if scenario in {"missing_python", "invalid_port"}:
        (app_dir / "app.py").write_text("# inert local launcher fixture\n", encoding="utf-8")
    if scenario == "missing_python":
        python = str(tmp_path / "missing-python")
    env = {**os.environ, **_profile_env(tmp_path),
           "MNERYS_APP_DIR": str(app_dir), "MNERYS_APP_PYTHON": python}
    env.pop("PYTHONPATH", None)
    port = "65536" if scenario == "invalid_port" else "0"
    result = subprocess.run(
        [live_env["entry"], "serve", "--host", "127.0.0.1", "--port", port],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15,
    )
    output = result.stdout + result.stderr
    assert "Traceback" not in output
    if scenario == "invalid_port":
        assert result.returncode == 2 and "port from 0 to 65535" in output
    else:
        assert result.returncode == 3
        assert ("MNERYS_APP_PYTHON" if scenario == "missing_python" else "MNERYS_APP_DIR") in output
