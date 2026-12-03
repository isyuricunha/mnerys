"""The opt-in runtime completes the actual owner → bot → Gateway → bot path."""
import asyncio
import json
from threading import Lock
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from core.database import GatewayApproval, GatewayTurn, GatewayTurnEvent, Session, TelegramReplyTarget
from routes import chat_helpers, gateway_api
from src.chat_handler import ChatHandler
from src.upload_handler import UploadHandler
from src import agent_runs, turn_service as runtime_module
from src.gateway_admission import Principal
from src.gateway_turn_records import SqlTurnRecords
from src.gateway_turns import GatewayTurns
from src.telegram_bot_api import TelegramBotApi
from src.telegram_runtime import TelegramRuntime
from src.turn_service import TurnService
from test_mnerys_gateway_text_sqlite_integration import LegacySqlitePorts, isolated_legacy_session_database


BOT = 875121
ACTOR = (1 << 40) + 99
DOCUMENT = "The garden has six lavender plants.\n"
FILE_SIZE = len(DOCUMENT.encode())


class NativeUploadPorts(LegacySqlitePorts):
    preprocess_message = chat_helpers.LegacyChatContextPorts.preprocess_message
    append_user_message = chat_helpers.LegacyChatContextPorts.append_user_message
    upload_manifest = chat_helpers.LegacyChatContextPorts.upload_manifest


@pytest.mark.parametrize("attach_document", [False, True], ids=["text", "document"])
@pytest.mark.asyncio
async def test_enabled_runtime_owner_pairs_sends_and_receives_then_restarts(
    isolated_legacy_session_database, monkeypatch, tmp_path, attach_document,
):
    model_session, manager, engine, _admission, ports, services, persisted = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.get(Session, model_session.id).incarnation_id = "telegram-runtime-epoch"
    model_session.incarnation_id = "telegram-runtime-epoch"
    actual_gateway = TurnService()
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.session_manager = manager
    app.state.auth_manager = SimpleNamespace(users={"alice": {}}, get_privileges=lambda owner: {})
    app.state.gateway_turn_records = SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)
    app.state.gateway_turns = GatewayTurns(actual_gateway)
    app.state.turn_service = actual_gateway
    app.state.chat_context_ports = ports
    app.state.chat_handler = services["chat_handler"]
    uploader = None
    if attach_document:
        uploader = UploadHandler(str(tmp_path), str(tmp_path / "uploads"))
        app.state.chat_context_ports = NativeUploadPorts()
        app.state.chat_handler = ChatHandler(manager, None, None, None, None, uploader)
    app.state.chat_processor = services["chat_processor"]
    app.state.text_persistence = services["persistence"]
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda _req: Principal("alice", "browser"))

    seen_requests, send_messages, wire_updates, prompts = [], [], [], []
    lock = Lock()
    downloads, policies = [], []

    def incoming(update_id, text, *, attachment=False):
        import time

        with lock:
            wire_updates.append({"update_id": update_id, "message": {
                "message_id": update_id, "date": int(time.time()) + 1,
                **({"caption": text, "document": {"file_id": "file_A", "file_unique_id": "stable_A",
                                                  "file_name": "fixture.md", "mime_type": "text/markdown",
                                                  "file_size": FILE_SIZE}} if attachment else {"text": text}),
                "chat": {"id": ACTOR, "type": "private"}, "from": {"id": ACTOR, "is_bot": False},
            }})

    def fake_api(path, raw):
        payload = json.loads(raw)
        method = path.rsplit("/", 1)[-1]
        with lock:
            seen_requests.append((method, payload.get("offset")))
            if method == "getMe":
                data = {"id": BOT, "is_bot": True, "username": "mnerys_runtime_bot"}
            elif method == "getWebhookInfo":
                data = {"url": ""}
            elif method == "getUpdates":
                data = [row for row in wire_updates if row["update_id"] >= payload.get("offset", 0)]
            elif method == "getFile":
                assert payload == {"file_id": "file_A"}
                data = {"file_unique_id": "stable_A", "file_path": "documents/test.md", "file_size": FILE_SIZE}
            else:
                assert method == "sendMessage" and payload["chat_id"] == ACTOR
                send_messages.append(payload["text"])
                data = {"chat": {"id": ACTOR}, "message_id": len(send_messages) + 101}
        return 200, json.dumps({"ok": True, "result": data}).encode()

    def fake_download(path, limit):
        assert path.endswith("/documents/test.md")
        assert limit == FILE_SIZE
        downloads.append(path)
        return 200, DOCUMENT.encode()

    async def fake_model(_url, _model, messages, **_options):
        prompts.append(messages)
        policies.append(_options["tool_policy"])
        yield 'data: {"delta":"Synthetic delivery confirmed."}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(runtime_module, "stream_agent_loop", fake_model)

    def start():
        connection = TelegramRuntime(
            app.state, factory, manager.get_session, TelegramBotApi(f"{BOT}:fixture-token", transport=fake_api, download_transport=fake_download),
        )
        app.state.telegram_runtime = connection
        return connection, asyncio.create_task(connection.run())

    async def until(condition):
        for _ in range(350):
            if condition():
                return
            await asyncio.sleep(0.02)
        pytest.fail("Telegram runtime did not reach the expected state")

    def delivered():
        with factory() as db:
            target = db.query(TelegramReplyTarget).one_or_none()
            return target is not None and target.delivery_status == "sent"

    connection, task = start()
    try:
        await until(lambda: connection.username is not None)
        web = {"Origin": "http://mnerys.test", "Sec-Fetch-Site": "same-origin"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mnerys.test") as browser:
            paired = await browser.post("/api/v1/telegram/pairing/start", headers=web, json={"session_id": model_session.id})
            assert paired.status_code == 201
            data = paired.json()
            incoming(31, "/start " + data["start_url"].split("?start=")[1])
            await until(lambda: bool(send_messages))
            assert send_messages[0].startswith("Mnerys verification code: ")
            verifier = send_messages[0].rsplit(" ", 1)[1]
            linked = await browser.post("/api/v1/telegram/pairing/confirm", headers=web, json={
                "session_id": model_session.id, "pairing_id": data["pairing_id"], "verification_code": verifier,
            })
            assert linked.status_code == 200
            incoming(32, "Question from the fixture", attachment=attach_document)
            await until(lambda: len(send_messages) == 2)
            await until(lambda: ("getUpdates", 33) in seen_requests)
            await until(delivered)

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sent_before = len(send_messages)
        observed = len(seen_requests)
        connection, task = start()
        await until(lambda: ("getUpdates", 33) in seen_requests[observed:])
        assert len(send_messages) == sent_before == 2
        assert send_messages[-1] == "Synthetic delivery confirmed."
        assert len(prompts) == 1
        rows, count = persisted()
        assert count == 2
        assert [row[1] for row in rows] == ["Question from the fixture", "Synthetic delivery confirmed."]
        if attach_document:
            assert len(downloads) == 1
            attachment = json.loads(rows[0][2])["attachments"][0]
            assert attachment["name"] == "telegram-attachment.md"
            assert uploader.resolve_upload(attachment["id"], owner="alice") is not None
            assert uploader.resolve_upload(attachment["id"], owner="bob") is None
            assert prompts[0][-1]["content"] == "Question from the fixture"
            context = prompts[0][-2]
            assert DOCUMENT.strip() in context["content"]
            assert context["metadata"]["trusted"] is False
            assert context["metadata"]["tool_gate_untrusted"] is True
            assert policies[0].block_all_tool_calls
        else:
            assert downloads == []
        with factory() as db:
            assert db.query(TelegramReplyTarget).one().delivery_status == "sent"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        agent_runs.stop(model_session.id)
