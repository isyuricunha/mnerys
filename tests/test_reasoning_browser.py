"""Actual Web reasoning controls and CLI against one isolated Gateway prefs store."""
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import pytest
import uvicorn

from routes import gateway_api, prefs_routes
from src.gateway_admission import Principal

ROOT = Path(__file__).resolve().parents[1]


def test_composer_reasoning_and_cli_share_current_account_preference(tmp_path, monkeypatch):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "prefs.json"))

    def principal(request):
        if request.headers.get("authorization") == "Bearer test-reasoning-fixture":
            return Principal("alice", "bearer", frozenset({"chat"}))
        return Principal(request.cookies.get("fixture-owner"), "browser")

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", principal)
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    asset = (ROOT / "static/index.html").read_text(encoding="utf-8")
    control = asset.split('<div class="reasoning-effort-wrap"', 1)[1].split(
        '<!-- M5.3 increment 5:', 1,
    )[0]

    @app.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="en">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>.hidden { display: none }</style>
        <div id="model-picker-label"></div><div id="toast"></div>
        <div class="reasoning-effort-wrap" """ + control + """
        <script type="module">
          import {initModelPicker, updateModelPicker} from '/static/js/modelPicker.js';
          initModelPicker({
            getCurrentSessionId: () => null,
            getSessions: () => [],
            getPendingChat: () => null,
          });
          updateModelPicker();
        </script></html>"""

    @app.get("/api/model-endpoints")
    def model_endpoints():
        return []

    @app.get("/api/auth/settings")
    def account_settings():
        return {}

    @app.get("/settings-fixture", response_class=HTMLResponse)
    def settings_page():
        # Real Settings markup and module, without unrelated app startup.
        markup = re.sub(r"<script\b[^>]*>.*?</script>", "", asset, flags=re.S | re.I)
        return markup.replace("</body>", """<script type="module">
          import settingsModule from '/static/js/settings.js';
          window.settingsModule = settingsModule;
        </script></body>""")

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
            [node, "--test", "--test-concurrency=1", "tests/reasoningComposerBrowser.test.mjs",
             "tests/reasoningSettingsBrowser.test.mjs"], cwd=ROOT,
            env={**os.environ, "MNERYS_REASONING_BROWSER_FIXTURE": base,
                 "MNERYS_REASONING_TEST_PYTHON": sys.executable,
                 "MNERYS_ENDPOINT": base, "MNERYS_TOKEN": "test-reasoning-fixture",
                 "XDG_CONFIG_HOME": str(tmp_path / "config"), "PYTHONPATH": str(ROOT / "packages/mnerys-cli")},
            text=True, capture_output=True, timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        address.close()
