"""Relay a genuine Telegram control to the same fenced Notes Gateway path."""
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from core.database import Base, Session, TelegramApprovalCard, TelegramSessionLink
from core.models import ChatMessage
from routes import chat_routes
from routes.gateway_notes_adapter import start_restricted_notes_web_response
from src import turn_service as runtime
from src.agent_tool_events import tool_event_frame
from src.gateway_admission import AdmissionDenied, GatewayAdmission, Principal, SessionOwnership
from src.gateway_turn_composer import ToolApprovalTurnRequest
from src.telegram_approval_cards import SqlTelegramApprovalCards
from src.telegram_ingress import TelegramBinding, accept_telegram_update
from tests.test_mnerys_gateway_detached_typed_lifecycle import clear_runs
from tests.test_mnerys_gateway_web_native_notes_integration import request, route_fixture
from tests.test_mnerys_gateway_web_notes_ui_recovery import open_pending_note
from test_telegram_approval_cards import BOT, CHAT, LINK, MESSAGE, _confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["allow_once", "deny"])
async def test_exact_telegram_callback_uses_shared_durable_notes_continuation(monkeypatch, choice):
    browser, session, _ports, _web_writes, _partials, store, gateway, endpoints = route_fixture(monkeypatch)
    session.incarnation_id = "verified-notes-epoch"
    fence = chat_routes.server_notes_decision_fence()
    journal = chat_routes.server_notes_event_journal()
    factory = sessionmaker(bind=fence._engine)
    Base.metadata.create_all(fence._engine, tables=[Session.__table__, TelegramSessionLink.__table__, TelegramApprovalCard.__table__])
    with factory.begin() as db:
        db.add(Session(id=session.id, name="Notes", owner="alice", model=session.model,
                       endpoint_url=session.endpoint_url, incarnation_id=session.incarnation_id))
        db.add(TelegramSessionLink(bot_id=BOT, sender_id=CHAT, chat_id=CHAT, thread_key=0, owner="alice",
                                   session_id=session.id, incarnation_id=session.incarnation_id,
                                   linked_at=int(time.time()) - 10, link_id=LINK))
    cards = SqlTelegramApprovalCards(factory, BOT, store)
    proposals, effects = [], []
    await open_pending_note(monkeypatch, proposals, session, store)
    try:
        first = await endpoints["/api/chat_stream"](request({"message": "List my notes"}))
        assert '"type":"ask_user"' in "".join([frame async for frame in first.body_iterator])
        original, = proposals
        offered = cards.reserve(browser, original.approval_id, chat_id=CHAT, link_id=LINK)
        cards.bind_receipt(offered.id, _confirmed(offered))
        bound = TelegramBinding("alice", session.id, session.incarnation_id, int(time.time()) - 10, LINK)
        authenticated = accept_telegram_update({
            "update_id": 825, "callback_query": {
                "from": {"id": CHAT, "is_bot": False}, "id": "verified-button",
                "data": offered.allow_code if choice == "allow_once" else offered.deny_code,
                "message": {"message_id": MESSAGE, "date": int(time.time()), "chat": {"id": CHAT, "type": "private"}},
            },
        }, bot_id=BOT, presented_secret="synthetic", configured_secret="synthetic", bindings={(CHAT, CHAT, None): bound})
        proof = cards.consume(authenticated)
        telegram = GatewayAdmission().admit(
            Principal("alice", "telegram", frozenset({"chat"})), session.id, lambda _: SessionOwnership("alice"),
        )

        def save(current, _manager, _sid, text, _metrics, **_options):
            current.history.append(ChatMessage("assistant", text, {"_db_id": "telegram-committed"}))

        options = dict(
            gateway=gateway, admission=telegram, session=session, request=ToolApprovalTurnRequest(original.approval_id, choice),
            session_manager=SimpleNamespace(), chat_handler=SimpleNamespace(upload_handler=None),
            chat_processor=SimpleNamespace(), privileges={}, global_disabled_tools=(),
            assistant_writer=save, interrupted_writer=lambda *_: None, approval_store=store,
            decision_fence=fence, event_journal=journal,
        )
        with pytest.raises(AdmissionDenied):
            start_restricted_notes_web_response(**options)
        assert store.peek(original.approval_id) is original

        async def continuation(_url, _model, _messages, **kwargs):
            assert choice == "allow_once"
            exact = kwargs["exact_approval"]
            assert exact.pending is original and exact.allow_remaining_actions is False
            assert kwargs["max_tool_calls"] == 1
            assert kwargs["request_authority"].grants == ()
            assert fence.status(owner="alice", session_id=session.id, approval_id=original.approval_id).state == "reserved"
            assert exact.claim(owner="alice", session_id=session.id, tool_name="manage_notes",
                               content=original.content, workspace=None)
            assert not exact.claim(owner="alice", session_id=session.id, tool_name="manage_notes",
                                   content=original.content, workspace=None)
            effects.append("one exact read")
            yield tool_event_frame({"type": "tool_start", "tool": "manage_notes", "round": 1})
            yield tool_event_frame({"type": "tool_output", "tool": "manage_notes", "round": 1,
                                    "exit_code": 0, "output": "Synthetic private Notes payload"})
            yield 'data: {"delta":"Reviewed result."}\n\n'
            yield "data: [DONE]\n\n"

        monkeypatch.setattr(runtime, "stream_agent_loop", continuation)
        response = start_restricted_notes_web_response(**options, telegram_decision=proof)
        frames = "".join([frame async for frame in response.body_iterator])
        assert "Synthetic private Notes payload" not in frames
        assert "message_saved" in frames
        expected_state = "completed" if choice == "allow_once" else "denied"
        assert fence.status(owner="alice", session_id=session.id, approval_id=original.approval_id).state == expected_state
        assert effects == (["one exact read"] if choice == "allow_once" else [])
        assert len(session.history) == 2
        with pytest.raises(AdmissionDenied):
            start_restricted_notes_web_response(**options, telegram_decision=proof)
    finally:
        await clear_runs(session.id)
