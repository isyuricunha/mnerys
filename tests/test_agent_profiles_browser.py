"""Desktop and mobile private-profile UI against the real Gateway API."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import pytest
import uvicorn

from routes import gateway_api
from src.agent_profiles import AgentProfileStore
from src.gateway_admission import Principal


ROOT = Path(__file__).resolve().parents[1]


def test_private_profiles_are_editable_against_the_gateway(tmp_path, monkeypatch):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda _req: Principal("alice", "browser"))
    store = AgentProfileStore(tmp_path)
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    asset = (ROOT / "static/index.html").read_text()
    dialog = asset.split('<dialog id="agent-profiles-dialog"', 1)[1].split("</dialog>", 1)[0]

    @app.post("/fixture/edit/{profile_id}")
    def edit_from_another_client(profile_id: str):
        row = store.get("alice", profile_id)
        assert row is not None
        store.put("alice", profile_id, "Edited from another window", row["documents"], expected_revision=row["revision"])
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="en">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="stylesheet" href="/static/css/03-agent-chat.css">
        <body style="--fg:#eee;--bg:#151515;--border:#777">
        <button id="overflow-plus-btn">More tools</button>
        <button id="overflow-agent-profiles-btn">Private profiles</button>
        <dialog id="agent-profiles-dialog" """ + dialog + """</dialog>
        <script type="module">
          import {initAgentProfiles, appendAgentProfileSelection} from '/static/js/agentProfiles.js';
          initAgentProfiles('', () => 'chat-one', document.getElementById('overflow-plus-btn'));
          window.makeTurn = (id, options) => {
            const fd = new FormData();
            appendAgentProfileSelection(fd, id, options);
            return Object.fromEntries(fd);
          };
        </script></body></html>"""

    address = socket.socket()
    address.bind(("127.0.0.1", 0))
    address.listen()
    port = address.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [address]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        env = dict(os.environ, MNERYS_PRIVATE_PROFILE_BROWSER_ORIGIN=f"http://127.0.0.1:{port}")
        result = subprocess.run(
            [node, "--test", "tests/agentProfilesDialog.test.mjs"], cwd=ROOT,
            env=env, text=True, capture_output=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        address.close()
