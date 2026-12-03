"""Gateway vision chat persists a caption/reference and keeps image bytes private."""

import base64
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
from PIL import Image
import pytest
from sqlalchemy.orm import sessionmaker

from core import database
from routes import chat_helpers, gateway_api, session_routes
from routes.history import history_routes
from src import agent_runs, gateway_image_input, turn_service as runtime_module
from src.chat_handler import ChatHandler
from src.gateway_admission import Principal
from src.gateway_turn_records import SqlTurnRecords
from src.gateway_turns import GatewayTurns
from src.turn_service import TurnService
from src.upload_handler import UploadHandler
from test_gateway_cli_image_uploads import picture
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database
from test_telegram_runtime_roundtrip import NativeUploadPorts


@pytest.mark.asyncio
async def test_cli_image_uses_exact_vision_route_and_web_reference(
    isolated_legacy_session_database, monkeypatch, tmp_path,
):
    session, manager, engine, _, _, configured, persisted = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(chat_helpers, "SessionLocal", factory)
    monkeypatch.setattr(history_routes, "SessionLocal", factory)
    monkeypatch.setattr(session_routes, "SessionLocal", factory)
    base = "http://127.0.0.1:9/v1"
    selected_url, model = base + "/chat/completions", "fixture-vision"
    with factory.begin() as db:
        db.add(database.ModelEndpoint(id="fixture-route", owner="alice", name="Fixture", base_url=base))
        row = db.get(database.Session, session.id)
        row.incarnation_id = session.incarnation_id = "image-fixture-epoch"
        row.revision = session.revision = 0
        row.endpoint_id = session.endpoint_id = "fixture-route"
        row.endpoint_url = session.endpoint_url = selected_url
        row.model = session.model = model

    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.session_manager = manager
    app.state.auth_manager = SimpleNamespace(
        users={who: {"created": datetime.now(timezone.utc).timestamp()} for who in ("alice", "bob")},
        get_privileges=lambda _user: {},
    )
    app.state.gateway_turn_records = SqlTurnRecords(
        factory, database.GatewayTurn, database.GatewayTurnEvent, database.GatewayApproval,
    )
    app.state.turn_service = TurnService()
    app.state.gateway_turns = GatewayTurns(app.state.turn_service)
    app.state.chat_context_ports = NativeUploadPorts()
    uploader = UploadHandler(str(tmp_path), str(tmp_path / "uploads"))
    app.state.chat_handler = ChatHandler(manager, None, None, None, None, uploader)
    app.state.chat_processor = configured["chat_processor"]
    app.state.text_persistence = configured["persistence"]
    def principal(request):
        return Principal(request.headers.get("x-fixture-owner"), request.headers.get("x-fixture-client", "bearer"),
                         frozenset({"chat"}))

    monkeypatch.setattr(gateway_api, "principal_for_chat_request", principal)
    monkeypatch.setattr(session_routes, "principal_for_chat_request", principal)
    app.include_router(history_routes.setup_history_routes(manager, uploader))
    capabilities = []

    def supports(asked_model, url):
        assert (asked_model, url) == (model, selected_url)
        return bool(capabilities)

    monkeypatch.setattr(gateway_image_input, "has_cached_image_input", supports)
    seen = []

    async def fake_model(url, asked_model, messages, **options):
        seen.append((url, asked_model, messages, options))
        yield 'data: {"delta":"Fixture saw the image."}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(runtime_module, "stream_agent_loop", fake_model)
    alice = {"x-fixture-owner": "alice"}
    bob = {"x-fixture-owner": "bob"}
    path = f"/api/v1/sessions/{session.id}/image-input"
    uploads = "/api/v1/attachments/image?format=png"
    headers = {"content-type": "image/png"}
    payload = picture("PNG", metadata=True)
    prompt = "Describe this fixture image."

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            accepted = await client.post(uploads, headers=headers | alice, content=payload)
            foreign = await client.post(uploads, headers=headers | bob, content=payload)
            assert accepted.status_code == foreign.status_code == 201
            aid, other_id = accepted.json()["attachment_id"], foreign.json()["attachment_id"]
            request = {"session_id": session.id, "message": prompt, "image_attachment_id": aid}
            turns = "/api/v1/turns"
            assert (await client.get(path, headers=alice)).status_code == 422
            assert (await client.post(turns, headers=alice, json=request)).status_code == 422
            capabilities.append(True)
            assert (await client.get(path, headers=alice)).json()["image_input"] is True
            assert (await client.get(path, headers=bob)).status_code == 404
            assert (await client.post(turns, headers=alice, json=request | {"mode":"agent"})).status_code == 422
            foreign_rejected = await client.post(turns, headers=alice, json=request | {"image_attachment_id": other_id})
            assert foreign_rejected.status_code == 409
            with factory.begin() as db:
                db.get(database.ModelEndpoint, "fixture-route").is_enabled = False
            assert (await client.post(turns, headers=alice, json=request)).status_code == 409
            with factory.begin() as db:
                db.get(database.ModelEndpoint, "fixture-route").is_enabled = True
                assert db.query(database.GatewayTurn).count() == 0
            assert not seen and persisted()[0] == []

            started = await client.post(turns, headers=alice, json=request)
            assert started.status_code == 201, started.text
            turn_id = started.json()["turn_id"]
            run = agent_runs.get_matching_run(session.id, turn_id, mode="typed")
            if run and run.task:
                await run.task
            assert len(seen) == 1
            url, used_model, messages, options = seen[0]
            assert (url, used_model) == (selected_url, model)
            assert options["tool_policy"].block_all_tool_calls and not options.get("fallbacks")
            parts = messages[-1]["content"]
            assert parts[0] == {"type": "text", "text": prompt}
            data_url = parts[1]["image_url"]["url"]
            assert data_url.startswith("data:image/png;base64,")
            with Image.open(BytesIO(base64.b64decode(data_url.split(",")[1]))) as image:
                assert image.size == (12, 16) and "Comment" not in image.info

            web = alice | {"x-fixture-client": "browser"}
            transcript = await client.get(f"/api/v1/sessions/{session.id}", headers=web)
            assert transcript.status_code == 200
            history = transcript.json()["history"]
            assert [item["content"] for item in history] == [prompt, "Fixture saw the image."]
            assert history[0]["metadata"]["attachments"][0]["id"] == aid
            assert history[0]["metadata"]["attachments"][0]["mime"] == "image/png"
            assert "base64" not in transcript.text and "fixture-epoch" not in transcript.text
            display = await client.get(f"/api/history/{session.id}?limit=10", headers=web)
            assert display.status_code == 200, display.text
            assert display.json()["history"][0]["metadata"]["attachments"][0]["id"] == aid
            assert [item["content"] for item in display.json()["history"]] == [prompt, "Fixture saw the image."]
            assert "base64" not in display.text
    finally:
        agent_runs.stop(session.id)



def test_vision_preflight_requires_exact_cached_model_metadata(monkeypatch):
    from src import model_metadata

    def catalog(providers, model):
        if "openai" in providers and model == "exact-model":
            return {"modalities": {"input": ["text", "image"], "output": ["text"]}}
        return None

    monkeypatch.setattr(model_metadata._cache, "lookup", catalog)
    monkeypatch.setattr(model_metadata, "model_overrides", lambda: SimpleNamespace(overrides_for=lambda *_args: {}))
    assert gateway_image_input.has_cached_image_input("exact-model", "https://api.openai.com/v1/chat/completions")
    assert not gateway_image_input.has_cached_image_input("model-name-vl", "https://api.openai.com/v1/chat/completions")
    assert not gateway_image_input.has_cached_image_input("exact-model", "http://127.0.0.1:9/v1/chat/completions")
    assert not gateway_image_input.has_cached_image_input("exact-model", "https://api.openai.com.example.org/v1/chat/completions")
    assert not gateway_image_input.has_cached_image_input("exact-model", "https://proxy.example.org/v1/messages")
    assert not gateway_image_input.has_cached_image_input("exact-model", "http://api.openai.com/v1/chat/completions")
    assert not gateway_image_input.has_cached_image_input("exact-model", "https://api.openai.com:4242/v1/chat/completions")
    assert not gateway_image_input.has_cached_image_input("exact-model", "https://api.openai.com/proxy/chat/completions")
