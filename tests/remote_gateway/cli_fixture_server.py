"""Loopback acceptance server for the installed mnerys CLI (test-only).

Mounts the real Gateway v1 router with a synthetic bearer principal, a fake
composed stream, a real temporary SQLite database and the real durable
record store, so the acceptance tests exercise genuine HTTP, the real
detached run manager and the owner-scoped session surfaces without a
provider. Binds loopback only; total test surface.
"""

import asyncio
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core import database as core_database
from core.database import (
    Base,
    ChatMessage as DbChatMessage,
    GatewayApproval,
    GatewayTurn,
    GatewayTurnEvent,
    ModelEndpoint,
    ScheduledTask,
    TaskRun,
    TaskRunControl,
    TaskRunLease,
    NotificationLog,
    Session as DbSession,
)
from routes import gateway_api
from routes.chat_helpers import LegacyChatContextPorts
from routes.gateway_api import router as gateway_router
from src import gateway_image_input, llm_core
from src.database_schema import TaskRunUnconfirmedOutcome
from src.upload_handler import UploadHandler
from src.gateway_admission import Principal
from src.gateway_reminders import GatewayReminders
from src.gateway_turn_events import TurnEvent, TurnOutcome, TypedTurnDelivery
from src.gateway_turn_records import SqlTurnRecords
from routes.turn_view_routes import router as turn_view_router
from src.gateway_workflow_views import GatewayWorkflowViews
from src.turn_service import TurnService


def _principal(request):
    if request.headers.get("authorization") == "Bearer test-token":
        return Principal("alice", "bearer", frozenset({"chat"}))
    if request.headers.get("authorization") == "Bearer other-test-token":
        return Principal("bob", "bearer", frozenset({"chat"}))
    owner = {"owner-cookie": "alice", "other-cookie": "bob"}.get(request.cookies.get("odysseus_session"))
    return Principal(owner, "browser", frozenset())


gateway_api.principal_for_chat_request = _principal

# The fixture has no live model provider: answer the registry probe with a
# stable model list, exactly one chat model plus noise, for every endpoint.
llm_core.list_model_ids = lambda *_a, **_k: [
    "text-embedding-noise", "vendor/m3-flash",
]


class FixtureManager:
    """The manager surface the v1 routes need, backed by the real DB."""

    def __init__(self, factory):
        self.factory = factory
        self.sessions: dict = {}
        import os

        if os.environ.get("FIXTURE_SEED_SESSION", "1") != "0":
            self.sessions["session-1"] = SimpleNamespace(
                id="session-1", owner="alice", name="Acceptance", model="m1",
                incognito=False, incarnation_id="epoch-a",
            )

    def get_session(self, session_id: str):
        if session_id in self.sessions:
            return self.sessions[session_id]
        with self.factory() as db:
            row = db.query(DbSession).filter(DbSession.id == session_id).first()
            if row is None:
                raise KeyError(session_id)
            return SimpleNamespace(
                id=row.id, name=row.name, model=row.model,
                endpoint_url=row.endpoint_url, endpoint_id=row.endpoint_id,
                headers=row.headers or {}, incarnation_id=row.incarnation_id,
                owner=row.owner, incognito=False,
            )

    def create_session(self, *, session_id: str, name: str, endpoint_url: str,
                       model: str, owner: str, endpoint_id=None, **_kwargs):
        now = datetime.now(timezone.utc)
        incarnation = uuid.uuid4().hex
        with self.factory() as db:
            db.add(DbSession(
                id=session_id, name=name, endpoint_url=endpoint_url,
                model=model, owner=owner, endpoint_id=endpoint_id,
                revision=0, incarnation_id=incarnation,
                created_at=now, updated_at=now,
            ))
            db.commit()
        session = SimpleNamespace(
            id=session_id, name=name, endpoint_url=endpoint_url, model=model,
            owner=owner, endpoint_id=endpoint_id, headers={},
            incarnation_id=incarnation, revision=0, incognito=False,
            thinking_mode="off",
        )
        self.sessions[session_id] = session
        return session

    def update_session_name(self, session_id: str, name: str):
        with self.factory() as db:
            row = db.query(DbSession).filter(DbSession.id == session_id).first()
            if row is not None:
                row.name = name
                db.commit()
        if session_id in self.sessions:
            self.sessions[session_id].name = name


class FakeComposer:
    """The composer facade contract with a synthetic completed stream."""

    def open_composed_text_events(
        self, admission, session, *, context_owner, request, ports,
        chat_handler, chat_processor, settings, client_rendering,
        records=None, turn_id=None, persistence=None,
    ):
        outcome = TurnOutcome()
        message = request.message
        stuck = message == "wait-turn"
        deltas = [{"text": "Olá, CLI!"}]
        if request.sealed_image is not None:
            parts = request.sealed_image.parts(
                message, upload_handler=chat_handler.upload_handler, ports=ports,
            )
            assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
            deltas = [{"text": "Fixture image came through the CLI."}]
        if stuck:
            deltas = [{"text": "partial"}]
        elif message == "wait-for-saved-view":
            deltas = [{"text": "Olá, CLI! <em>literal</em>"}]
        elif message == "watch-visible-preview":
            deltas = [{"text": "First <i>preview</i>"}, {"text": " and second."}]

        async def frames():
            async def event(kind, payload):
                outcome.last_sequence += 1
                if records is not None:
                    records.append_event(
                        turn_id=turn_id, owner=context_owner, sequence=outcome.last_sequence,
                        kind=kind, payload=payload,
                    )
                return TurnEvent(outcome.last_sequence, kind, payload)

            if message == "wait-for-saved-view":
                await asyncio.sleep(3.0)
            for delta in deltas:
                yield await event("message.delta", delta)
                if message == "watch-visible-preview":
                    yield await event("tool.completed", {"text": "private tool-shaped metadata"})
                    await asyncio.sleep(2.5)
                if stuck:
                    # Keep an actual live worker until the CLI cancels it.
                    await asyncio.Event().wait()
            if not stuck:
                outcome.content = "".join(delta["text"] for delta in deltas)
                outcome.state = "completed"
                if message == "watch-visible-preview":
                    outcome.content = "Canonical final <em>literal</em>."
                yield await event("message.final", {"text": outcome.content})
                yield await event("turn.completed", {})

        return TypedTurnDelivery(events=frames(), outcome=outcome, turn_id=turn_id)


class StubStore:
    def peek(self, _approval_id):
        return None

    def retire_for_session(self, **kwargs):
        return False


engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"timeout": 15, "check_same_thread": False},
    poolclass=StaticPool,
)
Base.metadata.create_all(bind=engine, tables=[
    DbSession.__table__, DbChatMessage.__table__, ModelEndpoint.__table__,
    GatewayTurn.__table__, GatewayTurnEvent.__table__, GatewayApproval.__table__,
    ScheduledTask.__table__, TaskRun.__table__, TaskRunLease.__table__,
    TaskRunControl.__table__, TaskRunUnconfirmedOutcome.__table__, NotificationLog.__table__,
])
factory = sessionmaker(bind=engine, expire_on_commit=False)
# The v1 routes open their own sessions through core.database.SessionLocal;
# point that binding at the fixture engine so the real router reads and
# writes the same isolated database (the lazy in-route imports resolve this
# attribute at call time).
core_database.SessionLocal = factory
with factory() as db:
    db.add(ModelEndpoint(
        id="ep-fixture", name="Fixture endpoint",
        base_url="http://127.0.0.1:9/v1", api_key=None,
        is_enabled=True, owner="alice",
    ))
    db.add(ScheduledTask(id="reminder", owner="alice", name="Example reminder", status="paused", schedule="once"))
    db.add(ScheduledTask(id="foreign", owner="bob", name="Hidden from Alice", status="paused", schedule="once"))
    db.flush()
    if os.environ.get("FIXTURE_SEED_SESSION", "1") != "0":
        db.add(DbSession(id="session-1", name="Acceptance", owner="alice", model="m1",
                         endpoint_url="http://127.0.0.1:9/v1", incarnation_id="epoch-a", revision=0))
        db.flush()
        db.add(DbChatMessage(id="saved-message", session_id="session-1", role="user",
                             content="Saved conversation text.", meta_data='{"internal": "fixture"}'))
    db.add(TaskRun(id="fixture-run", task_id="reminder", status="success"))
    db.add(NotificationLog(id="fixture-notice", owner="alice", task_id="reminder", task_name="Example reminder", status="success"))
    db.commit()

app = FastAPI()
app.state.gateway_workflow_views = GatewayWorkflowViews(factory)
if prefs_path := os.environ.get("MNERYS_TEST_FIXTURE_PREFS_PATH"):
    from routes import prefs_routes

    prefs_routes.PREFS_FILE = prefs_path
    app.state.auth_manager = SimpleNamespace(
        users={"alice": {"created": 100.0}}, get_privileges=lambda _owner: {},
        get_username_for_token={"owner-cookie": "alice", "other-cookie": "bob"}.get,
    )
    app.state.gateway_reminders = GatewayReminders(factory, {"alice": 100.0}.get)
app.state.session_manager = FixtureManager(factory)
app.state.gateway_turns = FakeComposer()
app.state.turn_service = TurnService()
app.state.chat_handler = SimpleNamespace()
if prefs_path:
    # Real image imports and registry checks, synthetic provider capability.
    image_root = Path(prefs_path).parent / "image-fixture-state"
    image_root.mkdir(exist_ok=True)
    app.state.chat_handler.upload_handler = UploadHandler(str(image_root), str(image_root / "uploads"))
    app.state.text_persistence = object()
    with factory.begin() as db:
        db.add(DbSession(
            id="image-session", name="Image acceptance", owner="alice", model="vendor/m3-flash",
            endpoint_id="ep-fixture", endpoint_url="http://127.0.0.1:9/v1/chat/completions",
            incarnation_id="image-epoch", revision=0,
        ))
    gateway_image_input.has_cached_image_input = lambda model, url: (
        model == "vendor/m3-flash" and url == "http://127.0.0.1:9/v1/chat/completions"
    )

app.state.chat_processor = SimpleNamespace()
# Use the same owner-scoped upload manifest as the production Gateway.
app.state.chat_context_ports = LegacyChatContextPorts()
app.state.tool_approval_store = StubStore()
app.state.model_discovery = [
    {"id": "m1", "host": "example.com"},
    {"id": "fixture-vision", "endpoint_id": "native", "image_input_cached": True},
    {"id": "fixture-vision", "endpoint_id": "proxy"},
]
app.state.tool_discovery = ["manage_notes"]
app.state.gateway_turn_records = SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)
app.include_router(gateway_router)
app.include_router(turn_view_router)
app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[2] / "static"), name="static")


@app.get("/api/health")
async def health():
    return {"status": "ok"}



# Deliberately isolated from turn execution/admission: these controls only
# exist in the loopback fixture. Web and CLI use the normal read routes.
@app.post("/__fixture__/saved-review")
def seed_saved_review():
    turn_id = uuid.uuid4().hex
    approval_id = uuid.uuid4().hex
    records = app.state.gateway_turn_records
    records.open_turn(
        turn_id=turn_id, owner="alice", session_id="session-1",
        incarnation_id="epoch-a", policy_version="web-recovery-v1",
    )
    records.record_approval(
        approval_id=approval_id, owner="alice", session_id="session-1",
        incarnation_id="epoch-a", turn_id=turn_id, tool_name="fixture_review",
        operation_digest="a" * 64, resource_identity=None, effective_authority=None,
        expires_at=None, web_projection=True,
    )
    assert records.finalize_with_event(
        turn_id=turn_id, owner="alice", status="awaiting_approval",
        kind="turn.awaiting_approval", payload={"approval_id": approval_id},
    )
    # Mark only these test rows as owned by a process before the next cutoff.
    with factory.begin() as db:
        db.get(GatewayTurn, turn_id).created_at = datetime(2000, 1, 1)
        db.get(GatewayApproval, approval_id).created_at = datetime(2000, 1, 1)
    return {"turn_id": turn_id}


@app.post("/__fixture__/reconcile-saved-review")
def reconcile_saved_review():
    records = SqlTurnRecords(factory, GatewayTurn, GatewayTurnEvent, GatewayApproval)
    return {"interrupted": records.interrupt_stale_turns(before=datetime(2001, 1, 1, tzinfo=timezone.utc))}
