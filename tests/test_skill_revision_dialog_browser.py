"""Desktop and mobile verification against the actual local skills API."""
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

from routes import skills_routes
from services.memory.skills import SkillsManager


ROOT = Path(__file__).resolve().parents[1]


def test_skill_revision_dialog_calls_the_actual_api(tmp_path, monkeypatch):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")

    sm = SkillsManager(str(tmp_path))
    sm.add_skill(name="fixture", owner="alice", status="published",
                 procedure=["Read <original> fixture"])
    assert sm.update_skill("fixture", {"procedure": ["Current revision"]}, owner="alice")
    assert sm.set_audit("fixture", "pass", owner="alice")
    monkeypatch.setattr(skills_routes, "get_current_user", lambda req: "alice")
    app = FastAPI()
    app.include_router(skills_routes.setup_skills_routes(sm))
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.post("/fixture/edit")
    def edit_during_preview():
        assert sm.update_skill("fixture", {"description": "Another window edited the description"}, owner="alice")
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="en">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="stylesheet" href="/static/css/08-skills.css">
        <body style="--fg:#eee;--bg:#151515;--border:#777">
        <button>Revision history</button><p id="result"></p>
        <script type="module">
          import {openSkillRevisions} from '/static/js/skillRevisions.js';
          const button = document.querySelector('button');
          button.onclick = () => openSkillRevisions(location.origin, 'fixture', {
            returnFocus: button,
            onRestored: () => document.querySelector('#result').textContent = 'Restored as draft'
          });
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
        env = dict(os.environ, MNERYS_SKILL_HISTORY_TEST_ORIGIN=f"http://127.0.0.1:{port}")
        result = subprocess.run(
            [node, "--test", "tests/skillRevisionDialog.test.mjs"], cwd=ROOT,
            env=env, text=True, capture_output=True, timeout=45,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        address.close()
