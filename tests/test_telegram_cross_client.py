"""One native signed-in account and SQLite turn across four real clients."""
import base64
from contextlib import closing, contextmanager
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sqlite3
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from tests.helpers.accounts import new_fixture_password
from tests.test_mnerys_cli_live_gateway import REPO, _free_port, _profile_env, live_env  # noqa: F401
from tests.test_mnerys_tui_packaged_live import install_tui_wheel


BOT_ID, CHAT_ID = 712534, 891523
QUESTION = "A synthetic question from Telegram"
TEXT_BODY = "Café da manhã: synthetic document fixture."
FILE_KEY = "fixture_document"
PHOTO_KEY = "fixture_photo"
PHOTO_PATH = "photos/selected.jpg"
VISION_MODEL = "native-vision-fixture"
UNSUPPORTED_CAPTION = "This unsupported file must not start a turn"
HINT_PREFIX = "Mnerys could not use that document."
ANSWER = "The native Gateway saved this fixture answer."
# A supplementary character occupies two UTF-16 units. Deliberately
# include literal Markdown and a distinct last part that must not be sent.
MULTIPART_PREFIX = "[café](literal)" + "x" * (4096 - len("[café](literal)") - 2) + "🐈"
MULTIPART_MIDDLE = "界" * 4096
MULTIPART_TAIL = "Último trecho — not sent after uncertainty."
PAUSED = "Telegram link paused: restore the conversation in Mnerys to continue."
CANCELLED = "The turn for that message was cancelled."
CONFIRMATION = "The turn for that message completed. Telegram acknowledged the reply."
DELIVERY_STATUS = {
    "unknown": (
        "The turn for that message completed, but delivery of the full reply could not be confirmed. "
        "Check the conversation in Mnerys."
    ),
    "rejected": (
        "The turn for that message completed, but Mnerys could not send the full reply to Telegram. "
        "Read the saved answer in Mnerys."
    ),
}


def _until(predicate, phase, *, seconds=18):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    pytest.fail(f"Cross-client acceptance did not reach {phase}")


class _Transcript:
    def __init__(self):
        self.lock = Lock()
        self.updates = []
        self.replies = []
        self.chat_actions = []
        self.release_model = Event()
        self.offsets = []
        self.prompts = []
        self.errors = []
        self.file_lookups = []
        self.downloads = []
        self.model_messages = []
        self.bot_methods = []

    def input(self, update_id, text, *, reply_to=None, native_command=False, document=None, photo=False):
        message = {
            "message_id": update_id, "date": int(time.time()), "text": text,
            "from": {"id": CHAT_ID, "is_bot": False},
            "chat": {"id": CHAT_ID, "type": "private"},
        }
        if document is not None:
            file_id, filename, mime = document
            del message["text"]
            message["caption"] = text
            message["document"] = {
                "file_id": file_id, "file_unique_id": file_id + "_stable",
                "file_name": filename, "mime_type": mime, "file_size": len(TEXT_BODY.encode()),
            }
        if photo:
            del message["text"]
            message["caption"] = text
            message["photo"] = [
                {"file_id": "discarded_thumbnail", "file_unique_id": "fixture_thumb_stable",
                 "width": 6, "height": 8},
                {"file_id": PHOTO_KEY, "file_unique_id": PHOTO_KEY + "_stable",
                 "width": 12, "height": 16},
            ]
        if reply_to is not None:
            message["reply_to_message"] = reply_to
        if reply_to is not None or native_command:
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        with self.lock:
            self.updates.append({"update_id": update_id, "message": message})
        return message

    def typing_actions(self):
        with self.lock:
            return self.chat_actions[:]

    def bot_requests(self):
        with self.lock:
            return self.bot_methods[:]

    def snapshot(self):
        with self.lock:
            assert not self.errors, self.errors
            return self.replies[:], self.offsets[:], self.prompts[:]


@contextmanager
def _loopback_services(
    *, hold_model=False, pause_response=False, delivery_error=None, answer=ANSWER, unacknowledged=ANSWER,
    webhook_url="",
):
    state = _Transcript()
    from tests.test_gateway_cli_image_uploads import picture

    photo_bytes = picture("JPEG", metadata=True)

    class Service(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _response(self, body, *, content_type="application/json", status=200):
            if isinstance(body, dict):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/fixture-file/" + PHOTO_PATH:
                with state.lock:
                    state.downloads.append(self.path)
                self._response(photo_bytes, content_type="image/jpeg")
                return
            if self.path == "/fixture-file/documents/input.txt":
                with state.lock:
                    state.downloads.append(self.path)
                self._response(TEXT_BODY.encode(), content_type="text/plain")
                return
            if self.path not in {"/", "/v1", "/models", "/v1/models"}:
                self.send_error(404)
                return
            self._response({"object": "list", "data": [{"id": "native-text-fixture"}, {"id": VISION_MODEL}]})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/chat/completions":
                with state.lock:
                    state.prompts.append(data["messages"][-1]["content"])
                    if data.get("model") not in {"native-text-fixture", VISION_MODEL}:
                        state.errors.append("unexpected model")
                    state.model_messages.append(data["messages"])
                if pause_response and not state.release_model.wait(timeout=30):
                    with state.lock:
                        state.errors.append("test never released the held response")
                    self.send_error(503)
                    return
                if hold_model:
                    state.release_model.wait(timeout=30)
                    # Cancellation may close the provider connection while the
                    # fixture is blocked; no provider response is needed.
                    self.close_connection = True
                    return
                frames = []
                for text, finish in ((answer, None), ("", "stop")):
                    frames.append("data: " + json.dumps({
                        "id": "native-completion-fixture", "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}],
                    }) + "\n\n")
                frames.append("data: [DONE]\n\n")
                self._response("".join(frames).encode(), content_type="text/event-stream")
                return
            if not self.path.startswith("/bot-api/"):
                self.send_error(404)
                return
            method = self.path.rsplit("/", 1)[-1]
            with state.lock:
                state.bot_methods.append(method)
                if method == "getMe":
                    result = {"id": BOT_ID, "is_bot": True, "username": "cross_client_fixture_bot"}
                elif method == "getWebhookInfo":
                    result = {"url": webhook_url}
                elif method == "getFile" and data == {"file_id": FILE_KEY}:
                    state.file_lookups.append(data["file_id"])
                    result = {"file_id": FILE_KEY, "file_unique_id": FILE_KEY + "_stable",
                              "file_size": len(TEXT_BODY.encode()), "file_path": "documents/input.txt"}
                elif method == "getFile" and data == {"file_id": PHOTO_KEY}:
                    state.file_lookups.append(data["file_id"])
                    result = {"file_id": PHOTO_KEY, "file_unique_id": PHOTO_KEY + "_stable",
                              "file_path": PHOTO_PATH}
                elif method == "getUpdates":
                    offset = data.get("offset", 0)
                    state.offsets.append(offset)
                    result = [row for row in state.updates if row["update_id"] >= offset][:data["limit"]]
                elif method in {"sendMessage", "sendChatAction"} and data.get("chat_id") == CHAT_ID:
                    if method == "sendMessage":
                        if data["text"] in (MULTIPART_PREFIX, MULTIPART_MIDDLE) and "parse_mode" in data:
                            state.errors.append("unexpected multipart parse mode")
                        state.replies.append(data["text"])
                        if data["text"] == unacknowledged and delivery_error == "unknown":
                            # The request reached the fixture, but no response
                            # confirms whether the remote side acted on it.
                            self.close_connection = True
                            return
                        if data["text"] == ANSWER and delivery_error == "rejected":
                            self._response({"ok": False, "error_code": 403,
                                            "description": "Private fixture rejection"}, status=403)
                            return
                        result = {"message_id": len(state.replies), "chat": {"id": CHAT_ID}}
                    else:
                        state.chat_actions.append(data)
                        result = True
                else:
                    state.errors.append(method)
                    self.send_error(404)
                    return
            self._response({"ok": True, "result": result})

    with ThreadingHTTPServer(("127.0.0.1", 0), Service) as service:
        thread = Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            yield service.server_port, state
        finally:
            state.release_model.set()
            service.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


_TUI_PILOT = r"""
import asyncio
from pathlib import Path
import sys

import mnerys_cli
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput
from textual.widgets import ListView

assert Path(mnerys_cli.__file__).is_relative_to(Path(sys.prefix))


async def until(check):
    async with asyncio.timeout(8):
        while not check():
            await asyncio.sleep(0.03)


async def main():
    async with AsyncGatewayClient(sys.argv[1], sys.stdin.readline().strip()) as client:
        app = MnerysTui(client, sys.argv[1])
        async with app.run_test(size=(92, 28)) as pilot:
            await until(lambda: any(item.has_focus for item in app.screen.query(ChatInput)))
            session = "#session-" + sys.argv[2]
            await pilot.press("ctrl+s")
            await until(lambda: bool(app.screen.query(session)))
            await pilot.click(session)
            await until(lambda: getattr(app.screen, "session_id", None) == sys.argv[2])
            await pilot.press("f6")
            await until(lambda: any(len(view) == 1 for view in app.screen.query(ListView)))
            await pilot.press("enter")
            await until(lambda: any(sys.argv[4] in str(item.render()) for item in app.screen.query("#saved-turn-text")))
            assert sys.argv[3] in str(app.screen.query_one("#saved-turn-notice").render())


asyncio.run(main())
"""


def _exercise_native_telegram(live_env, tmp_path, scenario):
    with_document = scenario == "document"
    cancel = scenario == "cancelled"
    typing = scenario == "typing"
    with_photo = scenario == "photo"
    relinked = scenario == "relinked"
    multipart = scenario == "multipart"
    delivery_error = "unknown" if multipart else scenario if scenario in DELIVERY_STATUS else None
    answer = MULTIPART_PREFIX + MULTIPART_MIDDLE + MULTIPART_TAIL if multipart else ANSWER
    expected_attempts = [MULTIPART_PREFIX, MULTIPART_MIDDLE] if multipart else [ANSWER]
    if multipart:
        assert all(len(part.encode("utf-16-le")) // 2 == 4096 for part in expected_attempts)
    model = VISION_MODEL if with_photo else "native-text-fixture"
    wheel_python = None if cancel or typing or delivery_error or relinked else install_tui_wheel(live_env, tmp_path)
    data = tmp_path / "native-data"
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = {"PATH": os.environ.get("PATH", os.defpath), **_profile_env(tmp_path)}
    server_env = {
        **env, "PYTHONPATH": str(REPO), "PYTHON_DOTENV_DISABLED": "1", "WEB_CONCURRENCY": "1",
        "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "SECURE_COOKIES": "false",
        "DATABASE_URL": f"sqlite:///{data / 'app.db'}", "ODYSSEUS_DATA_DIR": str(data),
        "ODYSSEUS_INPROCESS_TASKS": "0", "ODYSSEUS_DISABLE_MCP": "1", "ODYSSEUS_STARTUP_WARMUPS": "0",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9", "CHROMADB_CONNECT_TIMEOUT": "0.01",
        "MNERYS_TELEGRAM_ENABLED": "1", "MNERYS_TELEGRAM_BOT_TOKEN": f"{BOT_ID}:{uuid4().hex}",
    }

    def reply_receipt(turn_id):
        # Read the exact saved part from the disposable native database,
        # without mutating it or inferring delivery from the saved answer.
        with closing(sqlite3.connect(f"file:{data / 'app.db'}?mode=ro", uri=True)) as db:
            return db.execute(
                "SELECT status, sent_message_id FROM telegram_reply_deliveries "
                "WHERE bot_id = ? AND turn_id = ? AND chat_id = ? ORDER BY part",
                (BOT_ID, turn_id, CHAT_ID),
            ).fetchall()

    @contextmanager
    def run_server(service_port):
        log = tmp_path / "native.log"
        with log.open("a", encoding="utf-8") as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "tests.telegram_cross_client_native_fixture:app",
                 "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
                env={**server_env, "MNERYS_CROSS_CLIENT_FIXTURE_PORT": str(service_port)},
                cwd=tmp_path, stdout=output, stderr=subprocess.STDOUT,
            )
        try:
            def healthy():
                assert process.poll() is None, "Native Gateway exited before health check"
                try:
                    return browser.get("/api/health", timeout=0.5).status_code == 200
                except httpx.TransportError:
                    return False
            _until(healthy, "native Gateway startup", seconds=30)
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)
                pytest.fail("Native acceptance Gateway ignored shutdown")

    def cli(*args, secret=None):
        result = subprocess.run(
            [live_env["entry"], *args], input=secret + "\n" if secret else None,
            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=15,
        )
        assert not secret or secret not in result.stdout + result.stderr
        assert result.returncode == 0, f"Installed CLI failed at {args[0]}"
        return result.stdout

    headers = {"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}
    account = {"username": "telegram-owner-fixture", "password": new_fixture_password()}
    with (
        _loopback_services(
            hold_model=cancel, pause_response=typing, delivery_error=delivery_error, answer=answer,
            unacknowledged=MULTIPART_MIDDLE if multipart else ANSWER,
        ) as (service_port, state),
        httpx.Client(base_url=endpoint, headers=headers, trust_env=False, timeout=8) as browser,
    ):
        with run_server(service_port):
            assert browser.post("/api/auth/setup", json=account).status_code == 200
            assert browser.post("/api/auth/login", json=account).status_code == 200
            credentials = browser.post("/api/tokens", data={"name": "native acceptance", "profile": "chat"})
            assert credentials.status_code == 200
            assert credentials.json()["scopes"] == ["chat"]
            token = credentials.json()["token"]
            assert "verified" in cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
            registered = browser.post("/api/model-endpoints", data={
                "name": "Loopback acceptance provider", "base_url": f"http://127.0.0.1:{service_port}/v1",
                "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
                "shared": "false", "pinned_models": json.dumps([model]),
            })
            assert registered.status_code == 200
            session = browser.post("/api/session", data={
                "name": "Native Telegram turn", "endpoint_id": registered.json()["id"],
                "model": model, "rag": "false", "skip_validation": "true",
            })
            assert session.status_code == 200
            sid = session.json()["id"]
            _until(lambda: browser.get("/api/v1/telegram/links", params={"session_id": sid}).status_code == 200,
                   "native Telegram startup")
            pair = browser.post("/api/v1/telegram/pairing/start", json={"session_id": sid})
            assert pair.status_code == 201
            offer = pair.json()
            code, = parse_qs(urlsplit(offer["start_url"]).query)["start"]
            state.input(31, "/start " + code)
            reply, *_ = _until(lambda: state.snapshot()[0], "synthetic pairing reply")
            assert reply.startswith("Mnerys verification code: ")
            linked = browser.post("/api/v1/telegram/pairing/confirm", json={
                "session_id": sid, "pairing_id": offer["pairing_id"], "verification_code": reply.rsplit(" ", 1)[1],
            })
            assert linked.status_code == 200 and linked.json() == {"session_id": sid, "linked": True}
            linked_at = int(time.time())
            _until(lambda: int(time.time()) > linked_at, "first valid message after pairing", seconds=3)
            replies_prefix = 1
            if with_document:
                state.input(32, UNSUPPORTED_CAPTION, document=("fixture_unsupported", "input.pdf", "application/pdf"))
                _until(lambda: any(reply.startswith(HINT_PREFIX) for reply in state.snapshot()[0][replies_prefix:]),
                       "unsupported file guidance")
                _until(lambda: 33 in state.snapshot()[1], "committed unsupported file cursor")
                assert len(state.snapshot()[0]) == 2
                assert state.snapshot()[2] == [] and state.file_lookups == state.downloads == []
                assert json.loads(cli("turns", "list", "--session", sid, "--json"))["turns"] == []
                assert browser.get(f"/api/v1/sessions/{sid}").json()["history"] == []
                replies_prefix += 1
            if relinked:
                pending = browser.post("/api/v1/telegram/pairing/start", json={"session_id": sid})
                assert pending.status_code == 201
                pending_offer = pending.json()
                pending_start, = parse_qs(urlsplit(pending_offer["start_url"]).query)["start"]
                state.input(32, "/start " + pending_start)
                _until(lambda: len(state.snapshot()[0]) == 2, "second pairing challenge before unlink")
                pending_challenge = state.snapshot()[0][-1]
                assert pending_challenge.startswith("Mnerys verification code: ")
                replies_prefix += 1

            document = (FILE_KEY, "input.txt", "text/plain") if with_document else None
            original = state.input(33, QUESTION, document=document, photo=with_photo)

            if typing:
                _until(lambda: len(state.snapshot()[2]) == 1, "running loopback model")
                _until(state.typing_actions, "native Telegram typing indicator")
                turn, = json.loads(cli("turns", "list", "--session", sid, "--json"))["turns"]
                tid = turn["turn_id"]
                assert turn["status"] == "running"
                assert state.snapshot()[0][replies_prefix:] == []
                # The Bot API sees only the expected typing action and chat
                # route, not prompt text, model output, tool state or IDs.
                assert all(action == {"chat_id": CHAT_ID, "action": "typing"}
                           for action in state.typing_actions())
                state.release_model.set()
                _until(lambda: state.snapshot()[0][replies_prefix:] == [ANSWER], "one final Telegram reply")
                _until(lambda: reply_receipt(tid) == [("sent", replies_prefix + 1)], "final delivery receipt")
                _until(lambda: 34 in state.snapshot()[1], "committed original cursor")
                status = json.loads(cli("turns", "status", tid, "--json"))
                assert (status["turn_id"], status["session_id"], status["status"]) == (tid, sid, "completed")
                web = browser.get(f"/turns/{tid}")
                assert web.status_code == 200 and ANSWER in web.text
                link, = browser.get("/api/v1/telegram/links", params={"session_id": sid}).json()["links"]
                assert link["active"]  # Do not use archival to suppress typing.
                actions = state.typing_actions()
                offset_count = len(state.snapshot()[1])
                # Wait through more than one four-second progress interval
                # while the native connector keeps polling on its own.
                _until(lambda: state.snapshot()[1][offset_count:].count(34) >= 7,
                       "normal polling after completion", seconds=18)
                assert state.typing_actions() == actions
                replies, _, prompts = state.snapshot()
                assert replies[replies_prefix:] == [ANSWER]
                prompt, = prompts
                assert prompt.splitlines()[-1] == QUESTION
                return
            if cancel:
                _until(lambda: len(state.snapshot()[2]) == 1, "running loopback model")
                turn, = json.loads(cli("turns", "list", "--session", sid, "--json"))["turns"]
                tid = turn["turn_id"]
                assert turn["status"] == "running"
                cancel_result = {"turn_id": tid, "status": "cancelled", "effects": "unknown"}
                assert json.loads(cli("turns", "cancel", tid, "--session", sid, "--json")) == cancel_result
                _until(lambda: 34 in state.snapshot()[1], "committed cancelled turn cursor")
                assert state.snapshot()[0][replies_prefix:] == []
            else:
                _until(lambda: state.snapshot()[0][replies_prefix:] == expected_attempts,
                       "original Telegram reply attempts")
                _until(lambda: 34 in state.snapshot()[1], "committed original cursor")
                saved = json.loads(cli("turns", "list", "--session", sid, "--json"))
                turn, = saved["turns"]
                tid = turn["turn_id"]
                assert turn["status"] == "completed"
                if with_photo:
                    initial_history = browser.get(f"/api/v1/sessions/{sid}").json()["history"]
                    photo_ref, = initial_history[0]["metadata"]["attachments"]
                    assert photo_ref["id"] and photo_ref["name"] == "image-attachment.jpg"
                if delivery_error:
                    expected_receipts = (
                        [("sent", replies_prefix + 1), ("unknown", None)] if multipart
                        else [(delivery_error, None)]
                    )
                    _until(lambda: reply_receipt(tid) == expected_receipts,
                           "terminal reply delivery receipt")
                elif relinked:
                    links_url = "/api/v1/telegram/links"
                    old_link, = browser.get(links_url, params={"session_id": sid}).json()["links"]
                    revoked = browser.post("/api/v1/telegram/link/revoke", json={
                        "session_id": sid, "linked_session_id": sid, "chat_id": CHAT_ID,
                        "incarnation_id": old_link["incarnation_id"], "link_id": old_link["link_id"],
                    })
                    assert revoked.status_code == 200 and revoked.json() == {"revoked": True}
                else:
                    archive_url = f"/api/v1/sessions/{sid}/archive"
                    archived = browser.post(archive_url, json={"archived": True})
                    assert archived.status_code == 200 and archived.json()["archived"] is True

        before_restart_poll = len(state.snapshot()[1])
        with run_server(service_port):
            assert browser.post("/api/auth/login", json=account).status_code == 200
            _until(lambda: 34 in state.snapshot()[1][before_restart_poll:], "durable cursor after restart")
            if cancel:
                state.input(34, "/turnstatus", reply_to=original)
                _until(lambda: state.snapshot()[0][replies_prefix:] == [CANCELLED], "Telegram cancellation status")
                _until(lambda: 35 in state.snapshot()[1], "committed cancellation status cursor")
                status = json.loads(cli("turns", "status", tid, "--json"))
                assert (status["turn_id"], status["session_id"], status["status"]) == (tid, sid, "cancelled")
                assert isinstance(status["terminal"], str) and status["terminal"]
                web = browser.get(f"/turns/{tid}")
                assert web.status_code == 200 and tid in web.text and "Cancelled" in web.text
                assert "No completed response is available" in web.text and ANSWER not in web.text
                assert state.snapshot()[0][replies_prefix:] == [CANCELLED]
                assert len(state.snapshot()[2]) == 1
                return

            if delivery_error:
                state.input(34, "/turnstatus", reply_to=original)
                expected = [*expected_attempts, DELIVERY_STATUS[delivery_error]]
                _until(lambda: state.snapshot()[0][replies_prefix:] == expected,
                       "exact original delivery status after restart")
                _until(lambda: 35 in state.snapshot()[1], "committed delivery status cursor")
                if multipart:
                    _until(lambda: state.snapshot()[1][before_restart_poll:].count(35) >= 3,
                           "idle polling after multipart status")
                assert reply_receipt(tid) == expected_receipts
                status = json.loads(cli("turns", "status", tid, "--json"))
                assert (status["turn_id"], status["session_id"], status["status"]) == (tid, sid, "completed")
                web = browser.get(f"/turns/{tid}")
                assert web.status_code == 200 and tid in web.text and answer in web.text
                if multipart:
                    # Telegram transport state and saved text are separate:
                    # the complete answer remains visible to the owner.
                    history = json.loads(cli("sessions", "show", sid, "--json"))["history"]
                    assert history[-1] == {"role": "assistant", "content": answer}
                replies, _, prompts = state.snapshot()
                assert replies[replies_prefix:] == expected
                prompt, = prompts
                assert prompt.splitlines()[-1] == QUESTION
                return

            if relinked:
                assert browser.get(links_url, params={"session_id": sid}).json()["links"] == []
                stale = browser.post("/api/v1/telegram/pairing/confirm", json={
                    "session_id": sid, "pairing_id": pending_offer["pairing_id"],
                    "verification_code": pending_challenge.rsplit(" ", 1)[1],
                })
                assert stale.status_code == 409
                assert browser.get(links_url, params={"session_id": sid}).json()["links"] == []
                pair = browser.post("/api/v1/telegram/pairing/start", json={"session_id": sid})
                assert pair.status_code == 201
                offer = pair.json()
                code, = parse_qs(urlsplit(offer["start_url"]).query)["start"]
                state.input(34, "/start " + code)
                _until(lambda: len(state.snapshot()[0]) == replies_prefix + 2, "fresh pairing challenge")
                challenge = state.snapshot()[0][-1]
                assert challenge.startswith("Mnerys verification code: ")
                linked = browser.post("/api/v1/telegram/pairing/confirm", json={
                    "session_id": sid, "pairing_id": offer["pairing_id"],
                    "verification_code": challenge.rsplit(" ", 1)[1],
                })
                assert linked.status_code == 200 and linked.json() == {"session_id": sid, "linked": True}
                fresh_link, = browser.get(links_url, params={"session_id": sid}).json()["links"]
                assert fresh_link["active"] and fresh_link["link_id"] != old_link["link_id"]
                linked_at = int(time.time())
                _until(lambda: int(time.time()) > linked_at, "first valid message after re-pairing", seconds=3)

                state.input(35, "/turnstatus", reply_to=original)
                # A message older than the current link is silently ignored.
                expected = [ANSWER, challenge]
                _until(lambda: 36 in state.snapshot()[1], "committed old receipt query")
                assert state.snapshot()[0][replies_prefix:] == expected
                assert len(state.snapshot()[2]) == 1
                assert json.loads(cli("turns", "list", "--session", sid, "--json")) == saved
                web = browser.get(f"/turns/{tid}")
                assert web.status_code == 200 and tid in web.text and ANSWER in web.text

                fresh_question = "A different synthetic question after re-pairing"
                fresh = state.input(36, fresh_question)
                expected = [*expected, ANSWER]
                _until(lambda: state.snapshot()[0][replies_prefix:] == expected, "fresh Telegram answer")
                _until(lambda: 37 in state.snapshot()[1], "committed fresh turn cursor")
                state.input(37, "/turnstatus", reply_to=fresh)
                expected = [*expected, CONFIRMATION]
                _until(lambda: state.snapshot()[0][replies_prefix:] == expected, "fresh exact delivery status")
                _until(lambda: 38 in state.snapshot()[1], "committed fresh receipt query")
                rows = json.loads(cli("turns", "list", "--session", sid, "--json"))["turns"]
                fresh_turn, = [row for row in rows if row["turn_id"] != tid]
                assert len(rows) == 2 and fresh_turn["status"] == "completed"
                assert [prompt.splitlines()[-1] for prompt in state.snapshot()[2]] == [QUESTION, fresh_question]
                assert state.snapshot()[0][replies_prefix:] == expected
                return

            assert browser.get(f"/api/v1/sessions/{sid}").json()["session"]["archived"] is True
            state.input(34, "Ordinary text while the pairing is paused")
            state.input(35, "/status", native_command=True)
            _until(lambda: state.snapshot()[0][replies_prefix:] == [ANSWER, PAUSED], "paused link after restart")
            _until(lambda: 36 in state.snapshot()[1], "cursor past both paused updates")
            assert len(state.snapshot()[2]) == 1

            restored = browser.post(archive_url, json={
                "archived": False, "expected_revision": archived.json()["revision"],
            })
            assert restored.status_code == 200 and restored.json()["archived"] is False
            state.input(36, "/turnstatus", reply_to=original)
            _until(lambda: state.snapshot()[0][replies_prefix:] == [ANSWER, PAUSED, CONFIRMATION],
                   "exact original status after restore")
            _until(lambda: 37 in state.snapshot()[1], "committed status cursor")
            web = browser.get(f"/turns/{tid}")
            assert web.status_code == 200 and tid in web.text and ANSWER in web.text
            persisted = browser.get(f"/api/v1/sessions/{sid}").json()
            assert [(item["role"], item["content"]) for item in persisted["history"]] == [
                ("user", QUESTION), ("assistant", ANSWER),
            ]
            if with_document:
                attachment, = persisted["history"][0]["metadata"]["attachments"]
                assert attachment["name"] == "telegram-attachment.txt"
                assert attachment["id"]
                assert TEXT_BODY not in json.dumps(persisted, ensure_ascii=False)
                assert FILE_KEY not in json.dumps(persisted)
                assert UNSUPPORTED_CAPTION not in json.dumps(persisted)
                assert state.file_lookups == [FILE_KEY]
                assert state.downloads == ["/fixture-file/documents/input.txt"]
                messages, = state.model_messages
                assert sum(TEXT_BODY in message["content"] for message in messages
                           if isinstance(message.get("content"), str)) == 1
            if with_photo:
                assert persisted["history"][0]["metadata"]["attachments"] == [photo_ref]
                assert "base64" not in json.dumps(persisted) and PHOTO_KEY not in json.dumps(persisted)
                assert state.file_lookups == [PHOTO_KEY]
                assert state.downloads == ["/fixture-file/" + PHOTO_PATH]
            # The installed CLI projects visible roles and text, not Web attachment metadata.
            assert json.loads(cli("sessions", "show", sid, "--json"))["history"] == [
                {"role": row["role"], "content": row["content"]} for row in persisted["history"]
            ]
            status = json.loads(cli("turns", "status", tid, "--json"))
            assert status["turn_id"] == tid and status["session_id"] == sid and status["status"] == "completed"
            assert json.loads(cli("turns", "list", "--session", sid, "--json")) == saved
            pilot = subprocess.run(
                [wheel_python, "-c", _TUI_PILOT, endpoint, sid, tid, ANSWER],
                env=env, cwd=tmp_path, input=token + "\n", capture_output=True, text=True, timeout=25,
            )
            assert token not in pilot.stdout + pilot.stderr
            assert pilot.returncode == 0, pilot.stderr
            assert state.snapshot()[0][replies_prefix:] == [ANSWER, PAUSED, CONFIRMATION]
            prompt, = state.snapshot()[2]
            if with_photo:
                messages, = state.model_messages
                user_contents = [msg["content"] for msg in messages if msg["role"] == "user"]
                images = [
                    (parts, part)
                    for parts in user_contents if isinstance(parts, list)
                    for part in parts if part["type"] == "image_url"
                ]
                assert len(images) == 1, [
                    [part["type"] for part in entry] if isinstance(entry, list) else type(entry).__name__
                    for entry in user_contents
                ]
                parts, image = images[0]
                assert any(part["type"] == "text" and QUESTION in part["text"].splitlines() for part in parts)
                payload = image["image_url"]["url"]
                prefix = "data:image/jpeg;base64,"
                assert payload.startswith(prefix)
                with Image.open(BytesIO(base64.b64decode(payload[len(prefix):], validate=True))) as clean:
                    clean.load()
                    assert clean.format == "JPEG" and clean.size == (16, 12)
                    assert not clean.getexif()
            else:
                assert prompt.splitlines()[-1] == QUESTION

            # Revocation changes the Telegram route, not the saved conversation.
            # The native chat bearer deliberately lacks browser owner authority.
            link, = browser.get("/api/v1/telegram/links", params={"session_id": sid}).json()["links"]
            assert link["active"] and link["chat_id"] == CHAT_ID
            revoke = {
                "session_id": sid, "linked_session_id": link["session_id"], "chat_id": CHAT_ID,
                "incarnation_id": link["incarnation_id"], "link_id": link["link_id"],
            }
            with httpx.Client(base_url=endpoint, headers=headers, trust_env=False, timeout=8) as terminal:
                denied = terminal.post(
                    "/api/v1/telegram/link/revoke", headers={"Authorization": "Bearer " + token}, json=revoke,
                )
                assert denied.status_code == 403
                assert "signed-in browser owner" in denied.json()["detail"]
            assert browser.get("/api/v1/telegram/links", params={"session_id": sid}).json()["links"] == [link]
            removed = browser.post("/api/v1/telegram/link/revoke", json=revoke)
            assert removed.status_code == 200 and removed.json() == {"revoked": True}
            assert browser.get("/api/v1/telegram/links", params={"session_id": sid}).json()["links"] == []

            state.input(37, "/turnstatus", reply_to=original)
            state.input(38, "Ordinary message from the unlinked chat")
            _until(lambda: 39 in state.snapshot()[1], "cursor past both unlinked messages")
            replies, _, calls = state.snapshot()
            assert replies[replies_prefix:] == [ANSWER, PAUSED, CONFIRMATION]
            assert calls == [prompt]
            if with_photo:
                assert state.file_lookups == [PHOTO_KEY]
                assert state.downloads == ["/fixture-file/" + PHOTO_PATH]
            assert browser.get(f"/api/v1/sessions/{sid}").json()["history"] == persisted["history"]
            assert json.loads(cli("turns", "list", "--session", sid, "--json")) == saved


@pytest.mark.parametrize("scenario", (
    "text", "document", "cancelled", "photo", "unknown", "rejected", "relinked", "multipart",
))
def test_native_telegram_turn_survives_restart_and_opens_in_web_cli_tui(live_env, tmp_path, scenario):
    _exercise_native_telegram(live_env, tmp_path, scenario)


def test_native_telegram_typing_is_ephemeral_and_stops_after_the_final_reply(live_env, tmp_path):
    _exercise_native_telegram(live_env, tmp_path, "typing")
