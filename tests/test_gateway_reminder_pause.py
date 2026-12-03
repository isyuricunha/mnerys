"""A paused private reminder can only be rearmed on a reviewed revision."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event

from core.database import NotificationLog, TaskRun
from routes import gateway_api
from src.gateway_admission import Principal
from src.gateway_reminders import GatewayReminders, ReminderConflict
from tests.test_gateway_reminders import NOW, _create, service
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


def test_pause_then_explicit_resume_preserves_one_key_and_one_receipt(service):
    adapter, factory, accounts, _ = service
    initial, _ = _create(adapter)
    key, scope = initial["id"], {"owner": "alice", "epoch": 100.0}
    later = NOW + timedelta(days=2)
    pause = adapter.pause(key, **scope, expected_revision=0)
    assert pause["status"] == "paused" and pause["revision"] == 1
    assert adapter.pause(key, **scope, expected_revision=0) == pause
    assert _create(adapter) == (pause, True)
    adapter = GatewayReminders(factory, accounts.get)
    assert adapter.list_for_owner(**scope, limit=10, include_paused=True)["reminders"] == [pause]
    assert adapter.dispatch(NOW + timedelta(days=1)) == []
    assert adapter.next_due() is None
    with pytest.raises(ReminderConflict):
        adapter.reschedule(key, **scope, expected_revision=1, scheduled_at=later, now=NOW)
    with pytest.raises(ValueError, match="future"):
        adapter.reschedule(key, **scope, expected_revision=1, resume=True, scheduled_at=NOW, now=NOW)
    with pytest.raises(ReminderConflict):
        adapter.reschedule(key, **scope, expected_revision=0, resume=True, scheduled_at=later, now=NOW)
    active = adapter.reschedule(key, **scope, expected_revision=1, resume=True, scheduled_at=later, now=NOW)
    assert active["status"] == "active" and active["revision"] == 2
    assert _create(adapter) == (active, True)
    with pytest.raises(ReminderConflict):
        adapter.reschedule(key, **scope, expected_revision=1, scheduled_at=later, now=NOW)
    assert adapter.reschedule(key, **scope, expected_revision=1, resume=True, scheduled_at=later, now=NOW) == active
    assert len(adapter.dispatch(later)) == 1
    assert adapter.dispatch(later + timedelta(minutes=1)) == []
    retry = adapter.reschedule(key, **scope, expected_revision=1, resume=True, scheduled_at=later, now=NOW)
    assert retry["status"] == "completed" and retry["revision"] == 2
    with factory() as db:
        assert db.query(TaskRun).count() == db.query(NotificationLog).count() == 1


def test_paused_reminder_can_be_cancelled_but_not_reopened(service):
    adapter, factory, _, _ = service
    initial, _ = _create(adapter)
    key, scope = initial["id"], {"owner": "alice", "epoch": 100.0}
    assert adapter.pause(key, owner="bob", epoch=200.0, expected_revision=0) is None
    adapter.pause(key, **scope, expected_revision=0)
    with pytest.raises(ReminderConflict):
        adapter.cancel(key, **scope, expected_revision=0)
    cancelled = adapter.cancel(key, **scope, expected_revision=1)
    assert cancelled["status"] == "cancelled"
    assert adapter.cancel(key, **scope, expected_revision=1) == cancelled
    with pytest.raises(ReminderConflict):
        adapter.reschedule(key, **scope, expected_revision=1, resume=True,
                           scheduled_at=NOW + timedelta(hours=1), now=NOW)
    assert not adapter.dispatch(NOW + timedelta(hours=2))
    with factory() as db:
        assert db.query(TaskRun).count() == db.query(NotificationLog).count() == 0


def test_pause_loses_cleanly_if_delivery_has_just_committed(service):
    adapter, _, _, engine = service
    if engine.dialect.name != "postgresql":
        pytest.skip("Exercise competing writes against PostgreSQL row semantics")
    initial, _ = _create(adapter)
    captured = []

    def commit_delivery(conn, cursor, sql, parameters, context, executemany):
        if not captured and sql.lstrip().upper().startswith("UPDATE SCHEDULED_TASKS"):
            captured.append(None)
            captured[0] = adapter.dispatch(NOW + timedelta(seconds=2))

    event.listen(engine, "before_cursor_execute", commit_delivery)
    try:
        with pytest.raises(ReminderConflict):
            adapter.pause(initial["id"], owner="alice", epoch=100, expected_revision=0)
    finally:
        event.remove(engine, "before_cursor_execute", commit_delivery)
    assert len(captured[0]) == 1
    assert adapter.dispatch(NOW + timedelta(minutes=1)) == []


def test_lifecycle_requires_current_owner_and_supports_legacy_list(service, monkeypatch):
    adapter, _, _, _ = service
    app = FastAPI()
    app.state.gateway_reminders = adapter
    app.state.auth_manager = SimpleNamespace(users={"alice": {"created": 100.0}, "bob": {"created": 200.0}})
    app.include_router(gateway_api.router)
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: Principal(
        request.headers.get("x-fixture-owner"), request.headers.get("x-fixture-client", "browser"),
    ))
    now = datetime.now(timezone.utc)
    initial = (now + timedelta(hours=1)).isoformat()
    next_at = (now + timedelta(hours=2)).isoformat()
    root = "/api/v1/workflows/reminders"
    web = {"X-Fixture-Owner": "alice", "Origin": "http://fixture"}
    cli = {"X-Fixture-Owner": "alice", "X-Fixture-Client": "bearer"}
    other = web | {"X-Fixture-Owner": "bob"}
    with TestClient(app, base_url="http://fixture") as client:
        first = client.post(root, headers=web, json={
            "key": "new-state-fixture", "name": "Check", "message": "Only here", "scheduled_at": initial,
        })
        assert first.status_code == 201, first.text
        key = first.json()["id"]
        pause = f"{root}/{key}/pause"
        resume = f"{root}/{key}/resume"
        assert client.patch(pause, headers=other, json={"expected_revision": 0}).status_code == 404
        assert client.patch(pause, headers=web | {"Origin": "https://elsewhere.invalid"},
                            json={"expected_revision": 0}).status_code == 403
        result = client.patch(pause, headers=cli, json={"expected_revision": 0})
        assert result.status_code == 200 and result.json()["status"] == "paused"
        assert client.get(root, headers=web).json()["reminders"] == []
        listed = client.get(root + "?include_paused=true", headers=web).json()
        assert listed["pause_resume"] is True and listed["reminders"] == [result.json()]
        app.state.gateway_reminders_scheduling = False
        resumed = {"expected_revision": 1, "scheduled_at": next_at}
        assert client.patch(resume, headers=web, json=resumed).status_code == 503
        app.state.gateway_reminders_scheduling = True
        fetched = client.patch(resume, headers=web, json=resumed)
        assert fetched.status_code == 200 and fetched.json()["status"] == "active"
        assert client.get(root, headers=cli).json()["reminders"] == [fetched.json()]
