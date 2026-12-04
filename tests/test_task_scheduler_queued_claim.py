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


@pytest.mark.asyncio
async def test_independent_pollers_admit_one_run_for_the_same_scheduled_occurrence(store, monkeypatch):
    """Exercise real enqueue and admission, but dispatch only a passive fixture."""
    from datetime import datetime, timedelta

    now = datetime(2090, 12, 3, 12, 0)
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.trigger_type = "schedule"
        task.schedule = "daily"
        task.scheduled_time = "11:59"
        task.next_run = now - timedelta(minutes=1)

    async def quiet(_reason):
        return None

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)

    admitted = []
    tracked = {}
    entered = asyncio.Event()
    release = asyncio.Event()

    async def passive_probe(task, run_id):
        admitted.append((task.id, run_id))
        if len(admitted) == 1:
            entered.set()
            await release.wait()
        raise TaskNoop("No provider, network or external effect from fixture")

    def observe(scheduler):
        execute = scheduler._execute_task

        async def track(*args, **kwargs):
            tracked[scheduler] = asyncio.current_task()
            return await execute(*args, **kwargs)

        monkeypatch.setattr(scheduler, "_execute_task", track)
        monkeypatch.setattr(scheduler, "_execute_action", passive_probe)

    first, second = TaskScheduler(None), TaskScheduler(None)
    for scheduler in (first, second):
        observe(scheduler)
    await first._check_due_tasks()
    try:
        # Keep the original due instant visible while the first receipt is
        # running. The other poller must not admit a second actual callback.
        await asyncio.wait_for(entered.wait(), timeout=5)
        await second._check_due_tasks()
        await asyncio.sleep(0)
        if other := tracked.get(second):
            await asyncio.wait_for(other, timeout=5)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tracked.values()), timeout=5)

    assert len(admitted) == 1
    only_task, only_receipt = admitted[0]
    assert only_task == "selected"
    with store() as db:
        receipts = db.query(database.TaskRun).all()
        assert [(row.id, row.task_id, row.status) for row in receipts] == [(only_receipt, "selected", "skipped")]
        assert db.get(database.ScheduledTask, "selected").next_run > now


@pytest.mark.asyncio
@pytest.mark.parametrize("move_while_queued", [False, True])
async def test_scheduler_does_not_fire_a_rescheduled_occurrence(store, monkeypatch, move_while_queued):
    from datetime import datetime, timedelta

    now = datetime(2090, 12, 3, 12, 0)
    earlier = now - timedelta(minutes=1)
    later = now + timedelta(hours=2)

    def move(instant):
        with store.begin() as db:
            task = db.get(database.ScheduledTask, "selected")
            task.trigger_type = "schedule"
            task.schedule = "daily"
            task.scheduled_time = "11:59"
            task.next_run = instant

    move(earlier if move_while_queued else later)

    async def quiet_gate(_reason):
        move(later)

    async def never_dispatch(*args, **kwargs):
        pytest.fail("A superseded schedule was executed")

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet_gate)
    scheduler = TaskScheduler(None)
    monkeypatch.setattr(scheduler, "_execute_action", never_dispatch)
    await scheduler._execute_task("selected", scheduled_for=earlier)

    with store() as db:
        assert db.get(database.ScheduledTask, "selected").next_run == later
        assert [row.status for row in db.query(database.TaskRun).all()] == (
            ["skipped"] if move_while_queued else []
        )


def test_scheduled_occurrence_id_uses_the_exact_utc_instant():
    from datetime import datetime, timedelta, timezone
    from src.task_scheduler import _scheduled_receipt_id

    utc = datetime(2090, 12, 3, 14)
    local = datetime(2090, 12, 3, 11, tzinfo=timezone(-timedelta(hours=3)))
    assert _scheduled_receipt_id("task", local) == _scheduled_receipt_id("task", utc)
    assert _scheduled_receipt_id("different-task", utc) != _scheduled_receipt_id("task", utc)
    assert _scheduled_receipt_id("task", utc + timedelta(microseconds=1)) != _scheduled_receipt_id("task", utc)


@pytest.mark.asyncio
@pytest.mark.parametrize("change_stage", ["semaphore", "quiet-gate", "counters-only"])
async def test_scheduled_dispatch_rechecks_the_saved_workflow_definition(store, monkeypatch, change_stage):
    from datetime import datetime, timedelta

    now = datetime(2090, 12, 3, 12, 0)
    occurrence = now - timedelta(minutes=1)
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.trigger_type = "schedule"
        task.schedule = "daily"
        task.scheduled_time = "11:59"
        task.next_run = occurrence
        task.prompt = "Original fixture configuration"

    def edit():
        with store.begin() as db:
            task = db.get(database.ScheduledTask, "selected")
            if change_stage == "counters-only":
                task.trigger_counter = 8
                task.name = "Renamed fixture"
            else:
                task.prompt = "Updated fixture configuration"

    async def quiet_gate(_reason):
        if change_stage != "semaphore":
            edit()

    launched = []

    async def simulated_action(task, run_id):
        launched.append((task.prompt, run_id))
        raise TaskNoop("Inert local fixture")

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet_gate)
    scheduler = TaskScheduler(None)
    monkeypatch.setattr(scheduler, "_execute_action", simulated_action)
    monkeypatch.setattr(scheduler, "_task_needs_model_slot", lambda _task: True)
    if change_stage == "semaphore":
        await scheduler._run_semaphore.acquire()
        pending = asyncio.create_task(scheduler._execute_task("selected", scheduled_for=occurrence))
        try:
            for _ in range(150):
                if scheduler._run_handles:
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("Timed out waiting for the persisted queued run")
            edit()
        finally:
            scheduler._run_semaphore.release()
            await pending
    else:
        await scheduler._execute_task("selected", scheduled_for=occurrence)

    with store() as db:
        run = db.query(database.TaskRun).one()
        task = db.get(database.ScheduledTask, "selected")
        if change_stage == "counters-only":
            assert launched == [("Original fixture configuration", run.id)]
            assert task.name == "Renamed fixture"
            assert task.trigger_counter == 8
        else:
            assert launched == []
            assert run.status == "skipped" and "changed" in run.result.lower()
            assert task.prompt == "Updated fixture configuration"
            assert task.status == "paused" and task.next_run is None


@pytest.mark.asyncio
async def test_scheduled_dispatch_rechecks_definition_after_claim_commit(store, monkeypatch):
    from datetime import datetime, timedelta

    now = datetime(2090, 12, 3, 12, 0)
    occurrence = now - timedelta(minutes=1)
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.trigger_type = "schedule"
        task.schedule = "daily"
        task.scheduled_time = "11:59"
        task.next_run = occurrence
        task.model = "original-fixture-model"

    edited = False

    def change_after_claim(_session):
        nonlocal edited
        if edited:
            return
        with store() as db:
            if db.query(database.TaskRun.id).filter_by(status="running").first():
                edited = True
                db.get(database.ScheduledTask, "selected").model = "replacement-fixture-model"
                db.commit()

    async def quiet_gate(_reason):
        pass

    async def never_dispatch(*args, **kwargs):
        pytest.fail("A changed model was accepted after the earlier definition was claimed")

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet_gate)
    scheduler = TaskScheduler(None)
    monkeypatch.setattr(scheduler, "_execute_action", never_dispatch)
    event.listen(store, "after_commit", change_after_claim)
    try:
        await scheduler._execute_task("selected", scheduled_for=occurrence)
    finally:
        event.remove(store, "after_commit", change_after_claim)

    assert edited
    with store() as db:
        run = db.query(database.TaskRun).one()
        task = db.get(database.ScheduledTask, "selected")
        assert run.status == "skipped" and "changed" in run.result.lower()
        assert task.model == "replacement-fixture-model"
        assert task.status == "paused" and task.next_run is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unchanged", "pause", "replacement"])
async def test_failed_manual_run_only_advances_the_admitted_schedule(store, monkeypatch, change):
    from datetime import datetime, timedelta

    now = datetime(2090, 12, 3, 12)
    old_deadline = now - timedelta(minutes=1)
    new_deadline = now + timedelta(hours=7)
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.trigger_type = "schedule"
        task.schedule = "daily"
        task.scheduled_time = "11:59"
        task.next_run = old_deadline

    async def quiet(_reason):
        pass

    async def fail_after_concurrent_edit(_task, *, run_id):
        if change != "unchanged":
            with store.begin() as db:
                task = db.get(database.ScheduledTask, "selected")
                if change == "pause":
                    task.status = "paused"
                    task.next_run = None
                else:
                    task.next_run = new_deadline
        raise RuntimeError("Synthetic execution failure")

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)
    scheduler = TaskScheduler(None)
    monkeypatch.setattr(scheduler, "_execute_action", fail_after_concurrent_edit)
    await scheduler._execute_task("selected")

    with store() as db:
        row = db.query(database.TaskRun).one()
        assert row.status == "error"
        assert row.finished_at == now
        assert row.error == "RuntimeError: Synthetic execution failure"
        task = db.get(database.ScheduledTask, "selected")
        assert task.status == ("paused" if change == "pause" else "active")
        assert task.next_run == {
            "unchanged": now + timedelta(hours=23, minutes=59),
            "pause": None,
            "replacement": new_deadline,
        }[change]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "enabled", "toggle_in_flight", "expected_notice"),
    [
        ("notification", True, False, True),
        ("notification", False, False, False),
        ("session", True, False, False),
        ("notification", True, True, False),
        ("notification", False, True, False),
    ],
)
async def test_scheduled_action_honors_explicit_notification_output(
    store, monkeypatch, output, enabled, toggle_in_flight, expected_notice,
):
    from datetime import datetime, timedelta

    from src.gateway_workflow_views import GatewayWorkflowViews

    now = datetime(2090, 12, 3, 12)
    due = now - timedelta(minutes=1)
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.trigger_type = "schedule"
        task.schedule = "once"
        task.scheduled_date = due
        task.next_run = due
        task.output_target = output
        task.notifications_enabled = enabled

    async def quiet(_reason):
        pass

    async def fixture_action(task, *, run_id):
        assert task.id == "selected"
        if toggle_in_flight:
            with store.begin() as db:
                db.get(database.ScheduledTask, task.id).notifications_enabled = not enabled
        return "Inert workflow result", True

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)
    first = TaskScheduler(None)
    monkeypatch.setattr(first, "_execute_action", fixture_action)
    await first._execute_task("selected", scheduled_for=due)

    # A different account must neither see nor consume the queued notice.
    assert first.pop_notifications("bob") == []
    views = GatewayWorkflowViews(store)
    assert views.notifications("bob", limit=10)["notifications"] == []
    history = views.notifications("alice", limit=10)["notifications"]
    live = first.pop_notifications("alice")
    assert first.pop_notifications("alice") == []
    if expected_notice:
        assert len(history) == len(live) == 1
        assert history[0]["workflow_id"] == live[0]["task_id"] == "selected"
        assert history[0]["status"] == live[0]["status"] == "success"
        assert "body" not in history[0]
        assert live[0]["body"] == "Inert workflow result"
    else:
        assert history == live == []

    # A fresh scheduler neither replays the past notification nor removes
    # its durable read-only receipt after Web consumed the original queue.
    assert TaskScheduler(None).pop_notifications("alice") == []
    assert GatewayWorkflowViews(store).notifications("alice", limit=10)["notifications"] == history
    with store() as db:
        assert db.query(database.TaskRun).one().status == "success"
        assert db.get(database.ScheduledTask, "selected").status == "completed"
