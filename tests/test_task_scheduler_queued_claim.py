"""A workflow starts only after claiming its exact persisted queued receipt."""
import asyncio
from threading import Barrier

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from core import database
from src.builtin_actions import TaskNoop
from src.task_scheduler import TaskScheduler
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


@pytest.fixture
def store(isolated_legacy_session_database, monkeypatch):
    _, _, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    with factory.begin() as db:
        for key in ("selected", "different"):
            db.add(database.ScheduledTask(id=key, name="Fixture", owner="alice",
                                         task_type="action", action="fixture_status",
                                         trigger_type="event", status="active"))
    return factory


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "wrong-task", "aborted-while-waiting", "live"])
async def test_scheduler_never_recreates_or_reuses_an_invalid_queued_receipt(case, store, monkeypatch):
    if case != "missing":
        with store.begin() as db:
            db.add(database.TaskRun(id="run", task_id="different" if case == "wrong-task" else "selected",
                                    status="queued"))

    async def quiet_gate(_reason):
        if case == "aborted-while-waiting":
            with store.begin() as db:
                db.get(database.TaskRun, "run").status = "aborted"

    launched = []

    async def check_status(task, run_id):
        launched.append((task.id, run_id))
        raise TaskNoop("No external work from fixture")

    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet_gate)
    scheduler = TaskScheduler(None)
    monkeypatch.setattr(scheduler, "_execute_action", check_status)
    await scheduler._execute_task_locked("selected", "run")
    with store() as db:
        row = db.get(database.TaskRun, "run")
        if case == "live":
            assert launched == [("selected", "run")]
            assert row.status == "skipped"
        else:
            assert launched == []
            if case == "missing":
                assert row is None
            elif case == "wrong-task":
                assert row.task_id == "different" and row.status == "queued"
            else:
                assert row.status == "aborted"


@pytest.mark.asyncio
async def test_only_one_waiter_can_begin_the_same_queued_run(store, monkeypatch):
    with store.begin() as db:
        db.add(database.TaskRun(id="run", task_id="selected", status="queued"))
    admitted = Barrier(2)

    def same_account(_owner):
        admitted.wait(timeout=3)
        return False

    scheduler = TaskScheduler(None, owner_is_retired=same_account)
    launched = []

    async def check_status(task, run_id):
        launched.append((task.id, run_id))
        await asyncio.sleep(0)
        raise TaskNoop("No external work from fixture")

    monkeypatch.setattr(scheduler, "_execute_action", check_status)
    await asyncio.gather(*(
        scheduler._execute_task_locked("selected", "run", gate_foreground=False)
        for _ in range(2)
    ))
    assert launched == [("selected", "run")]
    with store() as db:
        row = db.get(database.TaskRun, "run")
        assert row.status == "skipped"


@pytest.mark.asyncio
async def test_no_scheduler_callback_when_queue_persistence_fails(store, monkeypatch):
    scheduler = TaskScheduler(None)
    scheduler._executing.add("selected")
    attempted = []

    def fail_to_persist(_mapper, _connection, run):
        attempted.append(run.task_id)
        raise OSError("Synthetic persistence error")

    async def must_not_dispatch(*_args, **_kwargs):
        pytest.fail("The scheduler dispatched without a durable queued receipt")

    monkeypatch.setattr(scheduler, "_execute_task_locked", must_not_dispatch)
    event.listen(database.TaskRun, "before_insert", fail_to_persist)
    try:
        await scheduler._execute_task("selected")
    finally:
        event.remove(database.TaskRun, "before_insert", fail_to_persist)
    assert attempted == ["selected"]
    assert not scheduler._executing and not scheduler._task_handles
    with store() as db:
        assert db.query(database.TaskRun).count() == 0
