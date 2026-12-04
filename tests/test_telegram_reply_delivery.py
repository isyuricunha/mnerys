"""Final text delivery and lost acknowledgements against durable local SQL."""
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base, GatewayApproval, GatewayTurn, GatewayTurnEvent, TelegramReplyDelivery, TelegramReplyTarget
from src.gateway_admission import AdmissionDenied
from src.gateway_turn_records import SqlTurnRecords
from src.telegram_bot_api import TelegramBotApi
from src.telegram_gateway import telegram_turn_key
from src.telegram_ingress import TelegramBinding, accept_telegram_update
from src.telegram_reply_delivery import SqlTelegramReplyDelivery, TelegramReplyResult, deliver_completed_telegram_reply
from src.telegram_reply_target import SqlTelegramReplyTargets, project_telegram_reply_target


CHAT = 1213
SECRET = "fixture-hook-token"
BOT = 1262
NOW = 100_000


@pytest.fixture
def transport(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "delivery.sqlite"))
    Base.metadata.create_all(engine, tables=[
        GatewayTurn.__table__, GatewayTurnEvent.__table__, GatewayApproval.__table__,
        TelegramReplyDelivery.__table__, TelegramReplyTarget.__table__,
    ])
    factory = sessionmaker(bind=engine)
    try:
        yield factory, SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)
    finally:
        engine.dispose()


def _update(*, generation="a" * 32, update_id=1):
    bindings = {(CHAT, CHAT, None): TelegramBinding("alice", "chat", "epoch", NOW - 10, generation)}
    raw = {"update_id": update_id, "message": {
        "message_id": 2, "date": NOW - 1, "from": {"id": CHAT, "is_bot": False},
        "chat": {"id": CHAT, "type": "private"}, "text": "Synthetic question",
    }}
    return accept_telegram_update(raw, bot_id=BOT, presented_secret=SECRET, configured_secret=SECRET,
                                  bindings=bindings), bindings


def _record(records, update, text, *, status="completed"):
    idem, turn = telegram_turn_key(update)
    records.open_turn(
        owner="alice", session_id="chat", incarnation_id="epoch", turn_id=turn, idempotency_key=idem,
        project_new=project_telegram_reply_target(update, turn),
    )
    records.append_event(turn_id=turn, owner="alice", sequence=1, kind="tool.result",
                         payload={"text": "Do not forward tool details"})
    records.append_event(turn_id=turn, owner="alice", sequence=2, kind="message.delta",
                         payload={"text": "Do not forward partial text"})
    records.append_event(turn_id=turn, owner="alice", sequence=3, kind="message.final", payload={"text": text})
    if status != "running":
        records.finalize_turn(turn_id=turn, owner="alice", status=status)
    return turn


def _response(posted, *, chat_id=CHAT):
    message = {"ok": True, "result": {"chat": {"id": chat_id}, "message_id": posted + 55}}
    return 200, json.dumps(message).encode()


def test_only_committed_final_text_is_sent_and_restart_does_not_repeat_it(transport):
    factory, records = transport
    update, bindings = _update()
    text = "First\n" + "🐈" * 3500 + "\nLast"
    turn = _record(records, update, text)
    sent = []

    def post(path, body):
        assert path.endswith("/sendMessage")
        sent.append(json.loads(body))
        return _response(len(sent))

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)
    for _ in range(2):
        result = deliver_completed_telegram_reply(
            turn, api=api, bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory), now=NOW,
        )
        assert result == TelegramReplyResult("sent", 2)

    assert len(sent) == 2 and "".join(item["text"] for item in sent) == text
    assert all(item["chat_id"] == CHAT for item in sent)
    assert all("parse_mode" not in item for item in sent)
    with factory() as db:
        row = db.get(TelegramReplyDelivery, (BOT, turn, 0))
        assert row.chat_id == CHAT and row.sent_message_id == 56 and row.status == "sent"
    _replacement, rebound = _update(generation="b" * 32)
    with pytest.raises(AdmissionDenied, match="current private link"):
        deliver_completed_telegram_reply(
            turn, api=api, bindings=rebound, records=records, targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory), now=NOW,
        )
    assert len(sent) == 2


def test_timeout_is_unknown_and_never_retried_after_restart(transport):
    factory, records = transport
    update, bindings = _update()
    turn = _record(records, update, "Possibly sent")
    calls = []

    def post(path, body):
        calls.append(body)
        raise TimeoutError("Lost acknowledgement")

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)
    for _ in range(2):
        result = deliver_completed_telegram_reply(
            turn, api=api, bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory), now=NOW,
        )
        assert result == TelegramReplyResult("unknown")
    assert len(calls) == 1
    with factory() as db:
        row = db.get(TelegramReplyDelivery, (BOT, turn, 0))
        assert row.status == "unknown" and row.sent_message_id is None


def test_no_transcript_delivery_before_completion_or_after_revocation(transport):
    factory, records = transport
    update, bindings = _update()
    turn = _record(records, update, "Never send this yet", status="running")
    api = TelegramBotApi(f"{BOT}:synthetic", transport=lambda *_: pytest.fail("Must not send"))

    assert deliver_completed_telegram_reply(
        turn, api=api, bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
        receipts=SqlTelegramReplyDelivery(factory), now=NOW,
    ) == TelegramReplyResult("pending")
    records.finalize_turn(turn_id=turn, owner="alice", status="awaiting_approval")
    assert deliver_completed_telegram_reply(
        turn, api=api, bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
        receipts=SqlTelegramReplyDelivery(factory), now=NOW,
    ) == TelegramReplyResult("not_deliverable")
    with pytest.raises(AdmissionDenied, match="current private link"):
        deliver_completed_telegram_reply(
            turn, api=api, bindings={}, records=records, targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory), now=NOW,
        )


def test_reserved_before_process_loss_is_not_permitted_a_second_attempt(transport):
    factory, records = transport
    update, bindings = _update()
    turn = _record(records, update, "Reply after loss")
    state = SqlTelegramReplyDelivery(factory)
    assert state.reserve((BOT, turn, 0), update.binding.link_id, CHAT, now=NOW - 61) is None
    api = TelegramBotApi(f"{BOT}:synthetic", transport=lambda *_: pytest.fail("Attempt already reserved"))
    assert deliver_completed_telegram_reply(
        turn, api=api, bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
        receipts=SqlTelegramReplyDelivery(factory), now=NOW,
    ) == TelegramReplyResult("unknown")


def test_turn_and_reply_target_are_atomic_and_no_raw_message_is_saved(transport):
    factory, records = transport
    update, _ = _update()
    idem, turn = telegram_turn_key(update)
    project = project_telegram_reply_target(update, turn)

    def rolled_back_projection(db):
        project(db)
        db.flush()
        raise RuntimeError("Synthetic failure before committing")

    with pytest.raises(RuntimeError, match="Synthetic failure"):
        records.open_turn(
            owner="alice", session_id="chat", incarnation_id="epoch", turn_id=turn, idempotency_key=idem,
            project_new=rolled_back_projection,
        )
    targets = SqlTelegramReplyTargets(factory)
    assert targets.get(turn) is None
    assert records.read_turn(turn_id=turn, owner="alice") is None

    _record(records, update, "Final response illustration")
    restored = SqlTelegramReplyTargets(factory).get(turn)
    assert restored.turn_id == turn and restored.chat_id == CHAT
    assert restored.link_id == update.binding.link_id
    assert set(vars(restored)) == {"turn_id", "bot_id", "update_id", "chat_id", "message_date", "link_id"}
    assert update.content not in repr(restored)


@pytest.mark.asyncio
async def test_background_pass_resumes_only_ready_unsettled_replies(transport):
    from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch

    factory, records = transport
    running, bindings = _update(update_id=1)
    ready, _ = _update(update_id=2)
    awaiting, _ = _update(update_id=3)
    running_id = _record(records, running, "still running", status="running")
    ready_id = _record(records, ready, "finished response")
    _record(records, awaiting, "not approved", status="awaiting_approval")
    sent = []

    def post(path, body):
        sent.append(json.loads(body)["text"])
        return _response(len(sent))

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)
    targets = SqlTelegramReplyTargets(factory)
    receipts = SqlTelegramReplyDelivery(factory)
    assert receipts.reserve((BOT, ready_id, 0), ready.binding.link_id, CHAT, now=NOW) is None

    async def pass_at(now):
        return await run_telegram_reply_batch(
            api=api, bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory), clock=lambda: now,
        )

    # A second dispatcher will not mark an actively reserved send terminal.
    assert await pass_at(NOW + 20) == TelegramReplyBatch(0, 0)
    assert targets.ready_turn_ids(bot_id=BOT, now=NOW + 20) == []
    assert targets.ready_turn_ids(bot_id=BOT, now=NOW + 60) == [ready_id]
    # After process loss, mark the old send unknown; never duplicate it.
    assert await pass_at(NOW + 61) == TelegramReplyBatch(1, 0)
    assert targets.ready_turn_ids(bot_id=BOT) == []
    assert sent == []
    records.finalize_turn(turn_id=running_id, owner="alice", status="completed")
    assert await pass_at(NOW + 62) == TelegramReplyBatch(1, 1)
    assert await pass_at(NOW + 63) == TelegramReplyBatch(0, 0)
    assert sent == ["still running"]
    with factory() as db:
        assert db.get(TelegramReplyTarget, ready_id).delivery_status == "unknown"
        assert db.get(TelegramReplyTarget, running_id).delivery_status == "sent"


def test_native_typing_uses_only_active_verified_private_routes(transport):
    from src.telegram_progress import notify_telegram_progress

    factory, records = transport
    active, bindings = _update(update_id=1)
    completed, _ = _update(update_id=2)
    awaiting, _ = _update(update_id=3)
    active_id = _record(records, active, "private draft never sent", status="running")
    _record(records, completed, "completed")
    _record(records, awaiting, "approval content", status="awaiting_approval")
    posts = []

    def post(path, raw):
        posts.append((path.rsplit("/", 1)[-1], json.loads(raw)))
        return 200, b'{"ok":true,"result":true}'

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)

    def idle(links):
        return notify_telegram_progress(
            api=api, bindings=links, records=records, targets=SqlTelegramReplyTargets(factory), now=NOW,
        )

    assert idle(bindings) == 1
    assert posts == [("sendChatAction", {"chat_id": CHAT, "action": "typing"})]
    assert idle({}) == 0  # Revoked or unlinked.
    records.finalize_turn(turn_id=active_id, owner="alice", status="completed")
    assert idle(bindings) == 0
    assert len(posts) == 1


@pytest.mark.asyncio
async def test_confirmed_provider_rate_limit_waits_durably_then_retries_only_unsent_part(transport):
    from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch

    factory, records = transport
    update, bindings = _update()
    text = "A" * 4100 + "Final"
    turn = _record(records, update, text)
    attempts = []
    wall = [NOW]

    def post(path, raw):
        attempts.append(json.loads(raw)["text"])
        if len(attempts) == 2:
            wall[0] += 2
            return 429, b'{"ok":false,"error_code":429,"parameters":{"retry_after":17}}'
        return _response(len(attempts))

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)

    async def run():
        return await run_telegram_reply_batch(
            api=api, bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory), clock=lambda: wall[0],
        )

    assert await run() == TelegramReplyBatch(0, 0)
    with factory() as db:
        unsent = db.get(TelegramReplyDelivery, (BOT, turn, 1))
        assert unsent.status == "rate_limited" and unsent.retry_at == NOW + 19
        assert db.get(TelegramReplyDelivery, (BOT, turn, 0)).status == "sent"
    wall[0] = NOW + 18
    assert await run() == TelegramReplyBatch(0, 0)
    assert len(attempts) == 2
    wall[0] = NOW + 19
    assert await run() == TelegramReplyBatch(1, 1)
    assert attempts == [text[:4096], text[4096:], text[4096:]]
    assert await run() == TelegramReplyBatch(0, 0)


@pytest.mark.asyncio
async def test_lost_middle_part_keeps_confirmed_prefix_and_never_sends_tail(transport):
    from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch

    factory, records = transport
    update, bindings = _update()
    # The first part reaches exactly 4096 UTF-16 units, including one
    # supplementary character. Formatting punctuation remains literal.
    prefix = "[a](b)" + "x" * 4088 + "🐈"
    middle = "日" * 4096
    tail = "Last part"
    turn = _record(records, update, prefix + middle + tail)
    attempts = []

    def post(path, body):
        assert path.endswith("/sendMessage")
        attempts.append(json.loads(body))
        if len(attempts) == 2:
            raise TimeoutError("Synthetic acknowledgement loss")
        return _response(len(attempts))

    def run_pass():
        # Every pass uses newly constructed worker-side adapters backed by
        # the same SQLite file, as after a worker restart.
        return run_telegram_reply_batch(
            api=TelegramBotApi(f"{BOT}:synthetic", transport=post),
            bindings=bindings,
            records=SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval),
            targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory),
            clock=lambda: NOW,
        )

    assert await run_pass() == TelegramReplyBatch(completed=1, confirmed=0)
    assert await run_pass() == TelegramReplyBatch(completed=0, confirmed=0)
    assert [item["text"] for item in attempts] == [prefix, middle]
    assert all(item["chat_id"] == CHAT and "parse_mode" not in item for item in attempts)
    with factory() as db:
        first = db.get(TelegramReplyDelivery, (BOT, turn, 0))
        uncertain = db.get(TelegramReplyDelivery, (BOT, turn, 1))
        assert (first.status, first.sent_message_id) == ("sent", 56)
        assert (uncertain.status, uncertain.sent_message_id) == ("unknown", None)
        assert db.get(TelegramReplyDelivery, (BOT, turn, 2)) is None
        assert db.get(TelegramReplyTarget, turn).delivery_status == "unknown"


@pytest.mark.asyncio
async def test_in_flight_reservations_do_not_fill_the_ready_batch_after_restart(transport):
    from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch

    factory, records = transport
    _first, bindings = _update()
    receipts = SqlTelegramReplyDelivery(factory)
    reserved = []
    for update_id in range(1, 9):
        envelope, _ = _update(update_id=update_id)
        turn_id = _record(records, envelope, "Transport outcome not recorded")
        reserved.append(turn_id)
        assert receipts.reserve((BOT, turn_id, 0), envelope.binding.link_id, CHAT, now=NOW) is None

    ready, _ = _update(update_id=9)
    ready_turn = _record(records, ready, "Unrelated committed reply")
    # Use chronological selection, independent of the generated ID ordering.
    with factory.begin() as db:
        db.get(TelegramReplyTarget, ready_turn).message_date = NOW
    attempts = []

    def post(path, body):
        assert path.endswith("/sendMessage")
        attempts.append(json.loads(body)["text"])
        return _response(len(attempts))

    async def run(now):
        return await run_telegram_reply_batch(
            api=TelegramBotApi(f"{BOT}:synthetic", transport=post),
            bindings=bindings, records=records, targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory), clock=lambda: now,
        )

    assert await run(NOW + 59) == TelegramReplyBatch(1, 1)
    assert await run(NOW + 60) == TelegramReplyBatch(8, 0)
    assert await run(NOW + 61) == TelegramReplyBatch(0, 0)
    assert attempts == ["Unrelated committed reply"]
    with factory() as db:
        assert db.get(TelegramReplyTarget, ready_turn).delivery_status == "sent"
        assert all(db.get(TelegramReplyTarget, id_).delivery_status == "unknown" for id_ in reserved)


@pytest.mark.asyncio
async def test_expired_window_between_parts_preserves_prefix_and_never_replays(transport):
    from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch

    factory, records = transport
    envelope, bindings = _update()
    prefix = "a" * 4096
    turn = _record(records, envelope, prefix + "Unsent tail")
    # The original input is exactly 24 hours old at the start of delivery.
    clock = [NOW - 1 + 24 * 60 * 60]
    attempts = []

    def post(path, body):
        assert path.endswith("/sendMessage")
        attempts.append(json.loads(body)["text"])
        # The first request was admitted in time, but its acknowledgement
        # arrives after expiry. There is no authority for a new request.
        clock[0] += 1
        return _response(len(attempts))

    async def run():
        return await run_telegram_reply_batch(
            api=TelegramBotApi(f"{BOT}:synthetic", transport=post),
            bindings=bindings,
            records=SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval),
            targets=SqlTelegramReplyTargets(factory),
            receipts=SqlTelegramReplyDelivery(factory),
            clock=lambda: clock[0],
        )

    assert await run() == TelegramReplyBatch(1, 0)
    assert await run() == TelegramReplyBatch(0, 0)
    assert attempts == [prefix]
    with factory() as db:
        sent = db.get(TelegramReplyDelivery, (BOT, turn, 0))
        assert (sent.status, sent.sent_message_id) == ("sent", 56)
        assert db.get(TelegramReplyDelivery, (BOT, turn, 1)) is None
        assert db.get(TelegramReplyTarget, turn).delivery_status == "not_deliverable"


@pytest.mark.asyncio
async def test_expired_window_during_final_route_lookup_rejects_reserved_send(transport):
    from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch

    factory, records = transport
    envelope, bindings = _update()
    turn = _record(records, envelope, "Unsent text")
    clock = [NOW - 1 + 24 * 60 * 60]

    class SlowFinalLookup(dict):
        def get(self, key):
            with factory() as db:
                if db.get(TelegramReplyDelivery, (BOT, turn, 0)) is not None:
                    clock[0] += 1
            return super().get(key)

    result = await run_telegram_reply_batch(
        api=TelegramBotApi(f"{BOT}:synthetic", transport=lambda *_: pytest.fail("Window expired during route lookup")),
        bindings=SlowFinalLookup(bindings),
        records=records,
        targets=SqlTelegramReplyTargets(factory),
        receipts=SqlTelegramReplyDelivery(factory),
        clock=lambda: clock[0],
    )
    assert result == TelegramReplyBatch(1, 0)
    with factory() as db:
        receipt = db.get(TelegramReplyDelivery, (BOT, turn, 0))
        assert (receipt.status, receipt.sent_message_id) == ("rejected", None)
        assert db.get(TelegramReplyTarget, turn).delivery_status == "not_deliverable"
