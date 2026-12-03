"""An interrupted once workflow is not rerun without an operator's decision."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import database
from core.database import Base, ScheduledTask, TaskRun
from src import task_scheduler


@pytest.mark.asyncio
async def test_restart_preserves_completed_history_and_pauses_ambiguous_one_off(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'restart.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    now = datetime(2090, 12, 3, 12, 5)
    monkeypatch.setattr(task_scheduler, "_utcnow", lambda: now)
    with sessions.begin() as db:
        for key, state, schedule in [
            ("started-once", "running", "once"),
            ("queued-once", "queued", "once"),
            ("recurs", "running", "daily"),
            ("completed-once", "success", "once"),
        ]:
            target = now - timedelta(minutes=1)
            db.add(ScheduledTask(id=key, name=key, owner="alice", schedule=schedule,
                                 trigger_type="schedule", scheduled_date=target, next_run=target,
                                 status="completed" if state == "success" else "active"))
            db.flush()
            db.add(TaskRun(id=key + "-run", task_id=key, started_at=target, status=state))

    scheduler = task_scheduler.TaskScheduler(None)
    try:
        await scheduler.start()
        await scheduler.stop()
        with sessions() as db:
            found = {row.id: row for row in db.query(ScheduledTask).all()}
            runs = {row.task_id: row for row in db.query(TaskRun).all()}
            assert found["started-once"].status == "paused"
            assert found["started-once"].next_run is None
            assert runs["started-once"].status == "aborted"
            assert "delivery may have occurred" in runs["started-once"].error
            assert found["queued-once"].status == found["recurs"].status == "active"
            assert found["queued-once"].next_run == found["recurs"].next_run == now + timedelta(minutes=1)
            assert runs["queued-once"].status == runs["recurs"].status == "aborted"
            assert runs["completed-once"].status == "success"
            assert found["completed-once"].status == "completed"
    finally:
        await scheduler.stop()
        engine.dispose()
