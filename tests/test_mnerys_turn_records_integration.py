"""M2.3 integration: the composed typed turn persists durable events.

A real composed turn (admission -> composer -> inherited Agent Loop ->
typed adapter) writes its sanitized events and exactly-once terminal into
SqlTurnRecords, and a fresh interpreter can read the finalized turn.
"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from core.database import (
    GatewayApproval, GatewayTurn, GatewayTurnEvent, Base, ChatMessage as DbChatMessage, Session as DbSession,
)
from src import turn_service as runtime
from src.gateway_turn_records import SqlTurnRecords, TurnRecordError
from src.gateway_turns import GatewayTurns
from src.turn_service import TurnService
from tests.test_mnerys_gateway_composed_tools import configured


@pytest.fixture(params=["sqlite", "postgres"], ids=["SQLite", "PostgreSQL17"])
def records_engine(request, tmp_path):
    if request.param == "sqlite":
        engine = create_engine(
            f"sqlite:///{tmp_path / 'records.sqlite'}",
            connect_args={"timeout": 15},
        )
    else:
        dsn = os.environ.get("MNERYS_M1_PG_TEST_DSN")
        if not dsn:
            pytest.skip("Disposable PostgreSQL 17 fixture not supplied")
        url = make_url(dsn)
        if url.host != "127.0.0.1" or url.port is None:
            raise RuntimeError("Refusing a non-loopback PostgreSQL test connection")
        engine = create_engine(
            dsn, connect_args={
                "options": "-c statement_timeout=5000 -c lock_timeout=4000 -c timezone=America/Sao_Paulo",
            },
        )
        with engine.connect() as connection:
            db_name, role, version = connection.execute(
                text("SELECT current_database(), current_user, current_setting('server_version_num')")
            ).one()
        if db_name != "mnerys_m1_isolated" or role != "mnerys_m1_test" or not str(version).startswith("17"):
            engine.dispose()
            raise RuntimeError("Refusing to run against a non-isolated PostgreSQL 17 database")
    try:
        Base.metadata.create_all(bind=engine, tables=[
            GatewayTurn.__table__, GatewayTurnEvent.__table__,
            GatewayApproval.__table__, DbSession.__table__, DbChatMessage.__table__,
        ])
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        yield factory, engine
    finally:
        engine.dispose()


def _records(factory):
    return SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)


async def _run_composed_turn(records, monkeypatch):
    from src.agent_tool_events import tool_event_frame

    admission, session, _ports, options = configured(monkeypatch)
    session.incarnation_id = "epoch-a"

    async def model(_url, _name, _messages, **kwargs):
        yield tool_event_frame({
            "type": "tool_start", "tool": "manage_notes", "round": 1,
        })
        yield tool_event_frame({
            "type": "tool_output", "tool": "manage_notes", "round": 1,
            "exit_code": 0, "output": "PRIVATE",
        })
        yield 'data: {"delta":"Durable answer."}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(runtime, "stream_agent_loop", model)
    delivery = GatewayTurns(TurnService()).open_composed_text_events(
        admission, session,
        records=records,
        ports=_ports,
        chat_handler=options["chat_handler"],
        chat_processor=options["chat_processor"],
        context_owner=admission.principal.owner_id,
        request=options["request"],
        settings=options["settings"],
    )
    events = [event async for event in delivery.events]
    assert delivery.outcome.state == "completed"
    assert delivery.turn_id is not None
    return admission, delivery.turn_id, [event.type for event in events]


@pytest.mark.asyncio
async def test_composed_turn_persists_events_and_finalizes_once(records_engine, monkeypatch):
    factory, _engine = records_engine
    records = _records(factory)
    _admission, turn_id, kinds = await _run_composed_turn(records, monkeypatch)

    turn = records.read_turn(turn_id=turn_id, owner="alice")
    assert turn["status"] == "completed"
    stored = list(records.iter_events(turn_id=turn_id, owner="alice"))
    assert [item["kind"] for item in stored] == kinds
    assert any(item["kind"] == "message.delta" for item in stored)
    assert records.finalize_turn(turn_id=turn_id, owner="alice", status="completed") is False
    assert records.finalize_turn(turn_id=turn_id, owner="alice", status="cancelled") is False
    with pytest.raises(TurnRecordError, match="terminal"):
        records.append_event(
            turn_id=turn_id, owner="alice", sequence=999,
            kind="message.delta", payload={"text": "late"},
        )


@pytest.mark.asyncio
async def test_cancelled_turn_finalizes_as_cancelled(records_engine, monkeypatch):
    factory, _engine = records_engine
    records = _records(factory)
    admission, session, _ports, options = configured(monkeypatch)
    session.incarnation_id = "epoch-a"

    async def model(_url, _name, _messages, **kwargs):
        yield 'data: {"delta":"Partial"}\n\n'
        raise asyncio.CancelledError()

    monkeypatch.setattr(runtime, "stream_agent_loop", model)
    delivery = GatewayTurns(TurnService()).open_composed_text_events(
        admission, session,
        records=records,
        ports=_ports,
        chat_handler=options["chat_handler"],
        chat_processor=options["chat_processor"],
        context_owner=admission.principal.owner_id,
        request=options["request"],
        settings=options["settings"],
    )
    with pytest.raises(asyncio.CancelledError):
        [event async for event in delivery.events]
    assert records.read_turn(turn_id=delivery.turn_id, owner="alice")["status"] == "cancelled"


def test_durable_approval_is_sealed_and_consumed_once(records_engine):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src.agent_runtime.authority import RequestAuthority
    from src.gateway_admission import (
        AdmissionDenied, GatewayAdmission, Principal, SessionOwnership,
    )
    from src.gateway_turns import GatewayTurns
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import capabilities_for_action

    factory, _engine = records_engine
    records = _records(factory)
    store = ToolApprovalStore()
    pending = store.create(
        owner="alice", session_id="session-1", origin_run_id="run-1",
        tool_name="manage_notes", content='{"action":"list"}',
        workspace=None, external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("manage_notes", '{"action":"list"}'),
        request_authority=RequestAuthority.empty(owner="alice", session_id="session-1"),
    )
    admission = GatewayAdmission().admit(
        Principal("alice", "browser", frozenset()), "session-1",
        lambda _: SessionOwnership(owner_id="alice"),
    )
    session = SimpleNamespace(id="session-1", owner="alice", incarnation_id="epoch-a")
    decision = GatewayTurns(Mock()).decide_tool_approval(
        admission, pending.approval_id, "approve",
        plan_mode=False, internal_tool_request=False, store=store,
        records=records, session=session,
    )
    assert decision.decision == "approve"
    with records.session_factory() as db:
        row = db.get(GatewayApproval, str(pending.approval_id))
        assert row is not None
        assert row.status == "consumed"
        assert row.decision == "approve"
        assert row.owner == "alice"
        assert row.session_id == "session-1"
        assert row.incarnation_id == "epoch-a"
        assert row.turn_id == pending.origin_run_id
        assert row.tool_name == "manage_notes"
        assert row.operation_digest == pending.digest
    # Replay of the same card is refused before any durable write.
    with pytest.raises(AdmissionDenied):
        GatewayTurns(Mock()).decide_tool_approval(
            admission, pending.approval_id, "approve",
            plan_mode=False, internal_tool_request=False, store=store,
            records=records, session=session,
        )
    with records.session_factory() as db:
        row = db.get(GatewayApproval, str(pending.approval_id))
        assert row.status == "consumed"
        assert row.decision == "approve"


def test_finalized_turn_is_readable_by_a_fresh_interpreter(records_engine):
    factory, engine = records_engine
    if engine.dialect.name != "sqlite":
        pytest.skip("Fresh-interpreter subprocess test uses the SQLite file")
    records = _records(factory)
    records.open_turn(
        owner="alice", session_id="session-1", incarnation_id="epoch-a",
        turn_id="restart-turn",
    )
    records.append_event(
        turn_id="restart-turn", owner="alice", sequence=1,
        kind="message.delta", payload={"text": "survives"},
    )
    records.finalize_turn(turn_id="restart-turn", owner="alice", status="completed")
    url = str(engine.url)
    repo = str(Path(__file__).resolve().parents[1])
    env = dict(
        os.environ, DATABASE_URL="sqlite:///:memory:",
        PYTHONPATH=repo + os.pathsep + os.environ.get("PYTHONPATH", ""),
    )
    script = (
        "from sqlalchemy import create_engine;"
        "from sqlalchemy.orm import sessionmaker;"
        "from core.database import GatewayTurn, GatewayTurnEvent, GatewayApproval, Base;"
        "from src.gateway_turn_records import SqlTurnRecords;"
        f"e = create_engine({url!r});"
        "Base.metadata.create_all(bind=e, tables=[GatewayTurn.__table__, GatewayTurnEvent.__table__, GatewayApproval.__table__]);"
        "r = SqlTurnRecords(sessionmaker(bind=e), GatewayTurn, GatewayTurnEvent, GatewayApproval);"
        "t = r.read_turn(turn_id='restart-turn', owner='alice');"
        "assert t and t['status'] == 'completed', t;"
        "evs = list(r.iter_events(turn_id='restart-turn', owner='alice'));"
        "assert evs[0]['kind'] == 'message.delta' and evs[0]['payload'] == {'text': 'survives'}, evs;"
        "assert r.read_turn(turn_id='restart-turn', owner='bob') is None;"
        "print('TURN_RESTART_READ_OK')"
    )
    job = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, timeout=120, env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
        check=True,
    )
    assert "TURN_RESTART_READ_OK" in job.stdout


def test_saved_turn_view_projects_final_only_for_current_owned_incarnation(records_engine):
    from uuid import uuid4

    factory, _ = records_engine
    records = _records(factory)
    sid, incarnation, turn = (uuid4().hex for _ in range(3))
    owner = "local-fixture-owner"
    with factory.begin() as db:
        db.add(DbSession(id=sid, owner=owner, incarnation_id=incarnation,
                         name="Fixture", endpoint_url="http://127.0.0.1:9/v1", model="fixture"))
    records.open_turn(owner=owner, session_id=sid, incarnation_id=incarnation, turn_id=turn)
    records.append_event(turn_id=turn, owner=owner, sequence=1, kind="message.delta",
                         payload={"text": "Uncommitted partial"})
    records.append_event(turn_id=turn, owner=owner, sequence=2, kind="tool.completed",
                         payload={"text": "Not visible to the watcher"})
    records.append_event(turn_id=turn, owner=owner, sequence=4, kind="message.delta",
                         payload={"text": " and a continuation", "extra": "Not part of the view"})
    records.append_event(turn_id=turn, owner=owner, sequence=5, kind="message.final",
                         payload={"text": "Saved text", "extra": "Not part of the view"})
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner) == {
        "status": "running", "text": None,
    }
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=1) == {
        "status": "running", "text": None, "preview": " and a continuation", "next_after_text": 4,
    }
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=4) == {
        "status": "running", "text": None, "preview": "", "next_after_text": 4,
    }
    assert records.read_current_session_turn_view(turn_id=turn, owner="other-fixture-owner", after_text=0) is None
    records.finalize_turn(turn_id=turn, owner=owner, status="completed")
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=4) == {
        "status": "completed", "text": "Saved text", "preview": "", "next_after_text": 4,
    }
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner) == {
        "status": "completed", "text": "Saved text",
    }
    assert records.read_current_session_turn_view(turn_id=turn, owner="other-fixture-owner") is None
    with factory.begin() as db:
        db.get(DbSession, sid).incarnation_id = "another-lifetime"
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner) is None
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=0) is None


def test_current_view_preview_is_bounded_and_never_promotes_partial_text(records_engine):
    from uuid import uuid4

    factory, _ = records_engine
    records = _records(factory)
    sid, incarnation, turn = (uuid4().hex for _ in range(3))
    owner = "local-preview-fixture"
    with factory.begin() as db:
        db.add(DbSession(id=sid, owner=owner, incarnation_id=incarnation,
                         name="Fixture", endpoint_url="http://127.0.0.1:9/v1", model="fixture"))
    records.open_turn(owner=owner, session_id=sid, incarnation_id=incarnation, turn_id=turn)
    for sequence, delta in [(1, "é" * 16380), (3, "two segments"), (4, "界" * 17000)]:
        records.append_event(turn_id=turn, owner=owner, sequence=sequence, kind="message.delta",
                             payload={"text": delta})
    first = records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=0)
    assert first == {"status": "running", "text": None, "preview": "é" * 16380, "next_after_text": 1}
    second = records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=1)
    assert second == {"status": "running", "text": None, "preview": "two segments", "next_after_text": 3}
    last = records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=3)
    assert last == {"status": "running", "text": None, "preview": "界" * 16383 + "…", "next_after_text": 4}
    records.finalize_turn(turn_id=turn, owner=owner, status="failed")
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=0) == {
        "status": "failed", "text": None, "preview": "", "next_after_text": 0,
    }


def test_web_assistant_receipt_never_outlives_its_visible_message(records_engine):
    from uuid import uuid4

    factory, _ = records_engine
    records = _records(factory)
    sid, foreign_sid, incarnation, turn, receipt, foreign_receipt, foreign_turn = (
        uuid4().hex for _ in range(7)
    )
    owner = "web-receipt-fixture"
    with factory.begin() as db:
        for target, person in ((sid, owner), (foreign_sid, "someone-else")):
            db.add(DbSession(id=target, owner=person, incarnation_id=incarnation,
                             name="Fixture", endpoint_url="http://127.0.0.1:9/v1", model="fixture"))
        db.flush()
        for target, message_id in ((sid, receipt), (foreign_sid, foreign_receipt)):
            db.add(DbChatMessage(id=message_id, session_id=target, role="assistant", content="Original answer"))
    for token, linked_message in ((turn, receipt), (foreign_turn, foreign_receipt)):
        records.open_turn(owner=owner, session_id=sid, incarnation_id=incarnation,
                          turn_id=token, policy_version="web-recovery-v1")
        records.finalize_with_event(turn_id=token, owner=owner, status="completed",
                                    kind="turn.completed", payload={"assistant_receipt": linked_message})
    for cursor in (None, 0):
        assert records.read_current_session_turn_view(turn_id=turn, owner=owner, after_text=cursor)["text"] == "Original answer"
        assert records.read_current_session_turn_view(turn_id=foreign_turn, owner=owner, after_text=cursor)["text"] is None
    assert records.read_current_session_turn_view(turn_id=turn, owner="someone-else") is None
    with factory.begin() as db:
        db.get(DbChatMessage, receipt).content = "Edited answer"
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner)["text"] == "Edited answer"
    with factory.begin() as db:
        db.get(DbChatMessage, receipt).meta_data = '{"hidden":true}'
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner)["text"] is None
    with factory.begin() as db:
        db.delete(db.get(DbChatMessage, receipt))
    assert records.read_current_session_turn_view(turn_id=turn, owner=owner)["text"] is None
    stored = list(records.iter_events(turn_id=turn, owner=owner))
    assert [row["payload"] for row in stored] == [{"assistant_receipt": receipt}]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["untrusted_frame", "ambiguous_writer", "failed_writer"])
async def test_web_recovery_never_publishes_an_unconfirmed_assistant_reference(records_engine, scenario):
    from uuid import uuid4

    from src.gateway_web_recovery import WebRunJournal

    factory, _ = records_engine
    records = _records(factory)
    journal = WebRunJournal(records, owner="alice", session_id=uuid4().hex, incarnation_id=uuid4().hex)

    async def frames():
        yield 'data: {"type":"message_saved","id":"not-a-trusted-receipt"}\n\n'
        if scenario == "ambiguous_writer":
            journal.observe_saved_assistant("assistant-one")
            journal.observe_saved_assistant("assistant-two")
        if scenario == "failed_writer":
            journal.observe_saved_assistant("assistant-one")
            yield 'event: error\ndata: {"code":"fixture-failed"}\n\n'
        yield "data: [DONE]\n\n"

    assert [frame async for frame in journal.wrap(frames())]
    events = list(records.iter_events(turn_id=journal.turn_id, owner="alice"))
    assert len(events) == 1 and "assistant_receipt" not in events[0]["payload"]
    assert events[0]["kind"] == ("turn.failed" if scenario == "failed_writer" else "turn.completed")


def test_saved_turn_list_uses_current_owner_lifetime_and_a_bounded_order(records_engine):
    from datetime import datetime
    from uuid import uuid4

    factory, _ = records_engine
    records = _records(factory)
    session_id, hidden_id, empty_id, stale, first, second = (uuid4().hex for _ in range(6))
    owner = "turn-list-fixture"
    with factory.begin() as db:
        for sid, label in ((session_id, "Visible"), (hidden_id, "[CMP] Hidden"), (empty_id, "Empty")):
            db.add(DbSession(id=sid, owner=owner, incarnation_id="current", name=label,
                             endpoint_url="http://127.0.0.1:9/v1", model="fixture"))
    for identifier, lifetime, day in ((first, "current", 1), (second, "current", 2), (stale, "retired", 3)):
        records.open_turn(owner=owner, session_id=session_id, incarnation_id=lifetime, turn_id=identifier)
        with factory.begin() as db:
            db.get(GatewayTurn, identifier).created_at = datetime(2026, 12, day)
    assert records.list_current_session_turns(session_id=session_id, owner=owner, limit=1) == [
        {"turn_id": second, "status": "running", "created_at": "2026-12-02T00:00:00Z"},
    ]
    assert [row["turn_id"] for row in records.list_current_session_turns(
        session_id=session_id, owner=owner, limit=100,
    )] == [second, first]
    assert records.list_current_session_turns(session_id=session_id, owner="foreign", limit=1) is None
    assert records.list_current_session_turns(session_id=hidden_id, owner=owner, limit=1) is None
    assert records.list_current_session_turns(session_id=empty_id, owner=owner, limit=1) == []
