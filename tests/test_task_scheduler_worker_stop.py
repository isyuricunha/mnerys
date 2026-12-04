"""An authenticated Web stop may target the exact owned receipt on another worker."""

import asyncio

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from core import database
from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
from routes.task import task_routes
from src import task_run_leases
from src.gateway_workflow_views import GatewayWorkflowViews
from src.task_scheduler import TaskScheduler
from test_mnerys_gateway_text_sqlite_integration import isolated_legacy_session_database


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("queued", "running"))
async def test_remote_worker_observes_only_the_exact_pending_stop(isolated_legacy_session_database, monkeypatch, phase):
    _, _, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(task_routes, "SessionLocal", factory)
    monkeypatch.setattr(task_routes, "get_current_user", lambda request: request.headers.get("X-Fixture-Owner"))
    with factory.begin() as db:
        db.add(database.ScheduledTask(id="orchard", owner="alice", name="Orchard fixture",
                                      task_type="action", action="fixture-status", status="active"))

    first, second = TaskScheduler(None), TaskScheduler(None)
    release_heartbeat = asyncio.Event()
    heartbeat_started = asyncio.Event()
    entered = []
    both_running = asyncio.Event()
    hold = asyncio.Event()

    async def heartbeat_wait(delay):
        assert delay == task_run_leases.HEARTBEAT_SECONDS
        heartbeat_started.set()
        await release_heartbeat.wait()
        await asyncio.sleep(0.01)

    async def nothing_external(task_id, run_id, **options):
        assert task_id == "orchard"
        entered.append(run_id)
        if len(entered) == 2:
            both_running.set()
        await hold.wait()

    # A deterministic heartbeat in the fixture makes the pending/confirmed
    # distinction observable without relying on a production timer.
    monkeypatch.setattr(task_run_leases, "wait_heartbeat", heartbeat_wait)
    if phase == "queued":
        monkeypatch.setattr(first, "_execute_task_locked", nothing_external)
    else:
        async def work(task, run_id):
            await nothing_external(task.id, run_id)
        monkeypatch.setattr(first, "_execute_action", work)
    jobs = [asyncio.create_task(first._execute_task("orchard", bypass_model_slot=True,
                                                   release_executing=False)) for _ in range(2)]
    app = FastAPI()

    @app.middleware("http")
    async def fixture_authority(request, call_next):
        request.state.api_token = request.headers.get("X-Fixture-Delegated") == "yes"
        return await call_next(request)

    app.include_router(task_routes.setup_task_routes(second))
    try:
        await asyncio.wait_for(both_running.wait(), timeout=3)
        exact, other = entered
        chosen = first._run_handles[("orchard", exact)]
        unrelated = first._run_handles[("orchard", other)]
        transport = httpx.ASGITransport(app=app, root_path="/mnerys" if phase == "running" else "")
        async with httpx.AsyncClient(transport=transport, base_url="http://fixture.invalid") as web:
            path = "/api/tasks/orchard/stop"
            args = {"run_id": exact}
            assert (await web.post(path, params=args, headers={"X-Fixture-Owner": "bob"})).status_code == 403
            owner = {"X-Fixture-Owner": "alice", "Origin": "http://fixture.invalid", "Sec-Fetch-Site": "same-origin"}
            assert (await web.post(path, params=args, headers={"X-Fixture-Owner": "alice"})).status_code == 409
            assert (await web.post(path, params=args, headers=owner | {"X-Fixture-Delegated": "yes"})).status_code == 403
            assert (await web.post(path, params=args, headers=owner | {
                INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN,
            })).status_code == 403
            assert (await web.post(path, params=args, headers=owner | {"Sec-Fetch-Site": "same-site"})).status_code == 409
            expected = {"ok": True, "task_id": "orchard", "run_id": exact, "status": "stop_requested"}
            for _ in range(2):
                response = await web.post(path, params=args, headers=owner)
                assert response.status_code == 202 and response.json() == expected
            assert not any(job.done() for job in jobs)
            await asyncio.wait_for(heartbeat_started.wait(), timeout=3)
            pending = GatewayWorkflowViews(factory).runs("alice", "orchard", limit=10)
            assert [row["id"] for row in pending["runs"] if row.get("stop_requested") is True] == [exact]
            release_heartbeat.set()
            await asyncio.wait_for(asyncio.shield(asyncio.gather(chosen, return_exceptions=True)), timeout=3)
            assert chosen.done() and not unrelated.done()
            history = GatewayWorkflowViews(factory).runs("alice", "orchard", limit=10)
            assert {row["id"]: row["status"] for row in history["runs"]} == {exact: "aborted", other: phase}
            assert all("stop_requested" not in row for row in history["runs"])
            assert (await web.post(path, params=args, headers=owner)).status_code == 409
    finally:
        release_heartbeat.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.parametrize("obsolete", ("no-control", "expired", "different-holder"))
def test_remote_stop_refuses_unavailable_worker(isolated_legacy_session_database, obsolete):
    _, _, engine, *_ = isolated_legacy_session_database
    factory = sessionmaker(bind=engine, autoflush=False)
    with factory.begin() as db:
        db.add(database.ScheduledTask(id="orchard", owner="alice", name="Orchard fixture", status="active"))
        db.flush()
        db.add(database.TaskRun(id="seed", task_id="orchard", status="queued"))
        db.flush()
        task_run_leases.add_lease(db, "seed", "live", None)
        if obsolete != "no-control":
            task_run_leases.add_control(db, "seed", "old" if obsolete == "different-holder" else "live")
        if obsolete == "expired":
            db.flush()
            db.get(database.TaskRunLease, "seed").expires_epoch = 0

    assert not task_run_leases.request_stop(factory, "orchard", "seed", owner="alice")
    with factory() as db:
        assert db.get(database.TaskRun, "seed").status == "queued"
        control = db.get(database.TaskRunControl, "seed")
        assert control is None or control.stop_requested_epoch is None
