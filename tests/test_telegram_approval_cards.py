"""A private Telegram button is an exact, one-use receipt, not owner identity."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base, Session, TelegramApprovalCard, TelegramSessionLink
from src.gateway_admission import AdmissionDenied, GatewayAdmission, Principal, SessionOwnership
from src.telegram_approval_cards import SqlTelegramApprovalCards, require_exact_telegram_decision
from src.telegram_bot_api import TelegramBotApi, TelegramMessageReceipt
from src.telegram_ingress import TelegramBinding, accept_telegram_update
from src.tool_approvals import ToolApprovalStore, bind_gateway_approval_origin
from src.tool_capabilities import capabilities_for_action


BOT, CHAT, MESSAGE = 861, (1 << 40) + 123, 197
LINK = "a" * 32


@pytest.fixture
def cards(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "telegram-review.sqlite"))
    Base.metadata.create_all(engine, tables=[Session.__table__, TelegramSessionLink.__table__, TelegramApprovalCard.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    now = [int(time.time())]
    with factory.begin() as db:
        db.add(Session(id="notes", name="Notes", owner="alice", model="synthetic",
                       endpoint_url="http://example.invalid", incarnation_id="epoch"))
        db.add(TelegramSessionLink(
            bot_id=BOT, sender_id=CHAT, chat_id=CHAT, thread_key=0, owner="alice",
            session_id="notes", incarnation_id="epoch", linked_at=now[0] - 10, link_id=LINK,
        ))
    store = ToolApprovalStore()
    try:
        yield SqlTelegramApprovalCards(factory, BOT, store, clock=lambda: now[0]), factory, store, now
    finally:
        engine.dispose()


def _proof(owner="alice", kind="browser"):
    return GatewayAdmission().admit(
        Principal(owner, kind, frozenset({"chat"})), "notes", lambda _: SessionOwnership(owner),
    )


def _approval(store, *, origin="notes_v1"):
    content = '{"action":"list"}'
    with bind_gateway_approval_origin(origin):
        return store.create(
            owner="alice", session_id="notes", origin_run_id="b" * 32,
            tool_name="manage_notes", content=content, workspace=None,
            external_untrusted_context_seen=True, capabilities=capabilities_for_action("manage_notes", content),
        )


def _callback(code, *, msg=MESSAGE, actor=CHAT, thread=None, link=LINK, bot=BOT):
    destination = TelegramBinding("alice", "notes", "epoch", 1, link)
    update = {"update_id": 824, "callback_query": {
        "from": {"id": actor, "is_bot": False}, "id": "synthetic-callback", "data": code,
        "message": {"message_id": msg, "date": 9, "chat": {"id": actor, "type": "private"},
                    **({"message_thread_id": thread} if thread else {})},
    }}
    return accept_telegram_update(
        update, bot_id=bot, presented_secret="synthetic", configured_secret="synthetic",
        bindings={(actor, actor, thread): destination},
    )


def _confirmed(offer, *, sent=None):
    def post(path, data):
        if sent is not None:
            sent.append((path.rsplit("/", 1)[-1], json.loads(data)))
        return 200, json.dumps({"ok": True, "result": {"chat": {"id": CHAT}, "message_id": MESSAGE}}).encode()

    api = TelegramBotApi(f"{BOT}:synthetic", transport=post)
    return api.send_notes_approval_card(CHAT, allow_code=offer.allow_code, deny_code=offer.deny_code, review_id=offer.id)


def test_owner_review_card_has_no_tool_data_and_consumes_one_exact_choice(cards):
    repo, db, store, _now = cards
    pending = _approval(store)
    offer = repo.reserve(_proof(), pending.approval_id, chat_id=CHAT, link_id=LINK)
    assert offer.allow_code not in repr(offer)
    with db() as session:
        row = session.get(TelegramApprovalCard, offer.id)
        assert row.allow_digest != offer.allow_code and row.deny_digest != offer.deny_code
    with pytest.raises(AdmissionDenied):
        repo.consume(_callback(offer.allow_code))  # No confirmed Bot API receipt.
    with pytest.raises(ValueError, match="confirmed"):
        repo.bind_receipt(offer.id, TelegramMessageReceipt(BOT, CHAT, MESSAGE))
    sent = []
    repo.bind_receipt(offer.id, _confirmed(offer, sent=sent))
    name, payload = sent[0]
    assert name == "sendMessage" and payload["chat_id"] == CHAT
    assert pending.approval_id not in repr(payload)
    assert pending.content not in repr(payload) and pending.digest not in repr(payload)
    assert [button["text"] for button in payload["reply_markup"]["inline_keyboard"][0]] == ["Allow once", "Deny"]
    with pytest.raises(AdmissionDenied):
        repo.consume(_callback(offer.deny_code, msg=MESSAGE + 1))
    result = repo.consume(_callback(offer.allow_code))
    require_exact_telegram_decision(result)
    assert (result.approval_id, result.digest, result.choice) == (pending.approval_id, pending.digest, "allow_once")
    with pytest.raises(AdmissionDenied):
        require_exact_telegram_decision(replace(result, choice="approve"))
    with pytest.raises(AdmissionDenied):
        repo.consume(_callback(offer.deny_code))
    assert store.peek(pending.approval_id) is pending  # Card receipt alone executes/consumes no tool.


def test_untrusted_scope_revoked_and_expired_cards_never_resolve(cards):
    repo, db, store, now = cards
    unsupported = _approval(store, origin="")
    with pytest.raises(AdmissionDenied):
        repo.reserve(_proof(), unsupported.approval_id, chat_id=CHAT, link_id=LINK)
    pending = _approval(store)
    for actor in (_proof("bob"), _proof(kind="bearer"), _proof(kind="telegram")):
        with pytest.raises(AdmissionDenied):
            repo.reserve(actor, pending.approval_id, chat_id=CHAT, link_id=LINK)
    offer = repo.reserve(_proof(), pending.approval_id, chat_id=CHAT, link_id=LINK)
    repo.bind_receipt(offer.id, _confirmed(offer))
    for callback in (
        _callback(offer.allow_code, bot=BOT + 1), _callback(offer.allow_code, actor=CHAT + 1),
        _callback(offer.allow_code, thread=2), _callback(offer.allow_code, link="b" * 32),
    ):
        with pytest.raises(AdmissionDenied):
            repo.consume(callback)
    now[0] = offer.expires_at
    with pytest.raises(AdmissionDenied):
        repo.consume(_callback(offer.allow_code))
    now[0] -= 1
    with db.begin() as session:
        session.get(Session, "notes").incarnation_id = "new-epoch"
    with pytest.raises(AdmissionDenied):
        repo.consume(_callback(offer.allow_code))


def test_competing_callbacks_only_resolve_once(cards):
    repo, _db, store, _now = cards
    pending = _approval(store)
    offer = repo.reserve(_proof(), pending.approval_id, chat_id=CHAT, link_id=LINK)
    repo.bind_receipt(offer.id, _confirmed(offer))

    def click(code):
        try:
            return repo.consume(_callback(code))
        except AdmissionDenied:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(click, [offer.allow_code, offer.deny_code]))
    assert sum(item is not None for item in results) == 1
