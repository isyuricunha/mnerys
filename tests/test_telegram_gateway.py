"""The accepted private Telegram message uses the same durable Gateway as CLI."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from core.database import GatewayApproval, GatewayTurn, GatewayTurnEvent
from routes import gateway_api
from src import agent_runs, turn_service as runtime
from src.agent_profiles import AgentProfileStore
from src.gateway_admission import AdmissionDenied, Principal
from src.gateway_turn_records import SqlTurnRecords
from src.gateway_turns import GatewayTurns
from src.telegram_bot_api import TelegramBotApi
from src.telegram_enrollment import SqlTelegramEnrollment
from src.telegram_gateway import start_linked_telegram_text
from src.telegram_ingress import (
    TelegramBinding, TelegramIngressDenied, accept_telegram_update, read_telegram_pairing_claim,
)
from src.telegram_reply_delivery import SqlTelegramReplyDelivery, TelegramReplyResult, deliver_completed_telegram_reply
from src.telegram_reply_target import SqlTelegramReplyTargets
from src.turn_service import TurnService
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


BOT = 10904
ACTOR = (1 << 40) + 96
SECRET = "synthetic-webhook-secret"
WHEN = 100_000


def _raw(content, *, update_id=22, date=WHEN + 1):
    return {"update_id": update_id, "message": {
        "message_id": 5, "date": date, "from": {"id": ACTOR, "is_bot": False},
        "chat": {"id": ACTOR, "type": "private"}, "text": content,
    }}


def _accept(raw, links):
    return accept_telegram_update(raw, bot_id=BOT, presented_secret=SECRET,
                                  configured_secret=SECRET, bindings=links)


@pytest.mark.asyncio
async def test_telegram_and_cli_share_saved_history_and_duplicate_does_not_interrupt(
    isolated_legacy_session_database, monkeypatch, tmp_path,
):
    session, manager, engine, owner_proof, ports, kwargs, persisted = isolated_legacy_session_database
    session.incarnation_id = "test-telegram-epoch"
    factory = sessionmaker(bind=engine)
    from core.database import Session

    with factory.begin() as db:
        db.get(Session, session.id).incarnation_id = session.incarnation_id
    links = SqlTelegramEnrollment(factory, BOT, clock=lambda: WHEN)
    offer = links.begin(owner_proof)
    claim = read_telegram_pairing_claim(
        _raw("/start " + offer.start_code), bot_id=BOT,
        presented_secret=SECRET, configured_secret=SECRET,
    )
    links.confirm(owner_proof, offer.id, links.claim(claim).verification_code)
    accepted = _accept(_raw("A Telegram request"), links)
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    AgentProfileStore(tmp_path).put("alice", "private", "Private", {"SOUL.md": "NEVER DELEGATE"}, make_default=True)
    allow_completion = asyncio.Event()
    prompts = []

    async def model(_url, _model, messages, **_options):
        prompts.append(messages)
        if len(prompts) == 1:
            await allow_completion.wait()
        answer = "Shared Telegram answer" if len(prompts) == 1 else "CLI follow-up answer"
        yield 'data: {"delta":"' + answer + '"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(runtime, "stream_agent_loop", model)
    records = SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)
    turn_runtime = TurnService()
    app = FastAPI()
    app.include_router(gateway_api.router)
    state = app.state
    state.session_manager = manager
    state.auth_manager = SimpleNamespace(users={"alice": {}}, get_privileges=lambda owner: {})
    state.gateway_turn_records = records
    state.gateway_turns = GatewayTurns(turn_runtime)
    state.turn_service = turn_runtime
    state.chat_context_ports = ports
    state.chat_processor = kwargs["chat_processor"]
    state.chat_handler = kwargs["chat_handler"]
    state.text_persistence = kwargs["persistence"]
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda _req: Principal(
        "alice", "bearer", frozenset({"chat"}),
    ))

    def deliver(update, bindings=links):
        return start_linked_telegram_text(
            state, update, bot_id=BOT, bindings=bindings, load_session=manager.get_session, now=WHEN + 1,
        )

    async def wait_for_terminal(turn_id):
        for _ in range(150):
            record = records.read_turn(turn_id=turn_id, owner="alice")
            if record["status"] != "running" and not agent_runs.is_active(session.id):
                return record["status"]
            await asyncio.sleep(0.01)
        pytest.fail("Turn did not complete")

    try:
        first = deliver(accepted)
        replay = deliver(accepted)
        assert replay["turn_id"] == first["turn_id"] and replay["replayed"] is True
        with pytest.raises(AdmissionDenied, match="active turn"):
            deliver(_accept(_raw("A separate message", update_id=23), links))
        assert agent_runs.is_active(session.id)
        allow_completion.set()
        assert await wait_for_terminal(first["turn_id"]) == "completed"
        posted = []

        def fake_telegram_post(path, body):
            assert path.endswith("/sendMessage")
            posted.append(json.loads(body))
            return 200, json.dumps({"ok": True, "result": {"chat": {"id": ACTOR}, "message_id": 8}}).encode()

        reply = deliver_completed_telegram_reply(
            first["turn_id"], api=TelegramBotApi(f"{BOT}:synthetic", transport=fake_telegram_post),
            bindings=SqlTelegramEnrollment(factory, BOT), records=records,
            targets=SqlTelegramReplyTargets(factory), receipts=SqlTelegramReplyDelivery(factory), now=WHEN + 1,
        )
        assert reply == TelegramReplyResult("sent", 1)
        assert [item["text"] for item in posted] == ["Shared Telegram answer"]
        # A new store/manager connection can fetch the stable receipt without
        # replaying the prompt. The exact same Gateway supplies CLI history.
        assert deliver(accepted, SqlTelegramEnrollment(factory, BOT))["status"] == "completed"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as cli:
            events = await cli.get(f"/api/v1/turns/{first['turn_id']}/events")
            assert events.status_code == 200 and "Shared Telegram answer" in events.text
            response = await cli.post("/api/v1/turns", json={"session_id": session.id, "message": "CLI continues"})
            assert response.status_code == 201
            assert await wait_for_terminal(response.json()["turn_id"]) == "completed"
        assert len(prompts) == 2
        assert "Shared Telegram answer" in repr(prompts[-1])
        assert "NEVER DELEGATE" not in repr(prompts)
        rows, count = persisted()
        assert count == 4
        assert [row[1] for row in rows] == [
            "A Telegram request", "Shared Telegram answer", "CLI continues", "CLI follow-up answer",
        ]
        next_update = _accept(_raw("Must not run", update_id=24), links)
        state.auth_manager.get_privileges = lambda owner: {"allowed_models": ["another-model"]}
        with pytest.raises(AdmissionDenied) as model_blocked:
            deliver(next_update)
        assert model_blocked.value.status_code == 403
        monkeypatch.setattr("routes.chat_helpers.SessionLocal", factory)
        state.auth_manager.get_privileges = lambda owner: {"max_messages_per_day": 2}
        with pytest.raises(AdmissionDenied) as quota:
            deliver(next_update)
        assert quota.value.status_code == 429
        state.auth_manager.users.clear()
        with pytest.raises(AdmissionDenied, match="no longer active"):
            deliver(next_update)
        assert len(prompts) == 2
    finally:
        allow_completion.set()
        agent_runs.stop(session.id)


def test_telegram_rejects_plain_objects_wrong_generation_old_dates_and_callbacks():
    active = TelegramBinding("alice", "one", "epoch", WHEN, "a" * 32)
    address = (ACTOR, ACTOR, None)
    links = {address: active}
    accepted = _accept(_raw("A good request"), links)
    state = SimpleNamespace(auth_manager=SimpleNamespace(users={"alice": {}}, get_privileges=lambda owner: {}))
    session = SimpleNamespace(id="one", owner="alice", incarnation_id="epoch", model="fixture")

    def deliver(update, *, current=links, loaded=session, bot=BOT, now=WHEN + 1):
        return start_linked_telegram_text(
            state, update, bot_id=bot, bindings=current, load_session=lambda _: loaded, now=now,
        )

    assert "A good request" not in repr(accepted)
    with pytest.raises(TelegramIngressDenied):
        deliver(replace(accepted, content="Changed by an untrusted adapter"))
    with pytest.raises(AdmissionDenied, match="text delivery"):
        deliver(accepted, bot=BOT + 1)
    with pytest.raises(AdmissionDenied, match="delivery window"):
        deliver(accepted, now=WHEN + 100_000)
    with pytest.raises(AdmissionDenied, match="current private link"):
        deliver(_accept(_raw("Before link", date=WHEN), links))
    with pytest.raises(AdmissionDenied, match="current private link"):
        deliver(accepted, current={address: replace(active, link_id="b" * 32)})
    with pytest.raises(AdmissionDenied, match="session is no longer"):
        deliver(accepted, loaded=SimpleNamespace(id="one", owner="bob", incarnation_id="epoch"))
    with pytest.raises(AdmissionDenied, match="durable turn records"):
        deliver(accepted)
    callback = _accept({"update_id": 23, "callback_query": {
        "from": {"id": ACTOR, "is_bot": False}, "id": "callback", "data": "untrusted",
        "message": _raw("Approval card")["message"],
    }}, links)
    with pytest.raises(AdmissionDenied, match="text delivery"):
        deliver(callback)
