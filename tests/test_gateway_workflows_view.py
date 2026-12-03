"""Read-only scheduler views using the real Gateway and disposable SQLite."""
from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base, NotificationLog, ScheduledTask, TaskRun
from routes import gateway_api
from src.gateway_admission import Principal
from src.gateway_workflow_views import GatewayWorkflowViews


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
