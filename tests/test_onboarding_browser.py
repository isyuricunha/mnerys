"""Actual browser dialog and CLI against one isolated Gateway and prefs store."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import pytest
import uvicorn

from routes import gateway_api, prefs_routes
from src.gateway_admission import Principal

ROOT = Path(__file__).resolve().parents[1]


def test_checklist_browser_and_cli_share_account_progress(tmp_path, monkeypatch):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "prefs.json"))

    def principal(request):
        if request.headers.get("authorization") == "Bearer test-onboarding-fixture":
            return Principal("alice", "bearer", frozenset({"chat"}))
        return Principal(request.cookies.get("fixture-owner"), "browser")

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", principal)
    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(users={"alice": {"created": 100.0}})
    app.include_router(gateway_api.router)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    asset = (ROOT / "static/index.html").read_text(encoding="utf-8")
    dialog = asset.split('<dialog id="onboarding-dialog"', 1)[1].split("</dialog>", 1)[0]
    launcher = next(line.strip() for line in asset.splitlines() if 'id="welcome-onboarding-btn"' in line)

    @app.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="en">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="stylesheet" href="/static/css/03-agent-chat.css">
        <body style="--fg:#eee;--bg:#151515;--border:#777">""" + launcher + """
        <dialog id="onboarding-dialog" """ + dialog + """</dialog>
        <script type="module">
          import {initOnboarding} from '/static/js/onboarding.js';
          initOnboarding('');
        </script></body></html>"""

    address = socket.socket()
    address.bind(("127.0.0.1", 0))
    address.listen()
    base = f"http://127.0.0.1:{address.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [address]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        result = subprocess.run(
            [node, "--test", "tests/onboardingDialog.test.mjs"], cwd=ROOT,
            env={**os.environ, "MNERYS_ONBOARDING_BROWSER_FIXTURE": base,
                 "MNERYS_ONBOARDING_TEST_PYTHON": sys.executable,
                 "MNERYS_ENDPOINT": base, "MNERYS_TOKEN": "test-onboarding-fixture",
                 "XDG_CONFIG_HOME": str(tmp_path / "config"), "PYTHONPATH": str(ROOT / "packages/mnerys-cli")},
            text=True, capture_output=True, timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        address.close()
