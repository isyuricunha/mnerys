"""Verify a browser-initiated Notes decision against native Gateway and Telegram polling."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sqlite3
import subprocess
import sys
from threading import Lock, Thread
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mnerys_cli_live_gateway import REPO, _free_port, _profile_env
from tests.test_telegram_cross_client import BOT_ID, CHAT_ID, _until

QUESTION = "List my fixture notes"
ANSWER = "The approved fixture result stays inside Mnerys."
PRIVATE_OUTPUT = "Inert note output must never be delivered to Telegram"


class _BotApi:
    def __init__(self):
        self.lock = Lock()
        self.rows, self.replies, self.acks, self.offsets, self.errors = [], [], [], [], []

    def push(self, row):
        with self.lock:
            self.rows.append(row)

    def read(self, key):
        with self.lock:
            assert not self.errors
            return list(getattr(self, key))

    def request(self, method, body):
        with self.lock:
            if method == "getMe":
                return {"id": BOT_ID, "is_bot": True, "username": "native_notes_fixture_bot"}
            if method == "getWebhookInfo":
                return {"url": ""}
            if method == "getUpdates":
                offset = body.get("offset", 0)
                self.offsets.append(offset)
                return [row for row in self.rows if row["update_id"] >= offset][:body["limit"]]
            if method == "sendMessage" and body["chat_id"] == CHAT_ID:
                self.replies.append(body)
                return {"message_id": len(self.replies), "chat": {"id": CHAT_ID}}
            if method == "answerCallbackQuery":
                self.acks.append(body)
                return True
            self.errors.append(method)
            raise ValueError("Unexpected native test traffic")


@contextmanager
def _local_bot_api():
    state = _BotApi()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            prefix = "/bot-api/"
            if not self.path.startswith(prefix):
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                result = state.request(self.path.removeprefix(prefix), body)
            except ValueError:
                self.send_error(404)
                return
            response = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as service:
        thread = Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            yield service.server_port, state
        finally:
            service.shutdown()
            thread.join(5)
            assert not thread.is_alive()


@pytest.mark.parametrize(
    ("button", "expected"),
    [pytest.param(0, ANSWER, id="allow"),
     pytest.param(1, "The action was denied.", id="deny"),
     pytest.param(0, None, id="expired")],
)
def test_native_notes_review_stays_exact_once_after_gateway_restart(tmp_path, button, expected):
    data = tmp_path / "native-data"
    data.mkdir()
    effects = tmp_path / "effects.txt"
    expired = expected is None
    allowed = button == 0 and not expired
    decision_state = "pending" if expired else {0: "completed", 1: "denied"}[button]
    expected_history = [("user", QUESTION)]
    if not expired:
        expected_history.append(("assistant", expected))
    card_clock = tmp_path / "card-clock"
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    account = {"username": "notes-owner", "password": new_fixture_password()}
    headers = {"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}
    server_env = {
        "PATH": os.environ.get("PATH", os.defpath), **_profile_env(tmp_path),
        "PYTHONPATH": str(REPO), "PYTHON_DOTENV_DISABLED": "1", "WEB_CONCURRENCY": "1",
        "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "SECURE_COOKIES": "false",
        "DATABASE_URL": f"sqlite:///{data / 'app.db'}", "ODYSSEUS_DATA_DIR": str(data),
        "ODYSSEUS_INPROCESS_TASKS": "0", "ODYSSEUS_DISABLE_MCP": "1", "ODYSSEUS_STARTUP_WARMUPS": "0",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9", "CHROMADB_CONNECT_TIMEOUT": "0.01",
        "MNERYS_TELEGRAM_ENABLED": "1", "MNERYS_TELEGRAM_BOT_TOKEN": f"{BOT_ID}:{uuid4().hex}",
        "MNERYS_TELEGRAM_NOTE_APPROVALS_ENABLED": "1", "MNERYS_M21_WEB_NATIVE_NOTES_ROUTING": "1",
        "MNERYS_TEST_NOTES_EFFECTS": str(effects),
        **({"MNERYS_TEST_NOTES_CARD_CLOCK": str(card_clock)} if expired else {}),
    }

    # Explicit opt-in ledgers in a newly created, disposable database only.
    for migration, flag in (("notes_decision_fence_v1.py", "MNERYS_NOTES_FENCE_MIGRATION_APPROVED"),
                            ("notes_event_journal_v1.py", "MNERYS_NOTES_JOURNAL_MIGRATION_APPROVED")):
        setup = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "migrations" / migration), "--apply", "--verified-backup"],
            cwd=tmp_path, env={**server_env, flag: "1"}, capture_output=True, text=True, timeout=20,
        )
        assert setup.returncode == 0, setup.stderr

    @contextmanager
    def run_server(service_port, browser):
        with (tmp_path / "native-notes.log").open("a", encoding="utf-8") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "tests.telegram_notes_native_fixture:app",
                 "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
                env={**server_env, "MNERYS_CROSS_CLIENT_FIXTURE_PORT": str(service_port)},
                cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT,
            )
        try:
            def healthy():
                assert process.poll() is None, "Native Notes Gateway stopped before health check"
                try:
                    return browser.get("/api/health", timeout=0.4).status_code == 200
                except httpx.TransportError:
                    return False

            _until(healthy, "native Notes Gateway startup", seconds=30)
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)
                pytest.fail("Native Notes Gateway ignored shutdown")

    def history(browser, sid):
        response = browser.get(f"/api/v1/sessions/{sid}")
        assert response.status_code == 200
        return [(message["role"], message["content"]) for message in response.json()["history"]
                if message["role"] in {"user", "assistant"}]

    with _local_bot_api() as (service_port, bot), httpx.Client(
        base_url=endpoint, headers=headers, trust_env=False, timeout=8,
    ) as browser:
        with run_server(service_port, browser):
            assert browser.post("/api/auth/setup", json=account).status_code == 200
            assert browser.post("/api/auth/login", json=account).status_code == 200
            provider = browser.post("/api/model-endpoints", data={
                "name": "Inert Notes fixture", "base_url": f"http://127.0.0.1:{service_port}/v1",
                "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
                "shared": "false", "pinned_models": '["notes-fixture"]',
            })
            assert provider.status_code == 200
            session = browser.post("/api/session", data={
                "name": "Native Notes review", "endpoint_id": provider.json()["id"],
                "model": "notes-fixture", "rag": "false", "skip_validation": "true",
            })
            assert session.status_code == 200
            sid = session.json()["id"]
            link_url = "/api/v1/telegram/links"
            _until(lambda: browser.get(link_url, params={"session_id": sid}).status_code == 200,
                   "Telegram Notes startup")
            pair = browser.post("/api/v1/telegram/pairing/start", json={"session_id": sid})
            assert pair.status_code == 201
            offer = pair.json()
            code, = parse_qs(urlsplit(offer["start_url"]).query)["start"]
            message = {"message_id": 61, "date": int(time.time()),
                       "from": {"id": CHAT_ID, "is_bot": False}, "chat": {"id": CHAT_ID, "type": "private"}}
            bot.push({"update_id": 61, "message": {**message, "text": "/start " + code}})
            verification, = _until(lambda: bot.read("replies"), "verification reply")
            secret = verification["text"].rsplit(" ", 1)[1]
            assert browser.post("/api/v1/telegram/pairing/confirm", json={
                "session_id": sid, "pairing_id": offer["pairing_id"], "verification_code": secret,
            }).status_code == 200
            link_snapshot = browser.get(link_url, params={"session_id": sid}).json()
            assert link_snapshot["notes_reviews_enabled"] is True
            link, = link_snapshot["links"]
            prompt = browser.post("/api/chat_stream", data={
                "session": sid, "gateway_profile": "notes_v1", "mode": "agent",
                "message": QUESTION, "no_memory": "true", "use_rag": "false", "active_doc_state": "none",
            })
            assert prompt.status_code == 200, prompt.text
            frames = [json.loads(line[6:]) for line in prompt.text.splitlines()
                      if line.startswith("data: {")]
            approvals = [row for row in frames if row.get("type") == "ask_user"]
            assert len(approvals) == 1, frames
            approval = approvals[0]
            approval_id = approval.get("approval_id") or approval.get("data", {}).get("approval_id")
            assert approval_id
            assert len(bot.read("replies")) == 1 and not effects.exists()
            review_url = "/api/v1/telegram/notes-review"
            request = {"session_id": sid, "approval_id": approval_id, "chat_id": CHAT_ID, "link_id": link["link_id"]}
            assert browser.post(review_url, json=request, headers={"Origin": "https://fixture.invalid"}).status_code == 403
            accepted = browser.post(review_url, json=request)
            assert accepted.status_code == 201, accepted.text
            _, card = bot.read("replies")
            assert all(value not in repr(card) for value in (approval_id, QUESTION, PRIVATE_OUTPUT))
            control = card["reply_markup"]["inline_keyboard"][0][button]["callback_data"]
            callback = {"id": "native-notes-click", "data": control, "from": message["from"],
                        "message": {**message, "message_id": 2, "date": int(time.time())}}
            if expired:
                with sqlite3.connect(f"file:{data / 'app.db'}?mode=ro", uri=True) as db:
                    deadline, decision_deadline = db.execute(
                        "SELECT card.expires_at, decision.expires_at "
                        "FROM telegram_approval_cards AS card JOIN gateway_notes_decision_fences AS decision "
                        "ON card.approval_id = decision.approval_id AND card.session_id = decision.session_id "
                        "WHERE card.approval_id = ? AND card.session_id = ?", (approval_id, sid),
                    ).fetchone()
                assert time.time() < deadline < decision_deadline
                # At the exact Telegram deadline the underlying decision is
                # still within its lifetime; only this channel's card expired.
                card_clock.write_text(str(deadline), encoding="ascii")
            bot.push({"update_id": 62, "callback_query": callback})
            ack_text = "Unavailable" if expired else "Decision received"
            accepted_ack = {"callback_query_id": callback["id"], "text": ack_text}
            _until(lambda: bot.read("acks") == [accepted_ack], "exact click acknowledgement")
            _until(lambda: history(browser, sid) == expected_history, "persisted Notes history")
            if expired:
                assert not effects.exists()
            _until(lambda: 63 in bot.read("offsets"), "committed update cursor")

        prior_polls = len(bot.read("offsets"))

        with httpx.Client(base_url=endpoint, headers=headers, trust_env=False, timeout=8) as reopened:
            with run_server(service_port, reopened):
                assert reopened.post("/api/auth/login", json=account).status_code == 200
                _until(lambda: len(bot.read("offsets")) > prior_polls, "first poll after restart")
                assert bot.read("offsets")[prior_polls] == 63
                bot.push({"update_id": 63, "callback_query": {**callback, "id": "duplicate-notes-click"}})
                _until(lambda: 64 in bot.read("offsets"), "consumed duplicate callback")
                assert history(reopened, sid) == expected_history
                with sqlite3.connect(f"file:{data / 'app.db'}?mode=ro", uri=True) as db:
                    decision, = db.execute(
                        "SELECT state, assistant_receipt FROM gateway_notes_decision_fences "
                        "WHERE approval_id = ? AND session_id = ?", (approval_id, sid),
                    ).fetchall()
                    assert decision[0] == decision_state
                    assert bool(decision[1]) is allowed
                    card_receipt, = db.execute(
                        "SELECT message_id, consumed_at IS NOT NULL FROM telegram_approval_cards "
                        "WHERE approval_id = ? AND session_id = ?", (approval_id, sid),
                    ).fetchall()
                    assert card_receipt == (2, int(not expired))
                assert bot.read("acks")[-1] == {"callback_query_id": "duplicate-notes-click", "text": "Unavailable"}
                assert len(bot.read("replies")) == 2
                assert PRIVATE_OUTPUT not in repr(bot.read("replies") + bot.read("acks"))
                if expected is not None:
                    assert expected not in repr(bot.read("replies") + bot.read("acks"))
                assert (effects.read_text().splitlines() if effects.exists() else []) == (
                    ["one sealed fixture read"] if allowed else []
                )
