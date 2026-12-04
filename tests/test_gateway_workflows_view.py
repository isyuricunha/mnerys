"""Read-only scheduler views using the real Gateway and disposable SQLite."""
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base, NotificationLog, ScheduledTask, TaskRun, TaskRunLease
from routes import gateway_api, workflow_view_routes
from routes.auth_routes import SESSION_COOKIE
from src import task_run_leases
from src.gateway_admission import Principal
from src.gateway_workflow_views import GatewayWorkflowViews
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


def test_workflow_status_history_and_receipts_are_owner_scoped(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'workflow.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: Principal(
        request.headers.get("x-fixture-owner"), "bearer", frozenset({"chat"}),
    ))
    instant = datetime(2090, 12, 3, 21, 6)
    with factory.begin() as db:
        for owner, identifier in [("alice", "reminder"), ("alice", "other"), ("bob", "foreign"), (None, "old")]:
            db.add(ScheduledTask(
                id=identifier, owner=owner, name=identifier, schedule="once", next_run=instant,
                created_at=instant, status="active", prompt="not for discovery",
                webhook_token="fixture-hook-" + identifier, endpoint_url="https://private.invalid",
            ))
        db.flush()
        for i in ("reminder", "foreign"):
            db.add(TaskRun(id=i + "-run", task_id=i, started_at=instant, status="error",
                           error="private provider error", result="not for discovery"))
        for owner, i in [("alice", "reminder"), ("bob", "foreign"), (None, "old")]:
            db.add(NotificationLog(id=i + "-notice", owner=owner, task_id=i,
                                   task_name=i, body="private notification content", timestamp=instant))
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.gateway_workflow_views = GatewayWorkflowViews(factory)
    try:
        with TestClient(app) as client:
            view = "/api/v1/workflows"
            assert client.get(view).status_code == 401
            alice = {"x-fixture-owner": "alice"}
            response = client.get(view + "?limit=1", headers=alice)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert response.json() == {"workflows": [
                {"id": "other", "name": "other", "status": "active", "schedule": "once",
                 "trigger_type": "schedule", "next_run": "2090-12-03T21:06:00Z", "last_run": None},
            ], "has_more": True}
            assert {item["id"] for item in client.get(view, headers=alice).json()["workflows"]} == {"reminder", "other"}
            assert client.get(view + "/foreign/runs", headers=alice).status_code == 404
            assert client.get(view + "/old/runs", headers=alice).status_code == 404
            assert client.get(view + "/missing/runs", headers=alice).status_code == 404
            assert client.get(view + "?limit=101", headers=alice).status_code == 422
            assert client.get(view + "?status=completed", headers=alice).status_code == 422
            no_paused = client.get(view + "?status=paused&limit=1", headers=alice).json()
            assert no_paused == {"workflows": [], "has_more": False, "status_filter": "paused"}
            active = client.get(view + "?status=active&limit=1", headers=alice).json()
            assert active["status_filter"] == "active" and active["has_more"] is True
            assert [item["id"] for item in active["workflows"]] == ["other"]
            history = client.get(view + "/reminder/runs", headers=alice)
            assert history.json() == {
                "workflow_id": "reminder",
                "schedule_state": {"status": "active", "next_run": "2090-12-03T21:06:00Z"},
                "runs": [
                {"id": "reminder-run", "status": "error", "started_at": "2090-12-03T21:06:00Z", "finished_at": None},
            ], "has_more": False}
            first = client.get(view + "/notifications", headers=alice)
            assert first.json() == {"notifications": [
                {"id": "reminder-notice", "workflow_id": "reminder", "name": "reminder",
                 "status": "success", "timestamp": "2090-12-03T21:06:00Z"},
            ], "has_more": False}
            assert first.json() == client.get(view + "/notifications", headers=alice).json()
            for response in [response, history, first]:
                assert not any(secret in response.text for secret in (
                    "private.invalid", "fixture-hook", "private provider error", "private notification content",
                ))
        with factory() as db:
            assert db.query(ScheduledTask).count() == 4 and db.query(NotificationLog).count() == 3
    finally:
        engine.dispose()


def test_workflow_history_distinguishes_queue_time_from_start(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue-history.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: Principal(
        request.headers.get("x-fixture-owner"), "bearer", frozenset({"chat"}),
    ))
    queue_time = datetime(2090, 12, 3, 21, 6)
    start_time = queue_time + timedelta(seconds=15)
    with factory.begin() as db:
        db.add(ScheduledTask(id="orchard", owner="alice", name="Orchard", schedule="once"))
        db.flush()
        db.add(TaskRun(id="run-1", task_id="orchard", status="queued", started_at=queue_time))
        db.flush()
        task_run_leases.add_lease(db, "run-1", "fixture-worker", None)
        task_run_leases.add_control(db, "run-1", "fixture-worker")
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.include_router(workflow_view_routes.router)
    app.state.auth_manager = SimpleNamespace(
        get_username_for_token={"session-a": "alice", "session-b": "bob"}.get,
    )
    app.state.gateway_workflow_views = GatewayWorkflowViews(factory)
    api = "/api/v1/workflows/orchard/runs"
    web = "/workflows/orchard/runs"
    try:
        with TestClient(app) as client:
            client.cookies.set(SESSION_COOKIE, "session-b")
            assert client.get(web).status_code == 404
            assert client.get(api, headers={"x-fixture-owner": "bob"}).status_code == 404
            client.cookies.set(SESSION_COOKIE, "session-a")
            owner = {"x-fixture-owner": "alice"}
            row, = client.get(api, headers=owner).json()["runs"]
            assert row == {
                "id": "run-1", "status": "queued", "queued_at": "2090-12-03T21:06:00Z",
                "started_at": None, "finished_at": None,
            }
            browser = client.get(web)
            assert browser.status_code == 200
            assert 'Queued <time datetime="2090-12-03T21:06:00Z">' in browser.text
            assert "Started not recorded" in browser.text

            assert task_run_leases.request_stop(factory, "orchard", "run-1", owner="alice")
            row, = client.get(api, headers=owner).json()["runs"]
            assert row["status"] == "queued" and row["stop_requested"] is True
            assert "Stop requested; waiting for the worker." in client.get(web).text

            # A distinct run actually starts after queueing. Do not invent a
            # historic queue time once the scheduler writes the start time.
            with factory.begin() as db:
                db.add(TaskRun(id="run-2", task_id="orchard", status="running", started_at=start_time))
            current, queued = client.get(api, headers=owner).json()["runs"]
            assert current == {
                "id": "run-2", "status": "running", "started_at": "2090-12-03T21:06:15Z",
                "finished_at": None,
            }
            assert queued["id"] == "run-1"
            assert 'Started <time datetime="2090-12-03T21:06:15Z">' in client.get(web).text
    finally:
        engine.dispose()


def test_run_history_distinguishes_exact_expired_lease_from_legacy_or_terminal(isolated_legacy_session_database):
    _, _, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    workflow_id = "m59-expired-fixture"
    instant = datetime(2090, 1, 1)
    with factory.begin() as db:
        db.add(ScheduledTask(id=workflow_id, owner="m59-owner", name="Fixture", schedule="once"))
        db.flush()
        for label, status in (("running", "running"), ("legacy", "running"), ("terminal", "aborted")):
            db.add(TaskRun(id=f"{workflow_id}-{label}", task_id=workflow_id, status=status, started_at=instant))
        db.flush()
        for label in ("running", "terminal"):
            db.add(TaskRunLease(run_id=f"{workflow_id}-{label}", holder="fixture-worker",
                                expires_epoch=task_run_leases.db_epoch(db)))
    views = GatewayWorkflowViews(factory)
    assert views.runs("another-owner", workflow_id, limit=10) is None
    rows = {row["id"].removeprefix(workflow_id + "-"): row
            for row in views.runs("m59-owner", workflow_id, limit=10)["runs"]}
    assert rows["running"]["status"] == "running" and rows["running"]["worker_lease_expired"] is True
    assert rows["running"]["finished_at"] is None and "stop_requested" not in rows["running"]
    assert rows["legacy"]["status"] == "running" and "worker_lease_expired" not in rows["legacy"]
    assert rows["terminal"]["status"] == "aborted" and "worker_lease_expired" not in rows["terminal"]


def test_recovered_outcome_is_durable_without_disclosing_recovery_text(tmp_path):
    from src.database_schema import TaskRunUnconfirmedOutcome

    url = f"sqlite:///{tmp_path / 'workflow-upgrade.db'}"
    instant = datetime(2090, 12, 3, 21, 6)
    engine = create_engine(url)
    factory = sessionmaker(bind=engine)
    outcome = TaskRunUnconfirmedOutcome.__table__
    try:
        # Model an existing release's schema and saved data before opening it
        # with the candidate's canonical additive create_all initialization.
        Base.metadata.create_all(engine, tables=[table for table in Base.metadata.sorted_tables if table is not outcome])
        with factory.begin() as db:
            for name, owner in (("legacy", "alice"), ("leased", "alice"), ("private", "bob")):
                db.add(ScheduledTask(id=name, owner=owner, name=name, schedule="once",
                                     status="active", next_run=instant))
            db.flush()
            for name, task, status in (
                ("existing", "legacy", "aborted"),
                ("legacy-running", "legacy", "running"),
                ("expired-running", "leased", "running"),
                ("expired-queued", "leased", "queued"),
                ("confirmed", "leased", "aborted"),
                ("private-running", "private", "running"),
            ):
                db.add(TaskRun(id=name, task_id=task, started_at=instant, status=status,
                               error="delivery may have occurred" if name == "existing" else None))
            db.flush()
            for name in ("expired-running", "expired-queued", "private-running"):
                db.add(TaskRunLease(run_id=name, holder="fixture", scheduled_for=instant,
                                    expires_epoch=task_run_leases.db_epoch(db)))
        Base.metadata.create_all(engine)
        for _ in range(2):
            assert task_run_leases.recover(factory, lambda: instant + timedelta(seconds=2), include_legacy=True)
    finally:
        engine.dispose()

    engine = create_engine(url)
    try:
        views = GatewayWorkflowViews(sessionmaker(bind=engine))
        assert views.runs("alice", "private", limit=10) is None
        for workflow, uncertain in (("leased", {"expired-running"}), ("legacy", {"legacy-running"}),
                                    ("private", {"private-running"})):
            data = views.runs("bob" if workflow == "private" else "alice", workflow, limit=10)
            assert {row["id"] for row in data["runs"] if row.get("worker_outcome_unconfirmed") is True} == uncertain
            for row in data["runs"]:
                assert row["status"] == "aborted"
                assert "worker_lease_expired" not in row and "error" not in row
                if row["id"] not in uncertain:
                    assert "worker_outcome_unconfirmed" not in row
    finally:
        engine.dispose()


def test_workflow_list_and_history_do_not_report_preserved_inactive_deadline(isolated_legacy_session_database):
    _, _, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    owner = "m59-schedule-projection"
    instant = datetime(2090, 12, 3, 21, 6)
    schedules = (
        ("m59-active", "active", "schedule", "2090-12-03T21:06:00Z"),
        ("m59-deferred-event", "active", "event", "2090-12-03T21:06:00Z"),
        ("m59-paused", "paused", "schedule", None),
        ("m59-completed", "completed", "schedule", None),
    )
    with factory.begin() as db:
        for identifier, status, trigger, _ in schedules:
            db.add(ScheduledTask(id=identifier, owner=owner, name=identifier,
                                 schedule="once", status=status, trigger_type=trigger, next_run=instant))
    views = GatewayWorkflowViews(factory)
    page = {row["id"]: row for row in views.workflows(owner, limit=20)["workflows"]}
    assert len(page) == 4
    for identifier, status, _, expected in schedules:
        history = views.runs(owner, identifier, limit=5)
        assert history["runs"] == []
        assert {field: page[identifier][field] for field in ("status", "next_run")} == (
            history["schedule_state"]
        ) == {"status": status, "next_run": expected}
    paused = views.workflows(owner, "paused", limit=20)
    assert [(row["id"], row["next_run"]) for row in paused["workflows"]] == [("m59-paused", None)]
    assert views.workflows("another-owner", limit=20)["workflows"] == []
    with factory() as db:
        # This is a projection, not a pause/resume or migration.
        assert {row.next_run for row in db.query(ScheduledTask).filter_by(owner=owner)} == {instant}
