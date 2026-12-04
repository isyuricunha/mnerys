"""A formerly authorized owner must not start a new queued execution."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import auth, database
from src.builtin_actions import TaskNoop
from src.task_scheduler import TaskScheduler


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["before", "during-wait", "active", "changed-owner", "unavailable"])
async def test_task_dispatch_rechecks_retirement_and_ownership(scenario, tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'dispatch-authorization.db'}")
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(auth, "_hash_password", lambda _: "fixture-hash")
    manager = auth.AuthManager(str(tmp_path / "auth.json"))
    assert manager.create_user("fixture-admin", "not-a-credential", is_admin=True)
    assert manager.create_user("fixture-owner", "not-a-credential")
    owner = "fixture-owner"
    with factory.begin() as db:
        db.add(database.ScheduledTask(id="fixture-task", name="Local status callback", owner=owner,
                                     task_type="action", action="fixture_status", trigger_type="event", status="active"))
        db.flush()
        db.add(database.TaskRun(id="fixture-run", task_id="fixture-task", status="queued"))

    if scenario == "before":
        assert manager.delete_user(owner, "fixture-admin")

    async def wait_until_ready(_reason):
        if scenario == "during-wait":
            assert manager.delete_user(owner, "fixture-admin")
        elif scenario == "changed-owner":
            with factory.begin() as db:
                db.get(database.ScheduledTask, "fixture-task").owner = "fixture-another-owner"

    def owner_is_retired(username):
        if scenario == "unavailable":
            raise OSError("Synthetic policy lookup failure")
        return manager.is_retired_username(username)

    callbacks = []

    async def local_status(task, run_id):
        callbacks.append((task.owner, run_id))
        raise TaskNoop("No output requested from fixture")

    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", wait_until_ready)
    scheduler = TaskScheduler(None, owner_is_retired=owner_is_retired)
    monkeypatch.setattr(scheduler, "_execute_action", local_status)
    try:
        await scheduler._execute_task_locked("fixture-task", "fixture-run", gate_foreground=scenario != "before")
        with factory() as db:
            run = db.get(database.TaskRun, "fixture-run")
            task = db.get(database.ScheduledTask, "fixture-task")
            assert run.status == "skipped" and run.finished_at is not None
            if scenario == "active":
                assert callbacks == [(owner, "fixture-run")] and task.status == "active"
                assert run.result == "No output requested from fixture"
            else:
                assert callbacks == []
                if scenario == "changed-owner":
                    assert task.status == "active" and task.owner == "fixture-another-owner"
                    assert run.result == "Task changed while queued"
                else:
                    assert task.status == "paused" and task.next_run is None
                    expected = "Could not verify task owner" if scenario == "unavailable" else "Task owner account was retired"
                    assert run.result == expected
    finally:
        engine.dispose()
