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


@pytest.mark.asyncio
@pytest.mark.parametrize("decision_index", [0, 1])
async def test_browser_transfer_and_real_poll_callback_keep_tool_data_in_mnerys(monkeypatch, tmp_path, decision_index):
    import asyncio
    import json
    from importlib import import_module
    from secrets import token_urlsafe

    from fastapi import FastAPI
    import httpx

    from core.auth import AuthManager
    from core.database import TelegramPollCursor
    from routes.auth_routes import SESSION_COOKIE, setup_auth_routes
    from routes import gateway_api
    from src import agent_runs
    from src.telegram_bot_api import TelegramBotApi
    from src.telegram_poll import run_telegram_poll_cycle
    from src.telegram_runtime import TelegramRuntime

    # Exercise the same cookie middleware and password exchange as the native app.
    # The prompt/Notes operation and Bot API remain local fixtures.
    native = import_module("app")
    auth = AuthManager(str(tmp_path / "auth.json"))
    account = {"username": "alice", "password": token_urlsafe(24)}
    monkeypatch.setattr(native, "auth_manager", auth)
    monkeypatch.setattr(native, "LOCALHOST_BYPASS", False)
    _browser, session, _ports, _web_writes, _partials, store, gateway, endpoints = route_fixture(monkeypatch)
    session.incarnation_id = "notes-poll-epoch"
    fence = chat_routes.server_notes_decision_fence()
    journal = chat_routes.server_notes_event_journal()
    factory = sessionmaker(bind=fence._engine)
    Base.metadata.create_all(fence._engine, tables=[
        Session.__table__, TelegramSessionLink.__table__, TelegramApprovalCard.__table__, TelegramPollCursor.__table__,
    ])
    with factory.begin() as db:
        db.add(Session(id=session.id, name="Notes", owner="alice", model=session.model,
                       endpoint_url=session.endpoint_url, incarnation_id=session.incarnation_id))
        db.add(TelegramSessionLink(bot_id=BOT, sender_id=CHAT, chat_id=CHAT, thread_key=0, owner="alice",
                                   session_id=session.id, incarnation_id=session.incarnation_id,
                                   linked_at=int(time.time()) - 10, link_id=LINK))
    app = FastAPI()
    app.add_middleware(native.AuthMiddleware)
    app.include_router(setup_auth_routes(auth))
    app.include_router(gateway_api.router)
    services = app.state
    services.gateway_turn_records = object()
    services.gateway_turns = gateway
    services.tool_approval_store = store
    services.session_manager = SimpleNamespace(get_session=lambda _: session)
    services.chat_handler = SimpleNamespace(upload_handler=None)
    services.chat_processor = SimpleNamespace()
    services.auth_manager = auth
    monkeypatch.setattr("routes.gateway_notes_adapter.server_notes_decision_fence", lambda: fence)
    monkeypatch.setattr("routes.gateway_notes_adapter.server_notes_event_journal", lambda: journal)
    monkeypatch.setattr("routes.chat_routes._clear_orphaned_session_endpoint", lambda *a, **k: False)
    # Patch the module the transport imports, not a stale package attribute
    # that an import-isolation fixture may have temporarily changed.
    chat_helpers = import_module("routes.chat_helpers")
    monkeypatch.setattr(chat_helpers, "resolve_session_auth", lambda *a, **k: None)

    def save(current, _manager, _sid, text, _metrics, **_options):
        current.history.append(ChatMessage("assistant", text, {"_db_id": "telegram-poll-saved"}))

    monkeypatch.setattr(chat_helpers, "save_assistant_response", save)
    events, published, answers = [], [], []

    def wire(path, raw):
        method, payload = path.rsplit("/", 1)[-1], json.loads(raw)
        if method == "sendMessage":
            published.append(payload)
            result = {"chat": {"id": CHAT}, "message_id": MESSAGE}
        elif method == "getUpdates":
            result = [event for event in events if event["update_id"] >= payload.get("offset", 0)]
        elif method == "answerCallbackQuery":
            answers.append(payload)
            result = True
        else:
            pytest.fail("Unexpected Bot API request")
        return 200, json.dumps({"ok": True, "result": result}).encode()

    api = TelegramBotApi(f"{BOT}:synthetic", transport=wire)
    conn = TelegramRuntime(services, factory, services.session_manager.get_session, api, enable_notes_reviews=True)
    conn.username = "fixture_notes_bot"
    services.telegram_runtime = conn
    pending, effects = [], []
    release_response = asyncio.Event()
    await open_pending_note(monkeypatch, pending, session, store)
    try:
        first = await endpoints["/api/chat_stream"](request({"message": "List my notes"}))
        assert '"type":"ask_user"' in "".join([frame async for frame in first.body_iterator])
        original, = pending
        original_run_id = agent_runs.get_run_id(session.id)
        assert original_run_id is not None
        assert published == []  # No automatic sharing when the Notes review appears.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mnerys.test") as client:
            req = {"session_id": session.id, "approval_id": original.approval_id, "chat_id": CHAT, "link_id": LINK}
            review_url = "/api/v1/telegram/notes-review"
            origin = {"Origin": "http://mnerys.test"}
            assert (await client.post(review_url, json=req, headers=origin)).status_code == 401
            assert (await client.post("/api/auth/setup", json=account)).status_code == 200
            login = await client.post("/api/auth/login", json=account)
            assert login.status_code == 200 and login.json() == {"ok": True, "username": "alice"}
            assert client.cookies.get(SESSION_COOKIE)
            assert (await client.post(review_url, json=req)).status_code == 403
            assert not published
            accepted = await client.post(review_url, json=req, headers=origin)
            assert accepted.status_code == 201 and accepted.json() == {"sent": True}
            assert accepted.headers["cache-control"] == "no-store"
        assert original.content not in repr(published) and original.approval_id not in repr(published)
        button = published[0]["reply_markup"]["inline_keyboard"][0][decision_index]["callback_data"]
        events.append({"update_id": 98, "callback_query": {
            "from": {"id": CHAT, "is_bot": False}, "id": "poll-callback", "data": button,
            "message": {"message_id": MESSAGE, "date": int(time.time()), "chat": {"id": CHAT, "type": "private"}},
        }})

        async def continuation(_url, _model, _messages, **kwargs):
            assert decision_index == 0, "Deny cannot call the model"
            exact = kwargs["exact_approval"]
            assert exact.pending is original and exact.allow_remaining_actions is False
            assert exact.claim(owner="alice", session_id=session.id, tool_name="manage_notes",
                               content=original.content, workspace=None)
            effects.append("exact")
            await release_response.wait()
            yield tool_event_frame({"type": "tool_start", "tool": "manage_notes", "round": 1})
            yield tool_event_frame({"type": "tool_output", "tool": "manage_notes", "round": 1, "exit_code": 0,
                                    "output": "Synthetic note value stays private"})
            yield 'data: {"delta":"Notes response remains in Mnerys."}\n\n'
            yield "data: [DONE]\n\n"

        monkeypatch.setattr(runtime, "stream_agent_loop", continuation)
        cycle = await run_telegram_poll_cycle(
            services, api=api, cursor=conn._cursor, enrollment=conn.enrollment,
            load_session=services.session_manager.get_session, on_approval_callback=conn.notes_reviews.handle_callback,
        )
        assert cycle.handled == 1 and conn._cursor.read().previous_id == 98
        assert answers == [{"callback_query_id": "poll-callback", "text": "Decision received"}]
        # The Bot API ACK is a receipt for the click, not completion.
        # Bind to the exact detached run registered by this callback and
        # await its terminal work rather than guessing how long persistence takes.
        run_id = agent_runs.get_run_id(session.id)
        assert run_id and run_id != original_run_id
        run = agent_runs.get_matching_run(session.id, run_id, mode="typed")
        assert run is not None and run.web_native_notes and run.task is not None
        if decision_index == 0:
            assert len(session.history) == 1
            assert not run.task.done()
            assert fence.status(owner="alice", session_id=session.id, approval_id=original.approval_id).state != "completed"
        release_response.set()
        await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
        assert run.status == "done", (
            run.outcome.state, run.outcome.failure_code, [event.type for event in run.buffer],
        )
        target_state = "completed" if decision_index == 0 else "denied"
        assert fence.status(owner="alice", session_id=session.id, approval_id=original.approval_id).state == target_state
        assert [message.role for message in session.history] == ["user", "assistant"]
        assert effects == (["exact"] if decision_index == 0 else [])
        expected_text = "Notes response remains in Mnerys." if decision_index == 0 else "The action was denied."
        assert session.history[-1].content == expected_text
        assert "Notes response" not in repr(published + answers)
        assert len(published) == 1
        assert store.peek(original.approval_id) is None
    finally:
        await clear_runs(session.id)
