"""Exact private Telegram status and explicit migration on disposable storage."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, inspect
from sqlalchemy.orm import sessionmaker

from core.database import GatewayApproval, GatewayTurn, GatewayTurnEvent, Session, TelegramReplyTarget, TelegramSessionLink
from scripts.migrations.telegram_turn_status_v1 import inspect_or_install
from src.gateway_turn_records import SqlTurnRecords
from src.telegram_bot_api import TelegramBotApi
from src.telegram_enrollment import SqlTelegramEnrollment
from src.telegram_gateway import telegram_turn_key
from src.telegram_ingress import accept_polled_update
from src.telegram_poll import TelegramPollCycle, run_telegram_poll_cycle
from src.telegram_poll_cursor import SqlTelegramPollCursor
from src.telegram_reply_delivery import SqlTelegramReplyDelivery
from src.telegram_reply_target import SqlTelegramReplyTargets, project_telegram_reply_target
from src.telegram_reply_worker import TelegramReplyBatch, run_telegram_reply_batch
from src.telegram_turn_status import SqlTelegramTurnStatus
from tests.test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


BOT, ACTOR, NOW = 728, 731, 10_000_000
LINK = "b" * 32
UNKNOWN = "No saved turn status is available for that message. Check the conversation in Mnerys."


def _owner_message(mid, date=NOW - 1, text="Synthetic question"):
    return {
        "message_id": mid, "date": date, "text": text,
        "from": {"id": ACTOR, "is_bot": False}, "chat": {"id": ACTOR, "type": "private"},
    }


def _command(original, mid=30, text="/turnstatus  "):
    return {"update_id": mid + 100, "message": {
        **_owner_message(mid, NOW, text), "reply_to_message": original,
        "entities": [{"type": "bot_command", "offset": 0, "length": 11}],
    }}


def _result(value):
    return 200, json.dumps({"ok": True, "result": value}).encode()


@pytest.fixture
def route(isolated_legacy_session_database):
    fixture, _, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        db.get(Session, fixture.id).incarnation_id = "lifetime"
        db.add(TelegramSessionLink(
            bot_id=BOT, sender_id=ACTOR, chat_id=ACTOR, thread_key=0, owner="alice",
            session_id=fixture.id, incarnation_id="lifetime", linked_at=NOW - 20, link_id=LINK,
        ))
    enrollment = SqlTelegramEnrollment(factory, BOT)
    records = SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)

    def project(message, update_id):
        sealed, = TelegramBotApi(
            f"{BOT}:synthetic", transport=lambda *_: _result([{"update_id": update_id, "message": message}]),
        ).get_updates(next_offset=None)
        update = accept_polled_update(sealed, bindings=enrollment)
        key, turn_id = telegram_turn_key(update)
        records.open_turn(
            owner="alice", session_id=fixture.id, incarnation_id="lifetime",
            turn_id=turn_id, idempotency_key=key, project_new=project_telegram_reply_target(update, turn_id),
        )
        return turn_id

    return factory, enrollment, records, project


async def _poll(route, items, monkeypatch, *, check=None):
    factory, enrollment, records, _ = route
    offsets, outgoing = [], []
    services = SimpleNamespace(
        gateway_turn_records=records, auth_manager=SimpleNamespace(users={"alice": object()}),
    )

    def transport(path, body):
        payload = json.loads(body)
        if path.endswith("/getUpdates"):
            offsets.append(payload.get("offset"))
            return _result([i for i in items if i["update_id"] >= payload.get("offset", 0)][:payload["limit"]])
        assert path.endswith("/sendMessage") and payload["chat_id"] == ACTOR
        outgoing.append(payload["text"])
        if check is not None:
            check(SqlTelegramPollCursor(factory, BOT).read().offset(NOW))
        # An unconfirmed response is not replayed on the next poll.
        return 200, b"non-JSON response"

    def never(*_args, **_kwargs):
        pytest.fail("Status must not read a transcript or launch a turn")

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", never)

    async def cycle():
        return await run_telegram_poll_cycle(
            services, api=TelegramBotApi(f"{BOT}:synthetic", transport=transport),
            cursor=SqlTelegramPollCursor(factory, BOT), enrollment=enrollment,
            load_session=never, clock=lambda: NOW, turn_statuses=SqlTelegramTurnStatus(factory),
        )

    assert await cycle() == TelegramPollCycle(min(len(items), 4), 0, 0, paused=False)
    if len(items) > 4:
        assert await cycle() == TelegramPollCycle(len(items) - 4, 0, 0, paused=False)
    assert await cycle() == TelegramPollCycle(0, 0, 0, paused=False)
    assert offsets[-1] == items[-1]["update_id"] + 1
    return outgoing


@pytest.mark.asyncio
async def test_status_selects_exact_own_message_not_latest_turn(route, monkeypatch):
    factory, _, _, project = route
    original = _owner_message(5)
    other = _owner_message(6)  # Deliberately same timestamp and content.
    selected = project(original, 20)
    latest = project(other, 21)
    with factory.begin() as db:
        db.get(GatewayTurn, latest).status = "completed"
        assert db.get(TelegramReplyTarget, selected).inbound_message_id == 5

    def committed(offset):
        assert offset in {131, 132}

    outgoing = await _poll(route, [_command(original), _command(other, 31)], monkeypatch, check=committed)
    assert outgoing == [
        "The turn for that message is running.",
        "The turn for that message completed. This does not confirm Telegram delivery.",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_after_failure", (False, True))
async def test_status_distinguishes_storage_outage_and_checks_link_before_reply(
    route, monkeypatch, archive_after_failure,
):
    factory, _, _, project = route
    original = _owner_message(5)
    turn = project(original, 20)
    engine = factory.kw["bind"]
    lookups = 0

    def outage_once(_connection, _cursor, statement, parameters, _context, _executemany):
        nonlocal lookups
        if "FROM telegram_reply_targets JOIN gateway_turns" in statement:
            lookups += 1
            if lookups == 1:
                if archive_after_failure:
                    with factory.begin() as db:
                        session_id = db.get(GatewayTurn, turn).session_id
                        db.get(Session, session_id).archived = True
                return "SELECT * FROM fixture_missing_status_table", ()
        return statement, parameters

    event.listen(engine, "before_cursor_execute", outage_once, retval=True)
    try:
        items = [_command(original)]
        if not archive_after_failure:
            items += [_command(original, 31), _command(_owner_message(6), 32)]
        outgoing = await _poll(route, items, monkeypatch)
    finally:
        event.remove(engine, "before_cursor_execute", outage_once)
    if archive_after_failure:
        assert outgoing == []
        assert lookups == 1
    else:
        assert outgoing == [
            "Mnerys could not read the saved turn status right now. Try /turnstatus again in reply to your original message.",
            "The turn for that message is running.",
            UNKNOWN,
        ]
        assert lookups == 3
    with factory() as db:
        assert db.query(GatewayTurn.id).all() == [(turn,)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("delivery_state", "suffix"), (
    ("sent", "Telegram acknowledged the reply."),
    ("unknown", "but delivery of the full reply could not be confirmed. Check the conversation in Mnerys."),
    ("not_deliverable", "This does not confirm Telegram delivery."),
))
async def test_completed_status_only_reports_persisted_confirmation(route, monkeypatch, delivery_state, suffix):
    factory, _, _, project = route
    mail = _owner_message(5)
    turn_id = project(mail, 20)
    with factory.begin() as db:
        db.get(GatewayTurn, turn_id).status = "completed"
        db.get(TelegramReplyTarget, turn_id).delivery_status = delivery_state
    joiner = ", " if delivery_state == "unknown" else ". "
    assert await _poll(route, [_command(mail)], monkeypatch) == [
        "The turn for that message completed" + joiner + suffix,
    ]


@pytest.mark.asyncio
async def test_status_reports_native_partial_delivery_rejection_without_resending(route, monkeypatch):
    factory, enrollment, records, project = route
    original = _owner_message(5)
    turn = project(original, 20)
    records.append_event(
        turn_id=turn, owner="alice", sequence=1, kind="message.final",
        payload={"text": "x" * 4500},
    )
    assert records.finalize_turn(turn_id=turn, owner="alice", status="completed")
    parts = []

    def native_reply(path, raw):
        payload = json.loads(raw)
        assert path.endswith("/sendMessage") and payload["chat_id"] == ACTOR
        parts.append(payload["text"])
        if len(parts) == 1:
            return _result({"chat": {"id": ACTOR}, "message_id": 91})
        return 400, json.dumps({
            "ok": False, "error_code": 400, "description": "fixture provider detail must stay private",
        }).encode()

    api = TelegramBotApi(f"{BOT}:synthetic", transport=native_reply)
    options = {
        "api": api, "bindings": enrollment, "records": records, "clock": lambda: NOW,
        "targets": SqlTelegramReplyTargets(factory), "receipts": SqlTelegramReplyDelivery(factory),
    }
    assert await run_telegram_reply_batch(**options) == TelegramReplyBatch(completed=1, confirmed=0)
    with factory() as db:
        assert db.get(TelegramReplyTarget, turn).delivery_status == "rejected"
    outgoing = await _poll(route, [_command(original)], monkeypatch)
    assert outgoing == [
        "The turn for that message completed, but Mnerys could not send the full reply to Telegram. "
        "Read the saved answer in Mnerys.",
    ]
    assert await run_telegram_reply_batch(**options) == TelegramReplyBatch(completed=0, confirmed=0)
    assert len(parts) == 2 and "".join(parts) == "x" * 4500


@pytest.mark.asyncio
async def test_status_does_not_admit_invalid_commands_as_prompts(route, monkeypatch):
    original = _owner_message(5)
    route[-1](original, 20)
    no_entity = _command(original)
    del no_entity["message"]["entities"]
    other_chat = _command({**original, "chat": {"id": ACTOR + 1, "type": "private"}}, 31)
    other_sender = _command({**original, "from": {"id": ACTOR + 1, "is_bot": False}}, 32)
    args = _command(original, 33, "/turnstatus arbitrary-target")
    no_reply = _command(original, 34)
    del no_reply["message"]["reply_to_message"]
    assert await _poll(route, [no_entity, other_chat, other_sender, args, no_reply], monkeypatch) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ("missing", "ambiguous", "bot", "chat", "generation", "owner", "lifetime", "date", "provenance", "approval"))
async def test_exact_status_never_exports_state_from_nonmatching_records(route, monkeypatch, change):
    factory, _, _, project = route
    original = _owner_message(5)
    chosen = project(original, 20)
    second = project(_owner_message(6), 21)
    with factory.begin() as db:
        target = db.get(TelegramReplyTarget, chosen)
        if change == "missing":
            target.inbound_message_id = None  # Legacy migration keeps it unknown.
        elif change == "ambiguous":
            db.get(TelegramReplyTarget, second).inbound_message_id = target.inbound_message_id
        elif change == "bot":
            target.bot_id = BOT + 1
        elif change == "chat":
            target.chat_id = ACTOR + 1
        elif change == "generation":
            target.link_id = "a" * 32
        elif change == "owner":
            db.get(GatewayTurn, chosen).owner = "another-owner"
        elif change == "lifetime":
            db.get(GatewayTurn, chosen).incarnation_id = "old-epoch"
        elif change == "date":
            target.message_date -= 1
        elif change == "provenance":
            target.update_id = 22
        elif change == "approval":
            db.get(GatewayTurn, chosen).status = "awaiting_approval"
    assert await _poll(route, [_command(original)], monkeypatch) == [UNKNOWN]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ("archive", "unlink", "recreate"))
async def test_status_ignores_inactive_route(route, monkeypatch, change):
    factory, _, _, project = route
    original = _owner_message(5)
    turn = project(original, 20)
    with factory.begin() as db:
        if change == "unlink":
            db.delete(db.get(TelegramSessionLink, (BOT, ACTOR, ACTOR, 0)))
        else:
            session = db.get(Session, db.get(GatewayTurn, turn).session_id)
            if change == "archive":
                session.archived = True
            else:
                session.incarnation_id = "new-lifetime"
    assert await _poll(route, [_command(original)], monkeypatch) == []


@pytest.mark.asyncio
async def test_status_does_not_disclose_persisted_original_outside_window(route, monkeypatch):
    factory, _, _, project = route
    original = _owner_message(5, NOW - 86401)
    with factory.begin() as db:
        db.get(TelegramSessionLink, (BOT, ACTOR, ACTOR, 0)).linked_at = NOW - 90000
    project(original, 20)
    assert await _poll(route, [_command(original)], monkeypatch) == []


@pytest.mark.asyncio
async def test_status_drops_reply_when_route_archives_after_lookup(route, monkeypatch):
    factory, _, _, project = route
    original = _owner_message(5)
    turn = project(original, 20)
    with factory.begin() as db:
        db.get(GatewayTurn, turn).status = "completed"
        db.get(TelegramReplyTarget, turn).delivery_status = "sent"
    read = SqlTelegramTurnStatus.read

    def read_then_archive(store, update):
        result = read(store, update)
        assert result == ("completed", "sent")
        with factory.begin() as db:
            db.get(Session, db.get(GatewayTurn, turn).session_id).archived = True
        return result

    monkeypatch.setattr(SqlTelegramTurnStatus, "read", read_then_archive)
    assert await _poll(route, [_command(original)], monkeypatch) == []


def test_upgrade_preserves_preexisting_rows_and_leaves_old_selector_unmapped(isolated_legacy_session_database):
    _, _, engine, *_ = isolated_legacy_session_database
    # Build the preceding candidate's reply-target definition in this fixture only.
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE telegram_reply_targets")
        conn.exec_driver_sql("""
            CREATE TABLE telegram_reply_targets (
                turn_id VARCHAR(32) PRIMARY KEY REFERENCES gateway_turns(id) ON DELETE CASCADE,
                bot_id BIGINT NOT NULL, update_id BIGINT NOT NULL, chat_id BIGINT NOT NULL,
                message_date BIGINT NOT NULL, link_id VARCHAR(32) NOT NULL,
                delivery_status VARCHAR(16) NOT NULL
            )
        """)
        conn.exec_driver_sql("""
            CREATE INDEX ix_telegram_reply_targets_pending
              ON telegram_reply_targets (bot_id, delivery_status, message_date)
        """)
        conn.exec_driver_sql("""
            INSERT INTO gateway_turns (id, owner, session_id, incarnation_id, status)
            VALUES ('legacy-turn', 'alice', 'legacy', 'old', 'completed')
        """)
        conn.exec_driver_sql("""
            INSERT INTO telegram_reply_targets VALUES ('legacy-turn', 728, 20, 731, 9999999, 'old-link', 'sent')
        """)
    assert inspect_or_install(engine) == "missing"
    assert "inbound_message_id" not in {c["name"] for c in inspect(engine).get_columns("telegram_reply_targets")}
    assert inspect_or_install(engine, apply=True) == "installed"
    assert inspect_or_install(engine, apply=True) == "already_installed"
    assert inspect_or_install(engine) == "already_installed"
    with engine.connect() as conn:
        assert conn.exec_driver_sql("""
            SELECT turn_id, update_id, delivery_status, inbound_message_id FROM telegram_reply_targets
        """).one() == ("legacy-turn", 20, "sent", None)
