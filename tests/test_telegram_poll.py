"""Durable Telegram polling and explicit backpressure on an isolated database."""
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base, ChatMessage, Session, TelegramEnrollment, TelegramPollCursor, TelegramSessionLink
from src.gateway_admission import GatewayAdmission, Principal, SessionOwnership
from src.gateway_text_launch import GatewaySessionBusy
from src.telegram_bot_api import TelegramBotApi, TelegramDeliveryRejected, TelegramRateLimited
from src.telegram_enrollment import SqlTelegramEnrollment
from src.telegram_ingress import TelegramPolledUpdate, read_polled_pairing_claim
from src.telegram_poll import TelegramPollCycle, run_telegram_poll_cycle
from src.telegram_poll_cursor import SqlTelegramPollCursor, TelegramPollCursorConflict
from tests.test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


BOT = 822
ACTOR = 726
BASE_TIME = 10_000_000


@pytest.fixture
def sqlite(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "poll.sqlite"))
    Base.metadata.create_all(engine, tables=[
        Session.__table__, ChatMessage.__table__, TelegramEnrollment.__table__, TelegramSessionLink.__table__,
        TelegramPollCursor.__table__,
    ])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        db.add(Session(id="session", name="Session", endpoint_url="https://example.invalid",
                       owner="alice", model="fixture", incarnation_id="generation"))
    try:
        yield factory
    finally:
        engine.dispose()


def _result(value, *, status=200):
    return status, json.dumps(value).encode()


def _message(update_id, *, actor=ACTOR, text="Synthetic"):
    return {"update_id": update_id, "message": {
        "message_id": update_id, "date": BASE_TIME + 1, "text": text,
        "chat": {"id": actor, "type": "private"}, "from": {"id": actor, "is_bot": False},
    }}


def _issue(update, bot=BOT):
    return TelegramBotApi(f"{bot}:synthetic", transport=lambda *_: _result({"ok": True, "result": [update]})).get_updates(
        next_offset=None,
    )[0]


def _enroll(store, session_id="session"):
    proof = GatewayAdmission().admit(
        Principal("alice", "browser"), session_id, lambda _: SessionOwnership("alice"),
    )
    offer = store.begin(proof)
    claim = read_polled_pairing_claim(_issue(_message(1, text="/start " + offer.start_code)))
    store.confirm(proof, offer.id, store.claim(claim).verification_code)


def test_cursor_restart_cas_and_provider_number_reset(sqlite):
    store = SqlTelegramPollCursor(sqlite, BOT)
    empty = store.read()
    assert empty.offset(BASE_TIME) is None
    with pytest.raises(ValueError, match="verified"):
        store.advance(empty, TelegramPolledUpdate(BOT, 200, b"{}"), now=BASE_TIME)
    with pytest.raises(TelegramPollCursorConflict):
        store.advance(empty, _issue(_message(200), bot=BOT + 1), now=BASE_TIME)

    def advance(number):
        try:
            return store.advance(empty, _issue(_message(number)), now=BASE_TIME)
        except TelegramPollCursorConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(advance, [200, 201]))
    assert sum(result is not None for result in results) == 1
    restarted = SqlTelegramPollCursor(sqlite, BOT).read()
    assert restarted.offset(BASE_TIME) == restarted.previous_id + 1
    with pytest.raises(TelegramPollCursorConflict):
        store.advance(restarted, _issue(_message(10)), now=BASE_TIME + 1)
    after_week = BASE_TIME + 7 * 86400
    assert restarted.offset(after_week) is None
    assert store.advance(restarted, _issue(_message(10)), now=after_week).offset(after_week) == 11


@pytest.mark.asyncio
async def test_poll_confirms_only_handled_prefix_and_resumes_busy_message(sqlite, monkeypatch):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    launches, received = [], []
    responses = [
        [_message(22, actor=ACTOR + 1), _message(23), _message(24)],
        [_message(23), _message(24)],
        [],
    ]

    def post(path, body):
        assert path.endswith("/getUpdates")
        received.append(json.loads(body))
        return _result({"ok": True, "result": responses.pop(0)})

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)

    def launch(_services, update, **_options):
        launches.append(update.update_id)
        if len(launches) == 1:
            raise GatewaySessionBusy()
        return {"turn_id": str(update.update_id), "replayed": update.update_id == 24}

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", launch)
    services = SimpleNamespace(gateway_turn_records=object())

    async def cycle():
        return await run_telegram_poll_cycle(
            services, api=api, cursor=SqlTelegramPollCursor(sqlite, BOT),
            enrollment=SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME),
            load_session=lambda _: None, clock=lambda: BASE_TIME + 1,
        )

    assert await cycle() == TelegramPollCycle(1, 0, 0, paused=True)
    assert await cycle() == TelegramPollCycle(2, 1, 0, paused=False)
    assert await cycle() == TelegramPollCycle(0, 0, 0, paused=False)
    assert [batch.get("offset") for batch in received] == [None, 23, 25]
    assert launches == [23, 23, 24]


@pytest.mark.asyncio
async def test_poll_does_not_remove_an_existing_webhook_or_advance_offset(sqlite):
    calls = []

    def conflict(path, body):
        calls.append(path.rsplit("/", 1)[-1])
        return _result({"ok": False, "error_code": 409}, status=409)

    cursor = SqlTelegramPollCursor(sqlite, BOT)
    with pytest.raises(TelegramDeliveryRejected):
        await run_telegram_poll_cycle(
            SimpleNamespace(gateway_turn_records=object()), api=TelegramBotApi(f"{BOT}:synthetic", transport=conflict),
            cursor=cursor, enrollment=SqlTelegramEnrollment(sqlite, BOT),
            load_session=lambda _: None, clock=lambda: BASE_TIME,
        )
    assert calls == ["getUpdates"]
    assert cursor.read().offset(BASE_TIME) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "command_entity"), (
    ("/cancel", False), ("/cancel", True), ("/help", False),
    ("/status", False), ("/status details", False), ("/status@ExampleBot", False),
))
async def test_unhandled_bot_control_is_acknowledged_without_starting_a_turn(sqlite, monkeypatch, text, command_entity):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    command = _message(10, text=text)
    if command_entity:
        command["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
    api = TelegramBotApi(f"{BOT}:synthetic", transport=lambda *_: _result(
        {"ok": True, "result": [command, _message(11, text="Discuss /status in ordinary text")]},
    ))
    started = []

    def launch(_services, update, **_options):
        started.append(update.content)
        return {"replayed": False}

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", launch)
    cursor = SqlTelegramPollCursor(sqlite, BOT)
    report = await run_telegram_poll_cycle(
        SimpleNamespace(gateway_turn_records=object()), api=api, cursor=cursor,
        enrollment=enrollment, load_session=lambda _: None, clock=lambda: BASE_TIME + 1,
    )
    assert report == TelegramPollCycle(2, 1, 0, paused=False)
    assert started == ["Discuss /status in ordinary text"]
    assert cursor.read().offset(BASE_TIME + 1) == 12


@pytest.mark.asyncio
@pytest.mark.parametrize("archived", (False, True))
@pytest.mark.parametrize("suffix", ("", " \n"), ids=("exact", "trailing-whitespace"))
@pytest.mark.parametrize("command", ("/status", "/help"))
async def test_private_command_reports_only_current_link_without_starting_a_turn(
    isolated_legacy_session_database, monkeypatch, archived, suffix, command,
):
    session, _manager, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.get(Session, session.id).incarnation_id = "status-fixture-epoch"
    enrollment = SqlTelegramEnrollment(factory, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment, session.id)
    if archived:
        with factory.begin() as db:
            db.get(Session, session.id).archived = True

    def status(update_id, **kwargs):
        item = _message(update_id, text=command + suffix, **kwargs)
        item["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": len(command)}]
        return item

    foreign = status(10, actor=ACTOR + 1)
    topic = status(11)
    topic["message"]["message_thread_id"] = 42
    old = status(12)
    old["message"]["date"] = BASE_TIME
    with_argument = status(13)
    with_argument["message"]["text"] = command + " detail"
    items = [foreign, topic, old, with_argument, status(14)]
    posted = []
    cursor = SqlTelegramPollCursor(factory, BOT)

    def transport(path, body):
        payload = json.loads(body)
        if path.endswith("/getUpdates"):
            return _result({"ok": True, "result": [
                row for row in items if row["update_id"] >= payload.get("offset", 0)
            ][:payload["limit"]]})
        assert path.endswith("/sendMessage") and payload["chat_id"] == ACTOR
        assert cursor.read().offset(BASE_TIME + 1) == 15
        posted.append(payload["text"])
        # Emulate a reply with unknown acknowledgement; it must not be retried.
        return 200, b"not a Telegram acknowledgement"

    def launch(*_args, **_kwargs):
        pytest.fail("A private link status command must not start a turn")

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", launch)
    api = TelegramBotApi(f"{BOT}:synthetic", transport=transport)
    services = SimpleNamespace(
        gateway_turn_records=object(), auth_manager=SimpleNamespace(users={"alice": object()}),
    )
    async def cycle():
        return await run_telegram_poll_cycle(
            services, api=api, cursor=cursor, enrollment=enrollment,
            load_session=lambda _: pytest.fail("Status must not load conversation history"), clock=lambda: BASE_TIME + 1,
        )

    assert await cycle() == TelegramPollCycle(4, 0, 0, paused=False)
    assert posted == []
    assert await cycle() == TelegramPollCycle(1, 0, 0, paused=False)
    assert await cycle() == TelegramPollCycle(0, 0, 0, paused=False)
    expected = "This Telegram chat is linked to an active Mnerys conversation."
    if archived:
        expected = "Telegram link paused: restore the conversation in Mnerys to continue."
    elif command == "/help":
        expected = (
            "Use /status to check this link. Reply to your original message with /turnstatus "
            "to check that turn and its reply delivery. To cancel a turn, use Mnerys outside Telegram."
        )
    assert posted == [expected]
    with factory() as db:
        assert db.get(Session, session.id).archived is archived
    services.auth_manager.users.clear()
    items.append(status(15))
    assert await cycle() == TelegramPollCycle(1, 0, 0, paused=False)
    assert len(posted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("command_kind", ("status", "pairing"))
async def test_rate_limited_private_reply_keeps_next_update_pending(sqlite, monkeypatch, command_kind):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    if command_kind == "status":
        command = _message(10, text="/status")
        command["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": 7}]
    else:
        proof = GatewayAdmission().admit(
            Principal("alice", "browser"), "session", lambda _: SessionOwnership("alice"),
        )
        offer = enrollment.begin(proof)
        command = _message(10, text="/start " + offer.start_code)
    items = [command, _message(11)]
    offsets, attempts, launches = [], [], []

    def transport(path, body):
        payload = json.loads(body)
        if path.endswith("/getUpdates"):
            offsets.append(payload.get("offset"))
            return _result({"ok": True, "result": [
                item for item in items if item["update_id"] >= payload.get("offset", 0)
            ]})
        assert path.endswith("/sendMessage") and payload["chat_id"] == ACTOR
        attempts.append(True)
        return _result({"ok": False, "error_code": 429, "parameters": {"retry_after": 42}}, status=429)

    def start(_services, update, **_options):
        launches.append(update.update_id)
        return {"replayed": False}

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", start)
    clock = lambda: BASE_TIME + 1
    api = TelegramBotApi(f"{BOT}:synthetic", transport=transport)
    services = SimpleNamespace(
        gateway_turn_records=object(), auth_manager=SimpleNamespace(users={"alice": object()}),
    )

    async def cycle():
        return await run_telegram_poll_cycle(
            services, api=api, cursor=SqlTelegramPollCursor(sqlite, BOT),
            enrollment=enrollment, load_session=lambda _: None, clock=clock,
        )

    with pytest.raises(TelegramRateLimited) as rate_limit:
        await cycle()
    assert rate_limit.value.retry_after == 42
    assert SqlTelegramPollCursor(sqlite, BOT).read().offset(clock()) == 11
    assert not launches
    assert await cycle() == TelegramPollCycle(1, 1, 0, paused=False)
    assert offsets == [None, 11]
    assert attempts == [True]  # No retry of the status receipt or one-use verification code.
    assert launches == [11]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ("invalid-utf8", "archived-during-download", "unconfirmed-download"))
async def test_rejected_text_document_has_bounded_private_guidance(sqlite, monkeypatch, outcome):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    document = _message(10)
    document["message"].pop("text")
    document["message"]["document"] = {
        "file_id": "fixture-id", "file_unique_id": "fixture-unique",
        "file_name": "fixture.txt", "mime_type": "text/plain", "file_size": 2,
    }
    cursor = SqlTelegramPollCursor(sqlite, BOT)
    calls, posted = [], []

    def transport(path, body):
        payload = json.loads(body)
        method = path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getUpdates":
            return _result({"ok": True, "result": [document] if payload.get("offset", 0) <= 10 else []})
        if method == "getFile":
            if outcome == "unconfirmed-download":
                return 200, b"unconfirmed"
            return _result({"ok": True, "result": {
                "file_size": 2, "file_unique_id": "fixture-unique", "file_path": "documents/fixture.txt",
            }})
        assert method == "sendMessage" and payload["chat_id"] == ACTOR
        assert cursor.read().offset(BASE_TIME + 1) == 11
        posted.append(payload["text"])
        return 200, b"unconfirmed receipt"

    def download(_path, limit):
        assert limit == 2
        if outcome == "archived-during-download":
            with sqlite.begin() as db:
                db.get(Session, "session").archived = True
        return 200, b"\xff\xff"

    api = TelegramBotApi(f"{BOT}:synthetic", transport=transport, download_transport=download)
    services = SimpleNamespace(
        gateway_turn_records=SimpleNamespace(read_turn=lambda **_: None), text_persistence=object(),
        auth_manager=SimpleNamespace(users={"alice": object()}, get_privileges=lambda _: {}),
    )

    def read_session(session_id):
        with sqlite() as db:
            return db.get(Session, session_id)

    def unexpected_launch(*_args, **_kwargs):
        pytest.fail("A rejected Telegram attachment must not start a turn")

    monkeypatch.setattr("src.telegram_gateway.start_admitted_text_turn", unexpected_launch)

    async def cycle():
        return await run_telegram_poll_cycle(
            services, api=api, cursor=SqlTelegramPollCursor(sqlite, BOT),
            enrollment=SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME),
            load_session=read_session, clock=lambda: BASE_TIME + 1,
        )

    if outcome == "unconfirmed-download":
        assert await cycle() == TelegramPollCycle(0, 0, 0, paused=True)
        assert cursor.read().offset(BASE_TIME + 1) is None
        assert calls == ["getUpdates", "getFile"]
    else:
        assert await cycle() == TelegramPollCycle(1, 0, 0, paused=False)
        assert await cycle() == TelegramPollCycle(0, 0, 0, paused=False)
        assert cursor.read().offset(BASE_TIME + 1) == 11
        assert calls == (
            ["getUpdates", "getFile", "sendMessage", "getUpdates"] if outcome == "invalid-utf8"
            else ["getUpdates", "getFile", "getUpdates"]
        )
    assert posted == ([
        "Mnerys could not use that document. Try sending a non-empty UTF-8 .txt or .md file up to 32 KiB."
    ] if outcome == "invalid-utf8" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ("unsupported", "oversize", "archive", "topic", "album", "group", "foreign", "malformed", "stale"),
)
async def test_unusable_documents_only_get_guidance_on_a_verified_private_link(sqlite, monkeypatch, case):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    item = _message(90, actor=ACTOR + 1 if case == "foreign" else ACTOR)
    message = item["message"]
    del message["text"]
    message["caption"] = "Private caption fixture"
    message["document"] = {
        "file_id": "fixture-id", "file_unique_id": "fixture-unique",
        "file_name": "private-fixture.pdf", "mime_type": "application/pdf", "file_size": 7,
    }
    if case == "archive":
        with sqlite.begin() as db:
            db.get(Session, "session").archived = True
    elif case == "topic":
        message["message_thread_id"] = 12
    elif case == "album":
        message["media_group_id"] = "fixture-album"
    elif case == "group":
        message["chat"] = {"id": -ACTOR, "type": "group"}
    elif case == "malformed":
        del message["document"]["file_unique_id"]
    elif case == "stale":
        message["date"] = BASE_TIME
    elif case == "oversize":
        message["document"].update(file_name="private-fixture.txt", mime_type="text/plain", file_size=32769)

    cursor = SqlTelegramPollCursor(sqlite, BOT)
    posted = []

    def transport(path, body):
        payload = json.loads(body)
        method = path.rsplit("/", 1)[-1]
        if method == "getUpdates":
            return _result({"ok": True, "result": [item] if payload.get("offset", 0) <= 90 else []})
        assert method == "sendMessage" and payload["chat_id"] == ACTOR
        assert cursor.read().offset(BASE_TIME + 1) == 91
        posted.append(payload["text"])
        return 200, b"unconfirmed receipt"

    def unexpected(*_args, **_kwargs):
        pytest.fail("Unsupported documents must not reach any file download, session load, or turn")

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", unexpected)
    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_attachment", unexpected)
    api = TelegramBotApi(f"{BOT}:synthetic", transport=transport, download_transport=unexpected)
    services = SimpleNamespace(gateway_turn_records=object(), auth_manager=SimpleNamespace(users={"alice": object()}))

    async def cycle():
        return await run_telegram_poll_cycle(
            services, api=api, cursor=SqlTelegramPollCursor(sqlite, BOT),
            enrollment=enrollment, load_session=unexpected, clock=lambda: BASE_TIME + 1,
        )

    assert await cycle() == TelegramPollCycle(1, 0, 0, paused=False)
    assert await cycle() == TelegramPollCycle(0, 0, 0, paused=False)
    assert posted == ([
        "Mnerys could not use that document. Send a non-empty UTF-8 .txt or .md file up to 32 KiB, "
        "or a PNG or JPEG file up to 2 MiB and 2048 × 2048 pixels with a vision-enabled model."
    ] if case in ("unsupported", "oversize") else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ("model", "quota", "revoked"))
async def test_poll_reports_linked_policy_denial_once_without_starting_a_turn(sqlite, monkeypatch, policy):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    cursor = SqlTelegramPollCursor(sqlite, BOT)
    requests = []
    hint = (
        "Mnerys did not start a turn. The linked account reached its message limit. "
        "Try a new message after the allowance resets."
        if policy == "quota" else
        "Mnerys did not start a turn. The linked account cannot use this model. "
        "Choose an allowed model in Mnerys, then send a new message."
    )
    if policy == "quota":
        monkeypatch.setattr("routes.chat_helpers.SessionLocal", sqlite)
        with sqlite.begin() as db:
            db.add(ChatMessage(id="earlier", session_id="session", role="user", content="Earlier request"))
        privileges = {"max_messages_per_day": 1}
    else:
        privileges = {"block_all_models": True}

    def get_privileges(_owner):
        if policy == "revoked":
            # The separately verified route vanished after ingress, while
            # the policy denial was being determined.
            with sqlite.begin() as db:
                db.query(TelegramSessionLink).delete()
        return privileges

    services = SimpleNamespace(
        gateway_turn_records=object(),
        auth_manager=SimpleNamespace(users={"alice": {}}, get_privileges=get_privileges),
    )
    session = SimpleNamespace(id="session", owner="alice", incarnation_id="generation",
                              model="private-fixture-model", archived=False)

    def post(path, body):
        request = json.loads(body)
        requests.append((path.rsplit("/", 1)[-1], request))
        if path.endswith("/getUpdates"):
            offset = request.get("offset", 0)
            messages = [_message(11, actor=ACTOR + 1), _message(12, text="Private fixture request")]
            return _result({"ok": True, "result": [item for item in messages if item["update_id"] >= offset]})
        assert policy != "revoked"
        assert path.endswith("/sendMessage") and request == {
            "chat_id": ACTOR, "text": hint, "link_preview_options": {"is_disabled": True},
        }
        assert cursor.read().offset(BASE_TIME + 1) == 13
        # No definitive acknowledgement. An owner may send a new message;
        # the consumed update must not cause the notice or prompt to retry.
        raise ConnectionError("ambiguous fixture send")

    options = dict(
        services=services, api=TelegramBotApi(f"{BOT}:synthetic", transport=post),
        enrollment=enrollment, load_session=lambda _: session, clock=lambda: BASE_TIME + 1,
    )
    assert await run_telegram_poll_cycle(cursor=cursor, **options) == TelegramPollCycle(2, 0, 0, False)
    assert await run_telegram_poll_cycle(cursor=SqlTelegramPollCursor(sqlite, BOT), **options) == TelegramPollCycle(0, 0, 0, False)
    expected_methods = ["getUpdates", "getUpdates"] if policy == "revoked" else ["getUpdates", "sendMessage", "getUpdates"]
    assert [method for method, _ in requests] == expected_methods


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ("photo", "image-document", "text-document"))
async def test_private_media_groups_do_not_start_independent_turns(sqlite, monkeypatch, kind):
    enrollment = SqlTelegramEnrollment(sqlite, BOT, clock=lambda: BASE_TIME)
    _enroll(enrollment)
    albums = [_message(update_id) for update_id in (91, 92)]
    for item in albums:
        message = item["message"]
        del message["text"]
        message.update(media_group_id="fixture-album", caption="Grouped input fixture")
        if kind == "photo":
            message["photo"] = [{
                "file_id": "fixture-id", "file_unique_id": "fixture-unique", "width": 64, "height": 64,
            }]
        else:
            filename, mime = ("fixture.png", "image/png") if kind == "image-document" else ("fixture.txt", "text/plain")
            message["document"] = {
                "file_id": "fixture-id", "file_unique_id": "fixture-unique",
                "file_name": filename, "mime_type": mime, "file_size": 16,
            }

    def transport(path, body):
        assert path.rsplit("/", 1)[-1] == "getUpdates"
        items = [*albums, _message(93, text="Standalone text")]
        offset = json.loads(body).get("offset", 0)
        return _result({"ok": True, "result": [item for item in items if item["update_id"] >= offset]})

    started = []

    def start_text(_services, update, **_kwargs):
        started.append(update.content)
        return {"replayed": False}

    async def unexpected_attachment(*_args, **_kwargs):
        pytest.fail("Grouped files must not start an independent attachment turn")

    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_text", start_text)
    monkeypatch.setattr("src.telegram_poll.start_linked_telegram_attachment", unexpected_attachment)
    api = TelegramBotApi(f"{BOT}:synthetic", transport=transport)
    cursor = SqlTelegramPollCursor(sqlite, BOT)

    async def cycle():
        return await run_telegram_poll_cycle(
            SimpleNamespace(gateway_turn_records=object()), api=api, cursor=cursor,
            enrollment=enrollment, load_session=lambda _: None, clock=lambda: BASE_TIME + 1,
        )

    assert await cycle() == TelegramPollCycle(3, 1, 0, paused=False)
    assert await cycle() == TelegramPollCycle(0, 0, 0, paused=False)
    assert started == ["Standalone text"]
    assert cursor.read().offset(BASE_TIME + 1) == 94
