"""The opt-in runtime completes the actual owner → bot → Gateway → bot path."""
import asyncio
import json
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from core.database import (
    GatewayApproval, GatewayTurn, GatewayTurnEvent, Session, TelegramReplyTarget, TelegramSessionLink,
)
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
PLAIN_DOCUMENT = "A revisão está pronta.\r\nPróxima etapa: café.\r\n"


class NativeUploadPorts(LegacySqlitePorts):
    preprocess_message = chat_helpers.LegacyChatContextPorts.preprocess_message
    append_user_message = chat_helpers.LegacyChatContextPorts.append_user_message
    upload_manifest = chat_helpers.LegacyChatContextPorts.upload_manifest


@pytest.mark.parametrize(
    "attachment_format", [None, "md", "txt", "png", "photo"],
    ids=["text", "document", "plaintext", "image", "photo"],
)
@pytest.mark.asyncio
async def test_enabled_runtime_owner_pairs_sends_and_receives_then_restarts(
    isolated_legacy_session_database, monkeypatch, tmp_path, attachment_format,
):
    from core import database
    from test_gateway_cli_image_uploads import picture

    attach_document = attachment_format is not None
    photo = attachment_format == "photo"
    image_attachment = photo or attachment_format == "png"
    file_suffix = "jpg" if photo else attachment_format or "md"
    image_input_enabled = []
    document = PLAIN_DOCUMENT if attachment_format == "txt" else DOCUMENT
    body = picture("JPEG" if photo else "PNG", metadata=True) if image_attachment else document.encode()
    mime = {
        "jpg": "image/jpeg", "png": "image/png", "txt": "text/plain", "md": "text/markdown",
    }[file_suffix]
    path_suffix = "photos/variant" if photo else f"documents/test.{file_suffix}"
    model_session, manager, engine, _admission, ports, services, persisted = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    with factory.begin() as db:
        row = db.get(Session, model_session.id)
        row.incarnation_id = model_session.incarnation_id = "telegram-runtime-epoch"
        if image_attachment:
            from src import gateway_image_input

            base = "http://127.0.0.1:9/v1"
            db.add(database.ModelEndpoint(id="telegram-vision-fixture", owner="alice", name="Vision fixture", base_url=base))
            row.endpoint_id = model_session.endpoint_id = "telegram-vision-fixture"
            row.endpoint_url = model_session.endpoint_url = base + "/chat/completions"
            row.model = model_session.model = "fixture-image-model"
            monkeypatch.setattr(gateway_image_input, "has_cached_image_input", lambda model, url: (
                bool(image_input_enabled) and model == model_session.model
                and url == model_session.endpoint_url
            ))
    actual_gateway = TurnService()
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.session_manager = manager
    app.state.auth_manager = SimpleNamespace(users={"alice": {"created": 1.0}}, get_privileges=lambda owner: {})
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
    fixture_authorization = "Bearer " + uuid4().hex
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: (
        Principal("alice", "bearer", frozenset({"chat"}))
        if request.headers.get("authorization") == fixture_authorization
        else Principal("alice", "browser")
    ))

    seen_requests, send_messages, wire_updates, prompts = [], [], [], []
    image_guidance = []
    image_hint = (
        "Mnerys did not start an image turn. In the linked Mnerys conversation, "
        "select a registered model with image input enabled, then send the image again."
    )
    lock = Lock()
    downloads, policies = [], []

    def incoming(update_id, text, *, attachment=False, native_command=False, reply_to=None):
        import time

        media = {"text": text}
        if native_command:
            media["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        if attachment and photo:
            media = {"caption": text, "photo": [
                {"file_id": "thumb", "file_unique_id": "thumb-stable", "width": 6, "height": 8, "file_size": 40},
                {"file_id": "file_A", "file_unique_id": "stable_A", "width": 12, "height": 16},
            ]}
        elif attachment:
            media = {"caption": text, "document": {"file_id": "file_A", "file_unique_id": "stable_A",
                                                    "file_name": f"fixture.{file_suffix}", "mime_type": mime,
                                                    "file_size": len(body)}}
        message = {
            "message_id": update_id, "date": int(time.time()) + 1,
            **media,
            "chat": {"id": ACTOR, "type": "private"}, "from": {"id": ACTOR, "is_bot": False},
        }
        if reply_to is not None:
            message["reply_to_message"] = reply_to
        with lock:
            wire_updates.append({"update_id": update_id, "message": message})
        return message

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
                data = {"file_unique_id": "stable_A", "file_path": path_suffix}
                if not photo:
                    data["file_size"] = len(body)
            else:
                assert method == "sendMessage" and payload["chat_id"] == ACTOR
                if payload["text"] == image_hint:
                    from src.telegram_poll_cursor import SqlTelegramPollCursor

                    assert SqlTelegramPollCursor(factory, BOT).read().previous_id == 32
                    image_guidance.append(payload["text"])
                    return 200, b"unconfirmed acknowledgement"
                send_messages.append(payload["text"])
                data = {"chat": {"id": ACTOR}, "message_id": len(send_messages) + 101}
        return 200, json.dumps({"ok": True, "result": data}).encode()

    def fake_download(path, limit):
        assert path.endswith("/" + path_suffix)
        assert limit == (2 * 1024 * 1024 if photo else len(body))
        downloads.append(path)
        return 200, body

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
            offset = 33
            if image_attachment:
                incoming(32, "Unsupported route fixture", attachment=True)
                await until(lambda: ("getUpdates", 33) in seen_requests)
                assert downloads == prompts == [] and len(send_messages) == 1
                assert not any(method == "getFile" for method, _ in seen_requests)
                assert image_guidance == [image_hint]
                image_input_enabled.append(True)
                offset = 34
            original_input = incoming(offset - 1, "Question from the fixture", attachment=attach_document)
            await until(lambda: len(send_messages) == 2)
            await until(lambda: ("getUpdates", offset) in seen_requests)
            await until(delivered)

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sent_before = len(send_messages)
        observed = len(seen_requests)
        connection, task = start()
        await until(lambda: ("getUpdates", offset) in seen_requests[observed:])
        assert len(send_messages) == sent_before == 2
        assert image_guidance == ([image_hint] if image_attachment else [])
        assert send_messages[-1] == "Synthetic delivery confirmed."
        assert len(prompts) == 1
        rows, count = persisted()
        assert count == 2
        assert [row[1] for row in rows] == ["Question from the fixture", "Synthetic delivery confirmed."]
        if attach_document:
            assert len(downloads) == 1
            attachment = json.loads(rows[0][2])["attachments"][0]
            expected_name = f"image-attachment.{file_suffix}" if image_attachment else f"telegram-attachment.{file_suffix}"
            assert attachment["name"] == expected_name
            assert uploader.resolve_upload(attachment["id"], owner="alice") is not None
            assert uploader.resolve_upload(attachment["id"], owner="bob") is None
            if image_attachment:
                parts = prompts[0][-1]["content"]
                assert parts[0]["text"] == "Question from the fixture"
                assert parts[1]["image_url"]["url"].startswith(f"data:{mime};base64,")
                assert "base64" not in rows[0][1] and "base64" not in rows[0][2]
            else:
                assert prompts[0][-1]["content"] == "Question from the fixture"
                context = prompts[0][-2]
                for line in document.splitlines():
                    assert line in context["content"]
                assert context["metadata"]["trusted"] is False
                assert context["metadata"]["tool_gate_untrusted"] is True
            assert policies[0].block_all_tool_calls
            if attachment_format == "txt":
                # The CLI's text-upload contract sees the same owner-scoped
                # attachment and bytes, not a second copy or Bot API details.
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://mnerys.test",
                ) as terminal:
                    imported = await terminal.post(
                        "/api/v1/attachments/text?format=txt",
                        headers={"Content-Type": "text/plain", "Authorization": fixture_authorization},
                        content=body,
                    )
                assert imported.status_code == 201
                assert imported.json() == {"attachment_id": attachment["id"]}
                stored = uploader.resolve_upload(attachment["id"], owner="alice")
                assert stored["mime"] == "text/plain"
                assert Path(stored["path"]).read_bytes() == body
                assert "stable_A" not in rows[0][2] and path_suffix not in rows[0][2]
        else:
            assert downloads == []
        with factory() as db:
            assert db.query(TelegramReplyTarget).one().delivery_status == "sent"
            original_link_id = db.get(TelegramSessionLink, (BOT, ACTOR, ACTOR, 0)).link_id

        # Archive through the shared, authenticated Gateway rather than a
        # database mutation. The exact private link must observe that change.
        archive_url = f"/api/v1/sessions/{model_session.id}/archive"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mnerys.test") as browser:
            archived = await browser.post(archive_url, headers=web, json={"archived": True})
            assert archived.status_code == 200 and archived.json()["archived"] is True
            result = await browser.post("/api/v1/sessions/search", headers=web, json={
                "q": "Synthetic delivery confirmed.", "archived": True,
            })
            assert result.status_code == 200 and result.json()["archived"] is True
            assert [hit["session_id"] for hit in result.json()["results"]] == [model_session.id]

            incoming(offset, "Ignored while archived", attachment=attach_document)
            offset += 1
            await until(lambda: ("getUpdates", offset) in seen_requests)
            assert len(prompts) == 1 and len(send_messages) == 2
            assert len(downloads) == int(attach_document)
            if not attach_document:
                incoming(offset, "/status", native_command=True)
                offset += 1
                await until(lambda: len(send_messages) == 3)
                assert send_messages[-1] == "Telegram link paused: restore the conversation in Mnerys to continue."

            restored = await browser.post(archive_url, headers=web, json={
                "archived": False, "expected_revision": archived.json()["revision"],
            })
            assert restored.status_code == 200 and restored.json()["archived"] is False
            result = await browser.post("/api/v1/sessions/search", headers=web, json={
                "q": "Synthetic delivery confirmed.", "archived": True,
            })
            assert result.json() == {"results": [], "partial": False, "archived": True}
            if not attach_document:
                incoming(offset, "/status", native_command=True)
                offset += 1
                await until(lambda: len(send_messages) == 4)
                assert send_messages[-1] == "This Telegram chat is linked to an active Mnerys conversation."

        await until(lambda: ("getUpdates", offset) in seen_requests)
        assert len(prompts) == 1 and len(send_messages) == (2 if attach_document else 4)
        assert persisted()[1] == 2
        with factory() as db:
            assert db.query(TelegramReplyTarget).count() == 1
            assert db.get(TelegramSessionLink, (BOT, ACTOR, ACTOR, 0)).link_id == original_link_id

        # Exercise actual post-restore text dispatch on the same pairing.
        # The paused update was already acknowledged and must remain absent.
        followup = "New question after restoring"
        sent_before = len(send_messages)
        incoming(offset, followup)
        await until(lambda: len(send_messages) == sent_before + 1)
        await until(lambda: ("getUpdates", offset + 1) in seen_requests)

        def both_replies_committed():
            with factory() as db:
                return db.query(TelegramReplyTarget).filter_by(delivery_status="sent").count() == 2

        await until(both_replies_committed)
        assert send_messages[-1] == "Synthetic delivery confirmed."
        assert len(prompts) == 2
        assert prompts[-1][-1]["content"] == followup
        assert len(downloads) == int(attach_document)
        rows, count = persisted()
        assert count == 4
        assert [row[1] for row in rows] == [
            "Question from the fixture", "Synthetic delivery confirmed.",
            followup, "Synthetic delivery confirmed.",
        ]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mnerys.test") as browser:
            history = await browser.get(f"/api/v1/sessions/{model_session.id}", headers=web)
            assert history.status_code == 200
            transcript = history.json()
            assert transcript["session"]["id"] == model_session.id
            assert transcript["session"]["archived"] is False
            assert transcript["total"] == 4
            assert [(message["role"], message["content"]) for message in transcript["history"][-2:]] == [
                ("user", followup), ("assistant", "Synthetic delivery confirmed."),
            ]
        if not attach_document:
            # Exercise the real opt-in runtime's read-only status after reconnect,
            # through the original message projection written before reconnect.
            replies = len(send_messages)
            incoming(offset + 1, "/turnstatus", native_command=True, reply_to=original_input)
            await until(lambda: len(send_messages) == replies + 1)
            await until(lambda: ("getUpdates", offset + 2) in seen_requests)
            assert send_messages[-1] == "The turn for that message completed. Telegram acknowledged the reply."
            assert len(prompts) == 2
            assert persisted() == (rows, count)
            with factory() as db:
                assert db.query(TelegramReplyTarget).count() == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        agent_runs.stop(model_session.id)
