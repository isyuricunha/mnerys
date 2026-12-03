"""Shared Gateway routing of owner text imports through the native history writer."""
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from core import database
from routes import chat_helpers, gateway_api
from src import agent_runs, turn_service as runtime_module
from src.chat_handler import ChatHandler
from src.gateway_admission import Principal
from src.gateway_turn_records import SqlTurnRecords
from src.gateway_turns import GatewayTurns
from src.turn_service import TurnService
from src.upload_handler import UploadHandler
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database
from test_telegram_runtime_roundtrip import NativeUploadPorts


@pytest.mark.asyncio
async def test_cli_text_attachment_is_native_owner_checked_and_read_only(
    isolated_legacy_session_database, monkeypatch, tmp_path,
):
    session, manager, engine, _, _, configured, persisted = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(chat_helpers, "SessionLocal", factory)
    with factory.begin() as db:
        row = db.get(database.Session, session.id)
        row.incarnation_id = session.incarnation_id = "fixture-upload-epoch"
        row.revision = session.revision = 0

    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.session_manager = manager
    privileges = {}
    app.state.auth_manager = SimpleNamespace(
        users={who: {"created": datetime.now(timezone.utc).timestamp()} for who in ("alice", "bob")},
        get_privileges=lambda _user: privileges,
    )
    app.state.gateway_turn_records = SqlTurnRecords(
        factory, database.GatewayTurn, database.GatewayTurnEvent, database.GatewayApproval,
    )
    turn_service = TurnService()
    app.state.gateway_turns = GatewayTurns(turn_service)
    app.state.turn_service = turn_service
    app.state.chat_context_ports = NativeUploadPorts()
    uploader = UploadHandler(str(tmp_path), str(tmp_path / "uploads"))
    app.state.chat_handler = ChatHandler(manager, None, None, None, None, uploader)
    app.state.chat_processor = configured["chat_processor"]
    app.state.text_persistence = configured["persistence"]
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: Principal(
        request.headers.get("x-fixture-owner"), request.headers.get("x-fixture-client", "bearer"),
        frozenset({"chat"}),
    ))
    seen = []

    async def fake_model(_url, _model, messages, **options):
        seen.append((messages, options["tool_policy"]))
        yield 'data: {"delta":"Fixture received."}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(runtime_module, "stream_agent_loop", fake_model)
    url = "/api/v1/attachments/text?format=md"
    alice = {"x-fixture-owner": "alice"}
    bob = {"x-fixture-owner": "bob"}
    plain = "Fixture file with a few notes."
    mime = {"Content-Type": "text/markdown"}

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            assert (await client.post(url, headers=mime, content=b"one")).status_code == 401
            assert (await client.post(url, headers=mime | alice, content=b"\0")).status_code == 422
            assert (await client.post(url, headers=mime | alice, content=b"z" * 32769)).status_code == 413
            assert (await client.post(url, headers=alice | {"Content-Type": "application/json"}, content=b"{}")).status_code == 415

            upload = await client.post(url, headers=mime | alice, content=plain.encode())
            assert upload.status_code == 201, upload.text
            identifier = upload.json()["attachment_id"]
            assert set(upload.json()) == {"attachment_id"}
            assert uploader.resolve_upload(identifier, owner="bob") is None
            repeat = await client.post(url, headers=mime | alice, content=plain.encode())
            assert repeat.json()["attachment_id"] == identifier

            attempt = {
                "session_id": session.id, "message": "Summarize the attached text.",
                "attachment_ids": [identifier], "profile_id": None,
            }
            foreign_file = await client.post(url, headers=mime | bob, content=b"Another owner")
            denied = await client.post("/api/v1/turns", headers=alice,
                                       json=attempt | {"attachment_ids": [foreign_file.json()["attachment_id"]]})
            assert denied.status_code == 409
            agent_mode = await client.post("/api/v1/turns", headers=alice, json=attempt | {"mode": "agent"})
            assert agent_mode.status_code == 422
            privileges["block_all_models"] = True
            assert (await client.post("/api/v1/turns", headers=alice, json=attempt)).status_code == 403
            privileges.clear()
            assert not seen and persisted()[0] == []
            with factory() as db:
                assert db.query(database.GatewayTurn).count() == 0

            started = await client.post("/api/v1/turns", headers=alice, json=attempt)
            assert started.status_code == 201, started.text
            turn_id = started.json()["turn_id"]
            run = agent_runs.get_matching_run(session.id, turn_id, mode="typed")
            if run and run.task:
                await run.task

            web = alice | {"x-fixture-client": "browser"}
            web_detail = await client.get(f"/api/v1/sessions/{session.id}", headers=web)
            assert web_detail.status_code == 200, web_detail.text
            transcript = web_detail.json()["history"]
            assert [item["content"] for item in transcript] == [attempt["message"], "Fixture received."]
            assert transcript[0]["metadata"]["attachments"][0]["id"] == identifier
            assert transcript[0]["metadata"]["attachments"][0]["name"] == "text-attachment.md"
            assert len(seen) == 1
            messages, policy = seen[0]
            assert messages[-1]["content"] == attempt["message"]
            document = messages[-2]
            assert plain in document["content"] and document["metadata"]["trusted"] is False
            assert document["metadata"]["tool_gate_untrusted"] is True
            assert policy.block_all_tool_calls
            privileges["max_messages_per_day"] = 1
            capped = await client.post("/api/v1/turns", headers=alice, json=attempt)
            assert capped.status_code == 429
            assert len(seen) == 1 and len(persisted()[0]) == 2
    finally:
        agent_runs.stop(session.id)
