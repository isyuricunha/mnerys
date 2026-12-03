"""One-off task input registers an absolute instant rather than a wall clock."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base, ScheduledTask
from routes.task import task_routes
from src.task_scheduler import compute_next_run


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(task_routes, "SessionLocal", factory)
    app = FastAPI()

    @app.middleware("http")
    async def fixture_owner(request, call_next):
        request.state.current_user = "alice"
        return await call_next(request)

    app.include_router(task_routes.setup_task_routes(SimpleNamespace()))
    try:
        with TestClient(app) as http:
            yield http, factory
    finally:
        engine.dispose()


def test_create_and_edit_once_normalizes_offset_and_day_rollover(client):
    http, factory = client
    result = http.post("/api/tasks", json={
        "name": "Engineering fixture", "prompt": "Fixture text", "schedule": "once",
        "scheduled_date": "2090-12-03T23:40:00-03:00",
    })
    assert result.status_code == 200, result.text
    value = result.json()
    assert value["scheduled_date"] == value["next_run"] == "2090-12-04T02:40:00Z"
    response = http.put("/api/tasks/" + value["id"], json={"scheduled_date": "2090-12-04T00:15:00+02:00"})
    assert response.status_code == 200, response.text
    assert response.json()["next_run"] == "2090-12-03T22:15:00Z"
    with factory() as db:
        task = db.get(ScheduledTask, value["id"])
        assert task.next_run == task.scheduled_date == datetime(2090, 12, 3, 22, 15)
    invalid = http.put("/api/tasks/" + value["id"], json={"scheduled_date": "not-an-instant"})
    assert invalid.status_code == 400
    assert http.get("/api/tasks/" + value["id"]).json()["next_run"] == "2090-12-03T22:15:00Z"


def test_once_scheduler_compares_absolute_instants_and_keeps_naive_utc_compatibility():
    br = timezone(timedelta(hours=-3))
    target = datetime(2090, 12, 3, 23, 40, tzinfo=br)
    utc = datetime(2090, 12, 4, 2, 40)
    assert compute_next_run("once", None, scheduled_date=target, after=utc - timedelta(seconds=1)) == utc
    assert compute_next_run("once", None, scheduled_date=utc, after=target, tz_name="America/Sao_Paulo") is None
    assert compute_next_run("once", None, scheduled_date=target, after=target, tz_name="America/Sao_Paulo") is None
    assert compute_next_run("once", None, scheduled_date=utc, after=utc - timedelta(seconds=1)) == utc
