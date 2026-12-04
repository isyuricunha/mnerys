"""Same local reservation and receipt behavior on SQLite and PostgreSQL 17."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from core.database import NotificationLog, ScheduledTask, TaskRun
from src.gateway_reminders import GatewayReminders, ReminderConflict
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database

NOW = datetime(2090, 12, 3, 12, 0)


@pytest.fixture
def service(isolated_legacy_session_database):
    _, _, engine, *_ = isolated_legacy_session_database
    accounts = {"alice": 100.0, "bob": 200.0}
    factory = sessionmaker(bind=engine)
    return GatewayReminders(factory, accounts.get), factory, accounts, engine


def _create(service, **overrides):
    return service.create(**({
        "owner": "alice", "epoch": 100.0, "key": "fixture-once", "name": "Water plants",
        "message": "The reminder is literal text.", "scheduled_at": NOW + timedelta(seconds=1), "now": NOW,
    } | overrides))


def test_pending_replay_expiry_revocation_and_cancellation(service):
    adapter, factory, accounts, _ = service
    pending, replayed = _create(adapter)
    assert not replayed and pending["status"] == "active"
    assert adapter.next_due() == NOW + timedelta(seconds=1)
    with factory() as db:
        task = db.get(ScheduledTask, pending["id"])
        assert task.task_type == "action" and task.next_run is None
        assert not task.notifications_enabled
    assert _create(adapter) == (pending, True)
    assert _create(adapter, now=NOW + timedelta(hours=2)) == (pending, True)
    with pytest.raises(ReminderConflict):
        _create(adapter, message="the same key cannot change the reviewed plan")
    assert adapter.dispatch(NOW) == []
    assert adapter.cancel(pending["id"], owner="bob", epoch=200) is None
    assert adapter.cancel(pending["id"], owner="alice", epoch=100)["status"] == "cancelled"
    assert adapter.cancel(pending["id"], owner="alice", epoch=100)["status"] == "cancelled"
    assert adapter.dispatch(NOW + timedelta(minutes=5)) == []
    late, _ = _create(adapter, key="expired")
    denied, _ = _create(adapter, key="denied", owner="bob", epoch=200.0)
    accounts["bob"] = 201.0
    assert adapter.dispatch(NOW + timedelta(days=2)) == []
    with factory() as db:
        assert db.query(NotificationLog).count() == 0
        for identifier, status in [(late["id"], "expired"), (denied["id"], "denied")]:
            assert db.get(ScheduledTask, identifier).status == status
            assert db.query(TaskRun).filter(TaskRun.task_id == identifier).one().status == status


def test_concurrent_dispatch_finishes_exactly_one_notice_then_stays_finished(service):
    adapter, factory, accounts, _ = service
    receipt, _ = _create(adapter)
    ready = Barrier(2)

    def run():
        ready.wait(timeout=5)
        return adapter.dispatch(NOW + timedelta(seconds=2))

    with ThreadPoolExecutor(max_workers=2) as threads:
        results = [threads.submit(run), threads.submit(run)]
        deliveries = [notice for result in results for notice in result.result(timeout=12)]
    assert len(deliveries) == 1
    with factory() as db:
        task = db.get(ScheduledTask, receipt["id"])
        notice = db.query(NotificationLog).one()
        assert notice.owner == "alice" and notice.id == deliveries[0].id
        assert notice.body == "The reminder is literal text."
        assert task.status == "completed" and task.run_count == 1 and task.next_run is None
        assert db.query(TaskRun).one().status == "success"
    restored = GatewayReminders(factory, accounts.get)
    assert restored.dispatch(NOW + timedelta(minutes=4)) == []
    with pytest.raises(ReminderConflict):
        restored.cancel(receipt["id"], owner="alice", epoch=100.0)


def test_failed_receipt_insert_rolls_back_claim_and_is_safely_retryable(service):
    adapter, factory, _, engine = service
    summary, _ = _create(adapter)

    def refuse(conn, cursor, statement, params, context, executemany):
        if statement.lower().startswith("insert into notification_logs"):
            raise SQLAlchemyError("simulated local receipt write failure")

    event.listen(engine, "before_cursor_execute", refuse)
    try:
        with pytest.raises(SQLAlchemyError):
            adapter.dispatch(NOW + timedelta(seconds=2))
    finally:
        event.remove(engine, "before_cursor_execute", refuse)
    with factory() as db:
        assert db.get(ScheduledTask, summary["id"]).status == "active"
        assert db.query(TaskRun).count() == db.query(NotificationLog).count() == 0
    assert len(adapter.dispatch(NOW + timedelta(seconds=3))) == 1


def test_later_receipt_failure_keeps_committed_notices_and_pending_order(service, caplog):
    adapter, factory, _, engine = service
    summaries = [
        _create(adapter, key=f"fixture-{second}", scheduled_at=NOW + timedelta(seconds=second))[0]
        for second in (1, 2, 3)
    ]
    receipt_attempts = 0

    def refuse_second(conn, cursor, statement, params, context, executemany):
        nonlocal receipt_attempts
        if statement.lower().startswith("insert into notification_logs"):
            receipt_attempts += 1
            if receipt_attempts == 2:
                raise SQLAlchemyError("private fixture receipt detail")

    event.listen(engine, "before_cursor_execute", refuse_second)
    try:
        notices = adapter.dispatch(NOW + timedelta(seconds=4))
    finally:
        event.remove(engine, "before_cursor_execute", refuse_second)

    first, second, third = [summary["id"] for summary in summaries]
    assert [notice.task_id for notice in notices] == [first]
    assert receipt_attempts == 2
    assert "Private Web reminder batch stopped" in caplog.text
    assert "private fixture receipt detail" not in caplog.text
    with factory() as db:
        assert [db.get(ScheduledTask, identifier).status for identifier in (first, second, third)] == [
            "completed", "active", "active",
        ]
        assert db.query(NotificationLog).one().id == notices[0].id
        assert db.query(TaskRun).one().task_id == first

    retried = adapter.dispatch(NOW + timedelta(seconds=5))
    assert [notice.task_id for notice in retried] == [second, third]
    assert adapter.dispatch(NOW + timedelta(seconds=6)) == []
    with factory() as db:
        assert {row.id for row in db.query(NotificationLog)} == {row.id for row in notices + retried}
        assert db.query(TaskRun).count() == 3


def test_same_key_and_receipt_visibility_survive_account_rename(service):
    from src.gateway_reminders import visible_notification_scope

    adapter, factory, accounts, _ = service
    summary, _ = _create(adapter)
    accounts["new-alice"] = accounts.pop("alice")
    with factory.begin() as db:
        db.query(ScheduledTask).filter(ScheduledTask.id == summary["id"]).update({"owner": "new-alice"})
    renamed, replayed = _create(adapter, owner="new-alice")
    assert replayed and renamed["id"] == summary["id"]
    assert adapter.list_for_owner(owner="new-alice", epoch=100.0, limit=10)["reminders"] == [summary]
    assert adapter.list_for_owner(owner="new-alice", epoch=110.0, limit=10)["reminders"] == []
    assert len(adapter.dispatch(NOW + timedelta(minutes=2))) == 1
    with factory() as db:
        assert db.query(NotificationLog).filter(visible_notification_scope("new-alice", 100.0)).count() == 1
        assert db.query(NotificationLog).filter(visible_notification_scope("new-alice", 110.0)).count() == 0


@pytest.mark.asyncio
async def test_gateway_schedules_once_and_existing_web_notification_routes_receive_receipt(
    service, monkeypatch,
):
    from datetime import timezone
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    from core import database
    from routes import gateway_api
    from routes.task import task_routes
    from src import task_scheduler as scheduler_module
    from src.gateway_admission import Principal
    from src.gateway_workflow_views import GatewayWorkflowViews

    adapter, factory, accounts, _ = service
    scheduler = scheduler_module.TaskScheduler(None, gateway_reminders=adapter)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(task_routes, "SessionLocal", factory)
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: Principal(
        request.headers.get("x-fixture-owner"), request.headers.get("x-fixture-client", "browser"),
    ))
    app = FastAPI()
    app.state.gateway_reminders = adapter
    app.state.gateway_workflow_views = GatewayWorkflowViews(factory)
    users = {name: {"created": created} for name, created in accounts.items()}
    app.state.auth_manager = SimpleNamespace(users=users)

    @app.middleware("http")
    async def fixture_identity(request, call_next):
        request.state.current_user = request.headers.get("x-fixture-owner")
        return await call_next(request)

    app.include_router(gateway_api.router)
    app.include_router(task_routes.setup_task_routes(scheduler))

    due = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(microsecond=0)
    request = {
        "key": "sample-fixed-reminder", "name": "Water plants",
        "message": "Web only. No generation or external sender.",
        "scheduled_at": due.isoformat(),
    }
    alice = {"x-fixture-owner": "alice", "Origin": "http://fixture"}
    bob = {"x-fixture-owner": "bob", "Origin": "http://fixture"}
    cli = {"x-fixture-owner": "alice", "x-fixture-client": "bearer"}
    url = "/api/v1/workflows/reminders"

    async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.ASGITransport(app=app)) as client:
        assert (await client.post(url, headers=alice | {"Origin": "http://not-this-host"}, json=request)).status_code == 403
        assert (await client.post(url, headers=cli, json=request | {"scheduled_at": "2090-12-03T12:00:00+00:99"})).status_code == 422
        assert (await client.post(url, headers=cli, json=request | {"output": "telegram"})).status_code == 422
        created = await client.post(url, headers=cli, json=request)
        assert created.status_code == 201, created.text
        identifier = created.json()["id"]
        replay = await client.post(url, headers=alice, json=request)
        assert replay.status_code == 200 and replay.json() == created.json()
        assert (await client.get(url, headers=bob)).json()["reminders"] == []
        assert (await client.post(f"{url}/{identifier}/cancel", headers=bob)).status_code == 404
        patch = f"{url}/{identifier}"
        new_time = due + timedelta(minutes=15)
        reschedule = {"scheduled_at": new_time.isoformat(), "expected_revision": 0}
        assert (await client.patch(patch, headers=bob, json=reschedule)).status_code == 404
        assert (await client.patch(patch, headers=alice | {"Origin": "http://not-this-host"}, json=reschedule)).status_code == 403
        moved = await client.patch(patch, headers=cli, json=reschedule)
        assert moved.status_code == 200, moved.text
        assert moved.json()["revision"] == 1
        cancel = f"{patch}/cancel"
        assert (await client.patch(cancel, headers=alice, json={"expected_revision": 0})).status_code == 409
        assert (await client.patch(cancel, headers=alice)).status_code == 422
        untrusted_cancel = await client.patch(
            cancel, headers=alice | {"Origin": "http://not-this-host"}, json={"expected_revision": 1},
        )
        assert untrusted_cancel.status_code == 403
        assert (await client.patch(cancel, headers=cli, json={"expected_revision": True})).status_code == 422
        assert (await client.patch(cancel, headers=bob, json={"expected_revision": 1})).status_code == 404
        assert (await client.patch(patch, headers=alice, json=reschedule)).json() == moved.json()
        assert (await client.patch(patch, headers=alice, json=reschedule | {"scheduled_at": due.isoformat()})).status_code == 409
        assert (await client.get(f"/api/tasks/{identifier}", headers=alice)).status_code == 404
        assert (await client.post(f"/api/tasks/{identifier}/run", headers=alice)).status_code == 404

        monkeypatch.setattr(scheduler_module, "_utcnow", lambda: due.replace(tzinfo=None))
        await scheduler._check_due_tasks()
        assert (await client.get("/api/tasks/notification-logs", headers=alice)).json()["notifications"] == []
        monkeypatch.setattr(scheduler_module, "_utcnow", lambda: new_time.replace(tzinfo=None))
        await scheduler._check_due_tasks()
        await scheduler._check_due_tasks()
        assert (await client.get("/api/tasks/notifications", headers=bob)).json() == {"notifications": []}
        untrusted = await client.get("/api/tasks/notifications?in_app_receipts=1",
                                     headers=alice | {"Sec-Fetch-Site": "cross-site"})
        assert untrusted.status_code == 403
        assert (await client.get("/api/tasks/notifications", headers=alice)).json() == {"notifications": []}
        live = (await client.get("/api/tasks/notifications?in_app_receipts=1", headers=alice)).json()["notifications"]
        web_read = await client.get("/api/tasks/notification-logs", headers=alice)
        history = web_read.json()["notifications"]
        cli_history = (await client.get("/api/v1/workflows/notifications", headers=cli)).json()["notifications"]
        assert web_read.headers.get("Cache-Control") == "private, no-store"
        assert len(live) == len(history) == len(cli_history) == 1
        assert live[0]["id"] == history[0]["id"] == cli_history[0]["id"]
        assert live[0]["body"] == history[0]["body"] == request["message"]
        assert live[0]["delivery"] == "in_app_only"
        assert "account_epoch" not in live[0] and "body" not in cli_history[0]
        assert (await client.get("/api/tasks/notifications?in_app_receipts=1", headers=alice)).json() == {"notifications": []}
        assert (await client.get(url, headers=alice)).json()["reminders"][0]["status"] == "completed"

        users["alice"]["created"] = accounts["alice"] = 150.0
        assert (await client.get("/api/tasks/notification-logs", headers=alice)).json()["notifications"] == []
        assert (await client.get("/api/v1/workflows/notifications", headers=cli)).json()["notifications"] == []
        assert (await client.get(url, headers=alice)).json()["reminders"] == []


def test_two_independent_worker_processes_publish_one_durable_receipt(service, tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys
    import textwrap

    adapter, factory, _accounts, engine = service
    receipt, _ = _create(adapter)
    barrier = tmp_path / "worker-barrier"
    barrier.mkdir()
    repo = Path(__file__).resolve().parents[1]
    script = textwrap.dedent("""
        import json
        import os
        from datetime import datetime
        from pathlib import Path
        import sys
        import time

        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from src.gateway_reminders import GatewayReminders

        engine = create_engine(os.environ["MNERYS_REMINDER_FIXTURE_DSN"])
        barrier = Path(sys.argv[1])
        (barrier / sys.argv[2]).touch()
        deadline = time.monotonic() + 10
        while len(list(barrier.iterdir())) != 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(list(barrier.iterdir())) == 2, "fixture workers did not meet"
        try:
            adapter = GatewayReminders(sessionmaker(bind=engine), {"alice": 100.0}.get)
            notices = adapter.dispatch(datetime.fromisoformat(sys.argv[3]))
            print(json.dumps([item.id for item in notices]))
        finally:
            engine.dispose()
    """)
    env = {
        **os.environ,
        "PYTHONPATH": str(repo),
        "MNERYS_REMINDER_FIXTURE_DSN": engine.url.render_as_string(hide_password=False),
    }

    def run_worker(i):
        import json

        process = subprocess.run(
            [sys.executable, "-c", script, str(barrier), str(i), (NOW + timedelta(seconds=2)).isoformat()],
            cwd=repo, env=env, text=True, capture_output=True, timeout=25,
        )
        assert process.returncode == 0, f"reminder fixture worker {i} failed"
        return json.loads(process.stdout)

    with ThreadPoolExecutor(max_workers=2) as threads:
        issued = [value for batch in threads.map(run_worker, (1, 2)) for value in batch]
    assert len(issued) == 1
    with factory() as db:
        assert db.query(NotificationLog).one().id == issued[0]
        assert db.get(ScheduledTask, receipt["id"]).status == "completed"



def test_reschedule_is_revision_fenced_and_preserves_original_request(service):
    adapter, factory, _, _ = service
    original, _ = _create(adapter)
    assert original["revision"] == 0
    identifier = original["id"]
    scheduled_at = NOW + timedelta(minutes=5)
    args = {"owner": "alice", "epoch": 100.0, "expected_revision": 0, "scheduled_at": scheduled_at, "now": NOW}
    assert adapter.reschedule(identifier, **(args | {"owner": "bob", "epoch": 200})) is None
    assert adapter.reschedule(identifier, **(args | {"epoch": 101})) is None
    with pytest.raises(ValueError, match="future"):
        adapter.reschedule(identifier, **(args | {"scheduled_at": NOW}))
    moved = adapter.reschedule(identifier, **args)
    assert moved["revision"] == 1 and moved["id"] == identifier
    assert adapter.reschedule(identifier, **args) == moved  # lost response
    assert _create(adapter) == (moved, True)  # original create key still replays
    with pytest.raises(ReminderConflict):
        _create(adapter, scheduled_at=scheduled_at)  # cannot rebind the original key
    with pytest.raises(ReminderConflict):
        adapter.reschedule(identifier, **(args | {"scheduled_at": NOW + timedelta(minutes=8)}))
    assert adapter.dispatch(NOW + timedelta(seconds=2)) == []
    assert len(adapter.dispatch(scheduled_at)) == 1
    assert adapter.dispatch(scheduled_at + timedelta(minutes=1)) == []
    assert adapter.reschedule(identifier, **args)["status"] == "completed"
    with pytest.raises(ReminderConflict):
        adapter.reschedule(identifier, **(args | {"expected_revision": 1, "scheduled_at": scheduled_at + timedelta(days=1)}))
    with factory() as db:
        assert db.query(ScheduledTask).count() == db.query(TaskRun).count() == db.query(NotificationLog).count() == 1


def test_reschedule_and_delivery_compete_for_same_exact_reminder(service):
    adapter, factory, _, _ = service
    original, _ = _create(adapter)
    ready = Barrier(2)
    previous = NOW + timedelta(seconds=2)
    next_time = NOW + timedelta(minutes=2)

    def move():
        ready.wait(timeout=5)
        try:
            return adapter.reschedule(
                original["id"], owner="alice", epoch=100, expected_revision=0, scheduled_at=next_time, now=NOW,
            )
        except ReminderConflict:
            return None

    def deliver():
        ready.wait(timeout=5)
        return adapter.dispatch(previous)

    with ThreadPoolExecutor(max_workers=2) as threads:
        edit, delivery = threads.submit(move), threads.submit(deliver)
        moved, immediately = edit.result(timeout=10), delivery.result(timeout=10)
    if moved:
        assert moved["revision"] == 1 and not immediately
        assert len(adapter.dispatch(next_time)) == 1
    else:
        assert len(immediately) == 1 and adapter.dispatch(next_time) == []
    with factory() as db:
        assert db.query(TaskRun).count() == db.query(NotificationLog).count() == 1


def test_reviewed_cancellation_cannot_overwrite_a_concurrent_reschedule(service):
    adapter, factory, _, engine = service
    if engine.dialect.name != "postgresql":
        pytest.skip("Exercise the concurrent write against PostgreSQL row semantics")
    original, _ = _create(adapter)
    identifier = original["id"]
    moved_at = NOW + timedelta(minutes=7)
    owner = {"owner": "alice", "epoch": 100}
    moves = []

    def concurrent_move(conn, cursor, sql, parameters, context, executemany):
        if not moves and sql.lstrip().upper().startswith("UPDATE SCHEDULED_TASKS"):
            moves.append(None)  # Leave the nested update alone.
            moves[0] = adapter.reschedule(
                identifier, **owner, expected_revision=0, scheduled_at=moved_at, now=NOW,
            )

    event.listen(engine, "before_cursor_execute", concurrent_move)
    try:
        with pytest.raises(ReminderConflict, match="changed"):
            adapter.cancel(identifier, **owner, expected_revision=0)
    finally:
        event.remove(engine, "before_cursor_execute", concurrent_move)
    assert moves and moves[0]["status"] == "active" and moves[0]["revision"] == 1
    cancelled = adapter.cancel(identifier, **owner, expected_revision=1)
    assert cancelled["status"] == "cancelled" and cancelled["revision"] == 1
    assert adapter.cancel(identifier, **owner, expected_revision=1) == cancelled
    with pytest.raises(ReminderConflict, match="changed"):
        adapter.cancel(identifier, **owner, expected_revision=0)
    assert adapter.dispatch(moved_at) == []
    with factory() as db:
        assert db.query(TaskRun).count() == db.query(NotificationLog).count() == 0
