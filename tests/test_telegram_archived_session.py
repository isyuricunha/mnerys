"""Archived chats are not active Telegram destinations or pairing targets."""

import json
from types import SimpleNamespace

import pytest

from core.database import Session, TelegramSessionLink
from src.gateway_admission import GatewayAdmission, Principal, SessionOwnership
from src.telegram_bot_api import TelegramBotApi
from src.telegram_enrollment import SqlTelegramEnrollment, TelegramEnrollmentDenied
from src.telegram_ingress import read_polled_pairing_claim
from src.telegram_poll import TelegramPollCycle, run_telegram_poll_cycle
from src.telegram_poll_cursor import SqlTelegramPollCursor

from tests.test_telegram_poll import ACTOR, BASE_TIME, BOT, _enroll, _issue, _message, _result, sqlite


def _archived(factory, value):
    with factory.begin() as db:
        db.get(Session, "session").archived = value


def _owner():
    return GatewayAdmission().admit(
        Principal("alice", "browser"), "session", lambda _: SessionOwnership("alice"),
    )


@pytest.mark.asyncio
async def test_archived_telegram_link_drops_updates_without_deleting_the_link(sqlite, monkeypatch):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    key = (ACTOR, ACTOR, None)
    original = enrollment.get(key)
    assert original is not None

    received: list[dict] = []
    launched = []
    batches = [[_message(20)], [_message(21)], []]

    def transport(path, payload):
        assert path.endswith("/getUpdates"), "Archived conversations must not trigger an outbound reply"
        received.append(json.loads(payload))
        return _result({"ok": True, "result": batches.pop(0)})

    def launch(_services, update, **_):
        launched.append(update.update_id)
        return {"replayed": False}

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", launch)
    api = TelegramBotApi(f"{BOT}:synthetic", transport=transport)
    cursor = SqlTelegramPollCursor(sqlite, BOT)
    services = SimpleNamespace(gateway_turn_records=object())

    async def run():
        return await run_telegram_poll_cycle(
            services, api=api, cursor=cursor, enrollment=enrollment,
            load_session=lambda _: None, clock=lambda: BASE_TIME + 1,
        )

    _archived(sqlite, True)
    assert enrollment.get(key) is None
    state = enrollment.link_overview(_owner())
    assert state["pairing_allowed"] is False
    assert state["links"][0]["active"] is False and state["links"][0]["state"] == "archived"
    with sqlite() as db:
        assert db.get(TelegramSessionLink, (BOT, ACTOR, ACTOR, 0)).link_id == original.link_id
    assert await run() == TelegramPollCycle(1, 0, 0, paused=False)

    _archived(sqlite, False)
    assert enrollment.get(key) == original
    state = enrollment.link_overview(_owner())
    assert state["pairing_allowed"] is True
    assert state["links"][0]["active"] is True and state["links"][0]["state"] == "active"
    assert await run() == TelegramPollCycle(1, 1, 0, paused=False)
    assert await run() == TelegramPollCycle(0, 0, 0, paused=False)
    assert launched == [21]
    assert [item.get("offset") for item in received] == [None, 21, 22]


def test_pairing_cannot_begin_claim_or_confirm_while_archived(sqlite):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    owner = _owner()
    offer = enrollment.begin(owner)
    claim = read_polled_pairing_claim(_issue(_message(1, text=f"/start {offer.start_code}")))
    _archived(sqlite, True)
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.begin(owner)
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.claim(claim)

    _archived(sqlite, False)
    pending = enrollment.claim(claim)
    _archived(sqlite, True)
    with pytest.raises(TelegramEnrollmentDenied):
        enrollment.confirm(owner, offer.id, pending.verification_code)

    _archived(sqlite, False)
    assert enrollment.confirm(owner, offer.id, pending.verification_code).session_id == "session"


@pytest.mark.asyncio
async def test_archived_conversation_does_not_export_a_completed_pending_reply(sqlite):
    from core.database import Base, GatewayApproval, GatewayTurn, GatewayTurnEvent
    from core.database import TelegramReplyDelivery, TelegramReplyTarget
    from src.gateway_turn_records import SqlTurnRecords
    from src.telegram_gateway import telegram_turn_key
    from src.telegram_ingress import accept_polled_update
    from src.telegram_reply_delivery import SqlTelegramReplyDelivery
    from src.telegram_reply_target import SqlTelegramReplyTargets, project_telegram_reply_target
    from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch

    with sqlite() as db:
        engine = db.get_bind()
    Base.metadata.create_all(engine, tables=[
        GatewayTurn.__table__, GatewayTurnEvent.__table__, GatewayApproval.__table__,
        TelegramReplyTarget.__table__, TelegramReplyDelivery.__table__,
    ])
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    accepted = accept_polled_update(_issue(_message(80)), bindings=enrollment)
    idem, turn = telegram_turn_key(accepted)
    records = SqlTurnRecords(sqlite, GatewayTurn, GatewayTurnEvent, GatewayApproval)
    records.open_turn(
        owner="alice", session_id="session", incarnation_id="generation", turn_id=turn, idempotency_key=idem,
        project_new=project_telegram_reply_target(accepted, turn),
    )
    records.append_event(turn_id=turn, owner="alice", sequence=1, kind="message.final",
                         payload={"text": "Inert saved reply"})
    records.finalize_turn(turn_id=turn, owner="alice", status="completed")
    sent = []

    def transport(path, payload):
        sent.append(path.rsplit("/", 1)[-1])
        return _result({"ok": True, "result": {"message_id": 99, "chat": {"id": ACTOR}}})

    async def deliver():
        return await run_telegram_reply_batch(
            api=TelegramBotApi(f"{BOT}:synthetic", transport=transport), bindings=enrollment,
            records=records, targets=SqlTelegramReplyTargets(sqlite),
            receipts=SqlTelegramReplyDelivery(sqlite), clock=lambda: BASE_TIME + 2,
        )

    _archived(sqlite, True)
    assert await deliver() == TelegramReplyBatch(1, 0)
    assert sent == []
    with sqlite() as db:
        assert db.get(TelegramReplyTarget, turn).delivery_status == "not_deliverable"
        assert db.get(GatewayTurn, turn).status == "completed"

    _archived(sqlite, False)
    assert await deliver() == TelegramReplyBatch(0, 0)
    assert sent == []
