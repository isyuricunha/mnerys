"""Real browser and Gateway enrollment against disposable SQLite, never Telegram."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import pytest
import uvicorn

from core.database import Session
from routes import gateway_api
from src.gateway_admission import Principal
from src.telegram_bot_api import TelegramBotApi
from src.telegram_ingress import read_telegram_pairing_claim
from src.telegram_runtime import TelegramRuntime
from test_telegram_runtime import database


ROOT = Path(__file__).resolve().parents[1]


def test_link_telegram_dialog_on_desktop_and_mobile(database, monkeypatch):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    manager = SimpleNamespace(get_session=lambda _: SimpleNamespace(id="chat", owner="alice", incarnation_id="test-epoch"))
    app.state.gateway_turn_records = object()
    app.state.session_manager = manager
    runtime = TelegramRuntime(
        app.state, database, manager.get_session,
        TelegramBotApi("42:synthetic", transport=lambda *_: pytest.fail("Browser test never calls Telegram")),
    )
    app.state.telegram_runtime = runtime
    sent_reviews = []

    async def record_review(admission, approval_id, *, chat_id, link_id):
        sent_reviews.append({"session_id": admission.session_id, "approval_id": approval_id,
                             "chat_id": chat_id, "link_id": link_id})

    @app.get("/fixture/reviews")
    def reviews():
        return sent_reviews

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda _: Principal("alice", "browser"))
    asset = (ROOT / "static/index.html").read_text()
    dialog = asset.split('<dialog id="telegram-link-dialog"', 1)[1].split("</dialog>", 1)[0]

    @app.post("/fixture/ready")
    def ready(mark_ready: bool = True):
        runtime.username = "fixture_mnerys_bot" if mark_ready else None
        runtime.notes_reviews = SimpleNamespace(send_review=record_review) if mark_ready else None
        return {"ready": mark_ready}

    @app.post("/fixture/archive")
    def archived(value: bool):
        with database.begin() as db:
            db.get(Session, "chat").archived = value
        return {"archived": value}

    @app.post("/fixture/claim")
    async def fake_bot_claim(request: Request):
        body = await request.json()
        actor = body["actor"]
        claim = read_telegram_pairing_claim({
            "update_id": actor, "message": {
                "message_id": actor, "date": 100, "text": "/start " + body["code"],
                "chat": {"id": actor, "type": "private"}, "from": {"id": actor, "is_bot": False},
            },
        }, bot_id=42, presented_secret="synthetic", configured_secret="synthetic")
        return {"verification_code": runtime.enrollment.claim(claim).verification_code}

    @app.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="en">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="stylesheet" href="/static/css/03-agent-chat.css">
        <body style="--fg:#eee;--bg:#151515;--border:#777">
        <button id="overflow-plus-btn">More tools</button>
        <button id="overflow-telegram-btn">Link Telegram</button>
        <div id="fixture-notes-card">Synthetic Notes input stays on this page.</div>
        <dialog id="telegram-link-dialog" """ + dialog + """</dialog>
        <script type="module">
          import {appendTelegramNotesReview, initTelegramLink} from '/static/js/telegramLink.js';
          initTelegramLink('', () => 'chat', document.getElementById('overflow-plus-btn'));
          appendTelegramNotesReview(document.getElementById('fixture-notes-card'), {
            apiBase:'', sessionId:'chat', approvalId:'a'.repeat(43), getSessionId:() => 'chat',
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
        result = subprocess.run(
            [node, "--test", "tests/telegramLinkDialog.test.mjs"], cwd=ROOT,
            env=dict(os.environ, MNERYS_TELEGRAM_BROWSER_TEST_ORIGIN=f"http://127.0.0.1:{port}"),
            text=True, capture_output=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        address.close()
