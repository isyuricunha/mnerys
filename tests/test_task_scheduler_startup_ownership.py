"""A startup reconciles abandoned, not another live worker's scheduler rows."""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from core import database
from src.builtin_actions import TaskNoop
from src.task_scheduler import TaskScheduler
from tests.test_task_scheduler_queued_claim import isolated_legacy_session_database, store


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", (False, True))
async def test_starting_second_worker_leaves_active_receipt_alone(store, monkeypatch, scheduled):
    now = datetime(2090, 12, 3, 12, 0)
    future = now + timedelta(hours=1)
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.schedule = "daily"
        task.trigger_type = "schedule"
        task.scheduled_time = "13:00"
        task.next_run = future

    entered = asyncio.Event()
    release_action = asyncio.Event()
    idle_worker = asyncio.Event()
    seen = []

    async def inert_loop():
        await idle_worker.wait()

    async def dispatch(task, run_id):
        seen.append((task.id, run_id))
        entered.set()
        await release_action.wait()
        raise TaskNoop("No outward effects")

    async def quiet(_reason):
        return None

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)
    first, second = TaskScheduler(None), TaskScheduler(None)
    for worker in (first, second):
        # This isolates startup reconciliation, not the unrelated Notes loop.
        monkeypatch.setattr(worker, "_loop", inert_loop)
        monkeypatch.setattr(worker, "_note_pings_loop", inert_loop)
    monkeypatch.setattr(first, "_execute_action", dispatch)
    await first.start()
    due_at = now - timedelta(seconds=1) if scheduled else None
    if due_at is not None:
        with store.begin() as db:
            db.get(database.ScheduledTask, "selected").next_run = due_at
    pending = asyncio.create_task(first._execute_task("selected", scheduled_for=due_at))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert len(seen) == 1 and seen[0][0] == "selected"
        run_id = seen[0][1]
        with store() as db:
            assert db.get(database.TaskRun, run_id).status == "running"
        await second.start()
        from routes.task import task_routes
        monkeypatch.setattr(task_routes, "SessionLocal", store)
        monkeypatch.setattr(task_routes, "get_current_user", lambda _request: "alice")
        app = FastAPI()
        app.include_router(task_routes.setup_task_routes(second))
        async with httpx.AsyncClient(base_url="http://fixture.test", transport=httpx.ASGITransport(app=app)) as web:
            refused = await web.post("/api/tasks/selected/stop")
        assert refused.status_code == 404 and "on this worker" in refused.json()["detail"]
        with store() as db:
            assert db.get(database.TaskRun, run_id).status == "running"
            assert db.get(database.ScheduledTask, "selected").next_run == (due_at or future)
    finally:
        release_action.set()
        await asyncio.wait_for(pending, timeout=5)
        await second.stop()
        await first.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ("pause", "reschedule", "still_due", "claimed", "unchanged"))
async def test_startup_only_defers_workflows_still_due_at_write(store, monkeypatch, edit):
    """Check the persisted schedule and ownership at the actual write."""
    from sqlalchemy import event

    from src import task_run_leases

    now = datetime(2090, 12, 3, 12, 0)
    due_at = now - timedelta(minutes=1)
    replacement = now + timedelta(hours=1)
    with store.begin() as db:
        engine = db.get_bind()
        for identifier in ("selected", "different"):
            task = db.get(database.ScheduledTask, identifier)
            task.trigger_type = "schedule"
            task.schedule = "daily"
            task.next_run = due_at

    intercepted = False

    def owner_edit_before_startup_write(_conn, _cursor, statement, _params, _context, _many):
        nonlocal intercepted
        if intercepted or not statement.upper().startswith("UPDATE SCHEDULED_TASKS SET NEXT_RUN"):
            return
        intercepted = True
        if edit != "unchanged":
            with store.begin() as db:
                task = db.get(database.ScheduledTask, "selected")
                if edit == "pause":
                    task.status = "paused"
                elif edit == "reschedule":
                    task.next_run = replacement
                elif edit == "still_due":
                    task.next_run = due_at - timedelta(hours=1)
                else:
                    db.add(database.TaskRun(
                        id="other-worker", task_id=task.id, status="running", started_at=now,
                    ))
                    db.flush()
                    db.add(database.TaskRunLease(
                        run_id="other-worker", holder="live-fixture", scheduled_for=due_at,
                        expires_epoch=task_run_leases.db_epoch(db) + 120,
                    ))

    async def inert_loop():
        await asyncio.Event().wait()

    worker = TaskScheduler(None)
    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr(worker, "_loop", inert_loop)
    monkeypatch.setattr(worker, "_note_pings_loop", inert_loop)

    event.listen(engine, "before_cursor_execute", owner_edit_before_startup_write)
    try:
        await worker.start()
    finally:
        event.remove(engine, "before_cursor_execute", owner_edit_before_startup_write)
        await worker.stop()

    assert intercepted, "Fixture must intercept the actual startup write"
    with store() as db:
        chosen = db.get(database.ScheduledTask, "selected")
        unaffected = db.get(database.ScheduledTask, "different")
        deferred = now + timedelta(seconds=60)
        if edit == "pause":
            assert (chosen.status, chosen.next_run) == ("paused", due_at)
        elif edit == "reschedule":
            assert (chosen.status, chosen.next_run) == ("active", replacement)
        elif edit == "claimed":
            assert (chosen.status, chosen.next_run) == ("active", due_at)
        else:
            assert (chosen.status, chosen.next_run) == ("active", deferred)
        assert (unaffected.status, unaffected.next_run) == ("active", deferred)
        assert db.query(database.TaskRun.id, database.TaskRun.status).all() == (
            [("other-worker", "running")] if edit == "claimed" else []
        )
        assert db.query(database.NotificationLog).count() == 0


async def _wait_for_lease(store):
    async with asyncio.timeout(5):
        while True:
            with store() as db:
                lease = db.query(database.TaskRunLease).first()
                if lease is not None:
                    return lease.run_id, lease.holder
            await asyncio.sleep(0.02)


def _expire(store, run_id):
    with store.begin() as db:
        db.get(database.TaskRunLease, run_id).expires_epoch = 1


def _schedule(store, due_at):
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.schedule = "daily"
        task.trigger_type = "schedule"
        task.scheduled_time = "13:00"
        task.next_run = due_at


@pytest.mark.asyncio
@pytest.mark.parametrize("effect_error,rescheduled", ((False, False), (True, False), (False, True)))
async def test_expired_running_receipt_requires_review_even_if_old_worker_returns(
    store, monkeypatch, effect_error, rescheduled,
):
    from src import task_run_leases

    now = datetime(2090, 12, 3, 12, 0)
    due_at = now - timedelta(minutes=1)
    _schedule(store, due_at)
    entered, release = asyncio.Event(), asyncio.Event()

    async def execute(_task, run_id):
        entered.set()
        await release.wait()
        if effect_error:
            raise RuntimeError("Synthetic late error")
        return "Synthetic completed action", True

    async def no_delivery(*args, **kwargs):
        pytest.fail("An expired receipt must not deliver an action result")

    async def quiet(_reason):
        return None

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)
    original, observer = TaskScheduler(None), TaskScheduler(None)
    monkeypatch.setattr(original, "_execute_action", execute)
    monkeypatch.setattr(original, "_deliver_task_result", no_delivery)
    pending = asyncio.create_task(original._execute_task("selected", scheduled_for=due_at))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        run_id, holder = await _wait_for_lease(store)
        newer = now + timedelta(hours=4)
        if rescheduled:
            _schedule(store, newer)
        _expire(store, run_id)
        assert task_run_leases.renew(store, run_id, holder) is False
        observer._recover_task_runs()
        with store() as db:
            assert db.get(database.TaskRun, run_id).status == "aborted"
            task = db.get(database.ScheduledTask, "selected")
            if rescheduled:
                assert task.status == "active" and task.next_run == newer
            else:
                assert task.status == "paused" and task.next_run is None
    finally:
        release.set()
        await asyncio.wait_for(pending, timeout=5)
    with store() as db:
        receipt = db.get(database.TaskRun, run_id)
        assert receipt.status == "aborted" and "delivery may have occurred" in receipt.error
        assert db.query(database.NotificationLog).count() == 0
        assert db.get(database.TaskRunLease, run_id) is None


@pytest.mark.asyncio
async def test_expired_queued_receipt_releases_due_time_without_executing(store, monkeypatch):
    now = datetime(2090, 12, 3, 12, 0)
    due_at = now - timedelta(minutes=1)
    _schedule(store, due_at)
    with store.begin() as db:
        # Use the native model slot to keep this receipt queued before admission.
        db.get(database.ScheduledTask, "selected").task_type = "llm"

    async def no_execute(*args, **kwargs):
        pytest.fail("Original expired queued receipt was dispatched")

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    original, observer = TaskScheduler(None), TaskScheduler(None)
    await original._run_semaphore.acquire()
    monkeypatch.setattr(original, "_execute_llm_task", no_execute)
    pending = asyncio.create_task(original._execute_task("selected", scheduled_for=due_at))
    try:
        run_id, _ = await _wait_for_lease(store)
        _expire(store, run_id)
        observer._recover_task_runs()
    finally:
        original._run_semaphore.release()
        await asyncio.wait_for(pending, timeout=5)
    retry_at = now + timedelta(seconds=60)
    with store() as db:
        receipt = db.get(database.TaskRun, run_id)
        assert receipt.status == "aborted" and "delivery may have occurred" not in receipt.error
        task = db.get(database.ScheduledTask, "selected")
        assert task.status == "active" and task.next_run == retry_at
        assert db.get(database.TaskRunLease, run_id) is None

    async def quiet(_reason):
        return None

    calls = []

    async def recovered_turn(task, db):
        calls.append(task.id)
        raise TaskNoop("New passive occurrence")

    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    monkeypatch.setattr(observer, "_execute_llm_task", recovered_turn)
    await observer._execute_task("selected", scheduled_for=retry_at)
    assert not calls  # The saved retry is not due yet.
    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: retry_at)
    await observer._execute_task("selected", scheduled_for=retry_at)
    assert calls == ["selected"]
    with store() as db:
        assert sorted(row.status for row in db.query(database.TaskRun).all()) == ["aborted", "skipped"]


@pytest.mark.asyncio
async def test_delivery_commit_cannot_flush_a_provisional_success_over_recovery(store, monkeypatch):
    now = datetime(2090, 12, 3, 12, 0)
    due_at = now - timedelta(minutes=1)
    _schedule(store, due_at)

    async def quiet(_reason):
        return None

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)
    original, observer = TaskScheduler(None), TaskScheduler(None)
    receipt_ids = []

    async def execute(_task, run_id):
        receipt_ids.append(run_id)
        return "Synthetic output", True

    async def delivery(_task, _result, db, **_kwargs):
        _expire(store, receipt_ids[0])
        assert observer._recover_task_runs()
        # Like the native session delivery, the callback can commit the
        # caller's session. Only its output may be pending, not run success.
        db.commit()

    monkeypatch.setattr(original, "_execute_action", execute)
    monkeypatch.setattr(original, "_deliver_task_result", delivery)
    await original._execute_task("selected", scheduled_for=due_at)
    assert len(receipt_ids) == 1
    with store() as db:
        assert db.get(database.TaskRun, receipt_ids[0]).status == "aborted"
        assert db.get(database.ScheduledTask, "selected").status == "paused"
        assert db.query(database.NotificationLog).count() == 0


@pytest.mark.asyncio
async def test_heartbeat_renews_a_live_lease_using_the_database_clock(store, monkeypatch):
    from sqlalchemy import select
    from src import task_run_leases

    now = datetime(2090, 12, 3, 12, 0)
    await_release = asyncio.Event()
    entered = asyncio.Event()

    async def action(_task, run_id):
        entered.set()
        await await_release.wait()
        raise TaskNoop("Synthetic")

    async def quiet(_reason):
        return None

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)
    monkeypatch.setattr(task_run_leases, "HEARTBEAT_SECONDS", 0.025)
    scheduler = TaskScheduler(None)
    monkeypatch.setattr(scheduler, "_execute_action", action)
    pending = asyncio.create_task(scheduler._execute_task("selected"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        run_id, holder = await _wait_for_lease(store)
        with store.begin() as db:
            soon = db.scalar(select(task_run_leases.db_epoch(db))) + 10
            db.get(database.TaskRunLease, run_id).expires_epoch = soon
        async with asyncio.timeout(5):
            while True:
                with store() as db:
                    current = db.get(database.TaskRunLease, run_id)
                    assert current.holder == holder
                    if current.expires_epoch > soon:
                        break
                await asyncio.sleep(0.02)
    finally:
        await_release.set()
        await asyncio.wait_for(pending, timeout=5)
    with store() as db:
        assert db.get(database.TaskRun, run_id).status == "skipped"
        assert db.get(database.TaskRunLease, run_id) is None


def test_lease_table_can_be_added_without_rewriting_legacy_history(store):
    from sqlalchemy import inspect

    with store.begin() as db:
        engine = db.get_bind()
        db.add(database.TaskRun(id="prior", task_id="selected", status="success", result="Saved"))
    database.TaskRunLease.__table__.drop(engine)
    assert not inspect(engine).has_table("task_run_leases")
    database.Base.metadata.create_all(engine)
    with store() as db:
        assert db.get(database.TaskRun, "prior").result == "Saved"
        assert db.query(database.TaskRunLease).count() == 0


@pytest.mark.asyncio
async def test_receipt_without_committed_ownership_is_not_dispatched(store, monkeypatch):
    from sqlalchemy import event

    scheduler = TaskScheduler(None)
    attempted = []

    def reject_lease(_mapper, _connection, lease):
        attempted.append(lease.run_id)
        raise OSError("Synthetic lease persistence failure")

    async def refuse_execution(*args, **kwargs):
        pytest.fail("The action started without a committed receipt lease")

    monkeypatch.setattr(scheduler, "_execute_task_locked", refuse_execution)
    scheduler._executing.add("selected")
    event.listen(database.TaskRunLease, "before_insert", reject_lease)
    try:
        await scheduler._execute_task("selected")
    finally:
        event.remove(database.TaskRunLease, "before_insert", reject_lease)
    assert len(attempted) == 1
    assert not scheduler._task_handles and not scheduler._executing
    with store() as db:
        assert db.query(database.TaskRun).count() == 0
        assert db.query(database.TaskRunLease).count() == 0


def test_bounded_recovery_prefers_expired_running_receipts_over_queued_backlog(store):
    """Prioritize receipts that may have caused effects, without dispatching."""
    from src import task_run_leases

    now = datetime(2090, 12, 3, 12, 0)
    due_at = now - timedelta(minutes=1)
    _schedule(store, due_at)

    with store.begin() as db:
        queued_ids = [f"backlog-{i:03d}" for i in range(100)]
        db.add_all([
            database.TaskRun(id=run_id, task_id="different", status="queued",
                             started_at=due_at - timedelta(seconds=1))
            for run_id in queued_ids
        ])
        db.add_all([
            database.TaskRun(id="exact-automatic", task_id="selected", status="running",
                             started_at=due_at),
            database.TaskRun(id="unrelated-live", task_id="different", status="running",
                             started_at=due_at),
        ])
        db.flush()
        db.add_all([
            database.TaskRunLease(run_id=run_id, holder="fixture-abandoned",
                                  expires_epoch=task_run_leases.db_epoch(db) - (1 if run_id == "backlog-000" else 10))
            for run_id in queued_ids
        ])
        db.add_all([
            database.TaskRunLease(run_id="exact-automatic", holder="fixture-abandoned",
                                  scheduled_for=due_at, expires_epoch=task_run_leases.db_epoch(db) - 1),
            database.TaskRunLease(run_id="unrelated-live", holder="fixture-live",
                                  expires_epoch=task_run_leases.db_epoch(db) + 120),
        ])

    assert task_run_leases.recover(store, lambda: now)
    with store() as db:
        receipt = db.get(database.TaskRun, "exact-automatic")
        assert receipt.status == "aborted" and receipt.finished_at == now
        assert "delivery may have occurred" in receipt.error
        task = db.get(database.ScheduledTask, "selected")
        assert task.status == "paused" and task.next_run is None
        assert db.get(database.TaskRun, "unrelated-live").status == "running"
        assert db.get(database.TaskRunLease, "unrelated-live").holder == "fixture-live"
        remaining, = db.query(database.TaskRun).filter_by(task_id="different", status="queued").all()
        assert remaining.id == "backlog-000"  # Oldest ID, but the most recent expiry.
        assert db.query(database.NotificationLog).count() == 0

    assert task_run_leases.recover(store, lambda: now)
    with store() as db:
        assert db.query(database.TaskRun).filter_by(task_id="different", status="queued").count() == 0
        assert db.get(database.TaskRun, "exact-automatic").finished_at == now
        assert db.get(database.TaskRun, "unrelated-live").status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("change,outcome", [
    ("pause", "success"), ("reschedule", "success"), ("reschedule", "skipped"), ("unchanged", "success"),
])
async def test_manual_run_completion_respects_concurrent_schedule_change(store, monkeypatch, change, outcome):
    """An exact receipt may finish without replacing current schedule ownership."""
    now = datetime(2090, 12, 3, 12, 0)
    old_due = now - timedelta(minutes=1)
    replacement_due = now + timedelta(hours=4)
    with store.begin() as db:
        task = db.get(database.ScheduledTask, "selected")
        task.schedule = "once"
        task.trigger_type = "schedule"
        task.scheduled_date = old_due
        task.next_run = old_due

    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    async def execute(_task, run_id):
        effects.append(run_id)
        entered.set()
        await release.wait()
        if outcome == "skipped":
            raise TaskNoop("Nothing to do in the fixture")
        return "Inert success", True

    async def discard_result(*_args, **_kwargs):
        pass

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    worker = TaskScheduler(None)
    monkeypatch.setattr(worker, "_execute_action", execute)
    monkeypatch.setattr(worker, "_deliver_task_result", discard_result)
    pending = asyncio.create_task(worker._execute_task("selected", bypass_model_slot=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with store.begin() as db:
            task = db.get(database.ScheduledTask, "selected")
            if change == "pause":
                task.status = "paused"
            elif change == "reschedule":
                task.scheduled_date = replacement_due
                task.next_run = replacement_due
    finally:
        release.set()
        await asyncio.wait_for(pending, timeout=5)
    with store() as db:
        receipt, = db.query(database.TaskRun).filter_by(task_id="selected").all()
        assert effects == [receipt.id] and receipt.status == outcome and receipt.finished_at == now
        task = db.get(database.ScheduledTask, "selected")
        assert task.last_run == now
        if change == "pause":
            assert task.status == "paused" and task.next_run == old_due
        elif change == "reschedule":
            assert task.status == "active" and task.next_run == replacement_due
        else:
            assert task.status == "completed" and task.next_run is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["pause", "reschedule", "unchanged"])
async def test_deferred_callback_cannot_replace_newer_schedule(store, monkeypatch, change):
    from src.builtin_actions import TaskDeferred

    now = datetime(2090, 12, 3, 12, 0)
    due = now - timedelta(minutes=1)
    replacement = now + timedelta(hours=2)
    _schedule(store, due)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def defer(_task, run_id):
        calls.append(run_id)
        entered.set()
        await release.wait()
        raise TaskDeferred("Inert fixture", delay_seconds=90)

    worker = TaskScheduler(None)
    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: now)
    monkeypatch.setattr(worker, "_execute_action", defer)
    pending = asyncio.create_task(worker._execute_task("selected", bypass_model_slot=True, scheduled_for=due))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with store.begin() as db:
            task = db.get(database.ScheduledTask, "selected")
            if change == "pause":
                task.status = "paused"
            elif change == "reschedule":
                task.next_run = replacement
    finally:
        release.set()
        await asyncio.wait_for(pending, timeout=5)

    run_id, = calls
    with store() as db:
        task = db.get(database.ScheduledTask, "selected")
        run = db.get(database.TaskRun, run_id)
        assert task.last_run is None
        assert db.query(database.NotificationLog).count() == 0
        if change == "unchanged":
            assert task.status == "active" and task.next_run == now + timedelta(seconds=90)
            assert run is None
            assert worker._task_defer_counts == {"selected": 1}
        else:
            assert task.status == ("paused" if change == "pause" else "active")
            assert task.next_run == (due if change == "pause" else replacement)
            assert run is not None and run.status == "aborted" and run.finished_at == now
            assert "no retry" in run.result
            assert worker._task_defer_counts == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_second", (False, True))
async def test_overlapping_manual_runs_keep_model_provenance(store, monkeypatch, stop_second):
    """Each leased receipt retains the model resolved for its own run."""
    with store.begin() as db:
        for key, owner in (("selected", "alice"), ("different", "bob")):
            task = db.get(database.ScheduledTask, key)
            task.owner = owner
            task.task_type = "llm"
            task.action = None
            task.prompt = "Offline fixture"
            task.notifications_enabled = False

    entered = {key: asyncio.Event() for key in ("selected", "different")}
    release = {key: asyncio.Event() for key in entered}
    delivered = {}

    async def inert_agent(_endpoint, model, task, _session, **_options):
        entered[task.id].set()
        await release[task.id].wait()
        return f"fixture answer from {model}"

    async def no_provider(*_args, **_kwargs):
        pytest.fail("No live provider or direct fallback allowed")

    async def capture(task, _result, _db, *, model):
        delivered[task.id] = model

    worker = TaskScheduler(None)
    monkeypatch.setattr(worker, "_resolve_defaults", lambda _db, owner: ("http://127.0.0.1:9", f"fixture-{owner}"))
    monkeypatch.setattr(worker, "_run_agent_loop", inert_agent)
    monkeypatch.setattr(worker, "_deliver_task_result", capture)
    monkeypatch.setattr(worker, "_log_to_assistant", lambda *_args: None)
    monkeypatch.setattr("src.task_endpoint.task_llm_call_async", no_provider)
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    monkeypatch.setattr("src.settings.get_setting", lambda _key, default=None: default)
    first = asyncio.create_task(worker._execute_task("selected", bypass_model_slot=True))
    second = None
    try:
        await asyncio.wait_for(entered["selected"].wait(), timeout=5)
        second = asyncio.create_task(worker._execute_task("different", bypass_model_slot=True))
        await asyncio.wait_for(entered["different"].wait(), timeout=5)
        if stop_second:
            with store() as db:
                run_id = db.query(database.TaskRun).filter_by(task_id="different").one().id
            assert await worker.stop_task_run("different", run_id)
        release["selected"].set()
        await asyncio.wait_for(first, timeout=5)
    finally:
        for gate in release.values():
            gate.set()
        await asyncio.wait_for(asyncio.gather(*[t for t in (first, second) if t is not None]), timeout=5)

    with store() as db:
        first_run = db.query(database.TaskRun).filter_by(task_id="selected").one()
        second_run = db.query(database.TaskRun).filter_by(task_id="different").one()
        assert first_run.status == "success"
        assert first_run.result == "fixture answer from fixture-alice"
        assert first_run.model == delivered["selected"] == "fixture-alice"
        if stop_second:
            assert second_run.status == "aborted" and second_run.model is None
            assert "different" not in delivered
        else:
            assert second_run.status == "success"
            assert second_run.model == delivered["different"] == "fixture-bob"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ("pause", "replace", "unchanged"))
async def test_exact_stop_settles_receipt_without_overwriting_new_schedule(store, monkeypatch, change):
    now = datetime(2090, 12, 3, 12, 0)
    due = now - timedelta(minutes=1)
    replacement = now + timedelta(hours=1)
    stop_at = now
    _schedule(store, due)
    entered, hold = asyncio.Event(), asyncio.Event()

    async def inert_action(_task, _run_id=None, **_kwargs):
        entered.set()
        await hold.wait()
        pytest.fail("The aborted fixture must not run to completion")

    monkeypatch.setattr("src.task_scheduler._utcnow", lambda: stop_at)
    worker = TaskScheduler(None)
    monkeypatch.setattr(worker, "_execute_action", inert_action)
    pending = asyncio.create_task(worker._execute_task("selected", bypass_model_slot=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with store.begin() as db:
            task = db.get(database.ScheduledTask, "selected")
            run_id = db.query(database.TaskRun).filter_by(task_id="selected", status="running").one().id
            if change == "pause":
                task.status = "paused"
            elif change == "replace":
                task.schedule = "once"
                task.scheduled_date = replacement
                task.next_run = replacement
        if change == "replace":
            # A different occurrence became due while this manual run was active.
            stop_at = replacement + timedelta(minutes=1)

        assert await worker.stop_task_run("selected", run_id)
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.wait_for(pending, timeout=5)

    with store() as db:
        receipt = db.get(database.TaskRun, run_id)
        assert receipt.status == "aborted" and receipt.finished_at == stop_at
        task = db.get(database.ScheduledTask, "selected")
        if change == "pause":
            assert task.status == "paused" and task.next_run == due
        elif change == "replace":
            assert task.schedule == "once" and task.scheduled_date == task.next_run == replacement
        else:
            assert task.status == "active" and task.next_run == now.replace(hour=13)
