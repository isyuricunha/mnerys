"""Chromium tests the actual scheduled notification polling and toast path."""
import asyncio
from datetime import datetime, timedelta
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import uvicorn

from core import database
from routes import gateway_api
from routes.task import task_routes
from src import task_scheduler
from src.gateway_reminders import GatewayReminders

from tests.test_mnerys_cli_live_gateway import live_env

ROOT = Path(__file__).resolve().parents[1]


def test_private_reminder_renders_without_os_notification_or_duplicate(tmp_path, monkeypatch, live_env):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    engine = create_engine(f"sqlite:///{tmp_path / 'notice.db'}")
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(task_routes, "SessionLocal", sessions)

    owner, epoch = "alice", 100.0
    service = GatewayReminders(sessions, {owner: epoch}.get)
    scheduler = task_scheduler.TaskScheduler(None, gateway_reminders=service)
    now = datetime(2090, 12, 3, 12)
    instant = now + timedelta(seconds=3)
    service.create(owner=owner, epoch=epoch, key="web-notice-fixture", name="Fixture reminder",
                   message="A private note <for this workspace>.", scheduled_at=instant, now=now)
    recorded_at = instant + timedelta(minutes=7)
    monkeypatch.setattr(task_scheduler, "_utcnow", lambda: recorded_at)
    asyncio.run(scheduler._check_due_tasks())
    app = FastAPI()
    app.state.gateway_reminders = service
    app.state.auth_manager = SimpleNamespace(users={owner: {"created": epoch}})

    @app.middleware("http")
    async def identity(request, call_next):
        if request.headers.get("Authorization") == "Bearer fixture-reminder-cli":
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = owner
            request.state.api_token_scopes = ["chat"]
        else:
            request.state.current_user = owner
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="en"><span id="toast" role="status"></span>
        <script type="module">
          import tasks from '/static/js/tasks.js';
          tasks.startNotificationPolling();
        </script></html>"""

    asset = (ROOT / "static/index.html").read_text(encoding="utf-8")
    reminder_panel = asset.split('<dialog id="web-reminder-dialog"', 1)[1].split("</dialog>", 1)[0]

    @app.get("/reminders", response_class=HTMLResponse)
    def reminders_page():
        return """<!doctype html><html lang="en">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="stylesheet" href="/static/css/03-agent-chat.css">
        <body style="--fg:#eee;--bg:#151515;--border:#777">
        <button id="overflow-plus-btn">More tools</button>
        <button id="overflow-web-reminder-btn">Private reminders</button>
        <dialog id="web-reminder-dialog" """ + reminder_panel + """</dialog>
        <script type="module">
          import { initWebReminders } from '/static/js/webReminders.js';
          initWebReminders('');
        </script></body></html>"""

    app.include_router(gateway_api.router)
    app.include_router(task_routes.setup_task_routes(scheduler))
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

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
            [node, "--test", "tests/webReminderBrowser.test.mjs"], cwd=ROOT,
            env={
                **os.environ, "MNERYS_WEB_NOTICE_BROWSER_FIXTURE": base,
                "MNERYS_FIXTURE_CLI": live_env["entry"],
                "MNERYS_FIXTURE_RECEIPT_TIME": recorded_at.isoformat() + "Z",
                "MNERYS_ENDPOINT": base, "MNERYS_TOKEN": "fixture-reminder-cli",
                "XDG_CONFIG_HOME": str(tmp_path / "config"),
            },
            text=True, capture_output=True, timeout=45,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        address.close()
        engine.dispose()
