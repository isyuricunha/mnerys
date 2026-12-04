"""The keyboard TUI uses the same owner-scoped Gateway workflow filter as CLI."""

from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy.orm import sessionmaker
from textual.widgets import Label, OptionList

from core.database import ScheduledTask, TaskRun, TaskRunControl, TaskRunLease
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.chat import ChatInput
from src.database_schema import TaskRunUnconfirmedOutcome
from src.gateway_workflow_views import GatewayWorkflowViews
from tests.remote_gateway.v1_app_router import OWNER, build_v1_app
from tests.test_mnerys_tui_continuity import _Harness
from tests.test_tui_archive_native import _screen_contains


async def test_workflow_scope_filters_before_limit_and_never_changes_tasks(tmp_path, monkeypatch):
    app = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    for model in (ScheduledTask, TaskRun, TaskRunLease, TaskRunControl, TaskRunUnconfirmedOutcome):
        model.__table__.create(app.state.test_engine, checkfirst=True)
    factory = sessionmaker(bind=app.state.test_engine)
    app.state.gateway_workflow_views = GatewayWorkflowViews(factory)
    instant = datetime(2026, 12, 4, 10)
    with factory.begin() as db:
        db.add(ScheduledTask(id="paused", name="[b]Paused orchard[/b]", owner=OWNER,
                             schedule="once", status="paused", created_at=instant,
                             prompt="private workflow prompt"))
        for number in range(101):
            db.add(ScheduledTask(id=f"active-{number}", name=f"Active workflow {number}", owner=OWNER,
                                 schedule="once", status="active", next_run=instant,
                                 created_at=instant + timedelta(seconds=number + 1)))
        db.add(ScheduledTask(id="foreign", name="Foreign workflow", owner="bob",
                             schedule="once", status="paused", created_at=instant))
        db.flush()
        db.add(TaskRun(id="queued-exact", task_id="paused", status="queued", started_at=instant))
        db.add(TaskRun(id="oldest-exact", task_id="active-1", status="success", started_at=instant))
        db.add(TaskRun(id="foreign-run", task_id="foreign", status="success", started_at=instant))

    gateway = httpx.ASGITransport(app=app)
    calls, substituted, unconfirmed_run, refresh_unavailable = [], False, True, False

    async def dispatch(request):
        calls.append((
            request.method, request.url.path, request.url.params.get("status"),
            request.url.params.get("limit"),
        ))
        if substituted and request.url.path == "/api/v1/workflows":
            # Legacy Gateway ignored the status filter.
            return httpx.Response(200, json={"workflows": [], "has_more": False})
        if refresh_unavailable and request.url.path == "/api/v1/workflows/active-1/runs":
            return httpx.Response(503, json={"detail": "Unavailable"})
        if unconfirmed_run and request.url.path == "/api/v1/workflows/paused/runs":
            return httpx.Response(200, json={"runs": [], "has_more": False})
        return await gateway.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as client:
        tui = _Harness(client, "web-1")
        async with tui.run_test(size=(84, 24)) as pilot:
            await _screen_contains(pilot, "web reply")
            original = tui.screen
            original.query_one(ChatInput).load_text("unsent draft")
            await pilot.press("f4")
            await _screen_contains(pilot, "Showing 20 active workflows.")
            await _screen_contains(pilot, "More matches exist")
            workflow_screen = tui.screen
            content = workflow_screen.query_one("#workflow-list-body", OptionList)
            assert str(content.get_option_at_index(0).prompt) == (
                "Active workflow 100 · active-100 · next 2026-12-04T10:00:00Z"
            )
            await pilot.press("down")
            for limit in (40, 60, 80, 100):
                await pilot.press("m")
                await _screen_contains(pilot, f"Showing {limit} active workflows.")
                assert content.get_option_at_index(content.highlighted).id == "active-99"
            await _screen_contains(pilot, "Reached the 100-workflow limit.")
            assert content.option_count == 100
            assert content.get_option_at_index(99).id == "active-1"
            await pilot.press("m", "end", "enter")
            await _screen_contains(pilot, "oldest-exact · success")
            await _screen_contains(pilot, "Schedule: active · Next run: 2026-12-04T10:00:00Z")
            with factory.begin() as db:
                db.get(ScheduledTask, "active-1").status = "paused"
            await pilot.press("r")
            await _screen_contains(pilot, "Schedule: paused")
            schedule = str(tui.screen.query_one("#workflow-runs-schedule", Label).render())
            assert "Next run" not in schedule
            await _screen_contains(pilot, "oldest-exact · success")
            refresh_unavailable = True
            await pilot.press("r")
            await _screen_contains(pilot, "Could not confirm this workflow's saved runs.")
            assert not str(tui.screen.query_one("#workflow-runs-schedule", Label).render())
            assert not str(tui.screen.query_one("#workflow-runs-rows", Label).render())
            refresh_unavailable = False
            with factory.begin() as db:
                db.get(ScheduledTask, "active-1").status = "active"
            await pilot.press("escape")
            assert tui.screen is workflow_screen and content.has_focus
            assert content.get_option_at_index(content.highlighted).id == "active-1"
            await pilot.press("r")
            await _screen_contains(pilot, "Showing 100 active workflows.")
            assert content.get_option_at_index(content.highlighted).id == "active-1"
            substituted = True
            await pilot.press("p")
            await _screen_contains(pilot, "Could not confirm paused workflows.")
            assert content.option_count == 0
            substituted = False
            await pilot.press("r")
            await _screen_contains(pilot, "Showing 1 paused workflow.")
            assert str(content.get_option_at_index(0).prompt) == "[b]Paused orchard[/b] · paused"
            await pilot.press("enter")
            await _screen_contains(pilot, "Could not confirm this workflow's saved runs.")
            assert not str(tui.screen.query_one("#workflow-runs-schedule", Label).render())
            assert not str(tui.screen.query_one("#workflow-runs-rows", Label).render())
            unconfirmed_run = False
            await pilot.press("r")
            await _screen_contains(pilot, "queued-exact · queued · Queued: 2026-12-04T10:00:00Z")
            text = str(tui.screen.query_one("#workflow-runs-rows", Label).render())
            assert "Started:" not in text and "foreign-run" not in text
            await pilot.press("escape")
            assert tui.screen is workflow_screen and content.has_focus and content.highlighted == 0
            await pilot.press("a")
            await _screen_contains(pilot, "Showing 20 active workflows.")
            await pilot.press("escape")
            assert tui.screen is original
            composer = original.query_one(ChatInput)
            assert composer.has_focus and composer.text == "unsent draft"

    assert [(status, limit) for _, path, status, limit in calls if path == "/api/v1/workflows"] == [
        ("active", "20"), ("active", "40"), ("active", "60"), ("active", "80"), ("active", "100"),
        ("active", "100"), ("paused", "20"), ("paused", "20"), ("active", "20"),
    ]
    assert [path for _, path, _, _ in calls if path.endswith("/runs")] == [
        *(["/api/v1/workflows/active-1/runs"] * 3),
        "/api/v1/workflows/paused/runs", "/api/v1/workflows/paused/runs",
    ]
    assert all(method == "GET" for method, _, _, _ in calls)
    with factory() as db:
        assert db.query(ScheduledTask).count() == 103
        assert db.get(ScheduledTask, "paused").status == "paused"

@pytest.mark.parametrize("response", [
    {"workflow_id": "another-workflow", "runs": [], "has_more": False},
    {"workflow_id": "selected", "runs": [{"id": "same"}, {"id": "same"}], "has_more": False},
    {"workflow_id": "selected", "runs": [{"id": "one"}, {"id": "two"}, {"id": "three"}], "has_more": False},
    {"workflow_id": "selected", "runs": [], "has_more": True},
    {"workflow_id": "selected", "runs": [{"id": "one", "started_at": ["not text"]}], "has_more": False},
])
async def test_workflow_run_reader_rejects_unconfirmed_receipts(response):
    def dispatch(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/workflows/selected/runs"
        assert request.url.params["limit"] == "2"
        return httpx.Response(200, json=response)

    async with AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.MockTransport(dispatch)) as client:
        with pytest.raises(MnerysCliError):
            await client.workflow_runs("selected", limit=2)


async def test_workflow_run_tui_distinguishes_recovered_outcome_from_normal_abort():
    from textual.app import App

    from mnerys_cli.tui.workflows import WorkflowRunsScreen

    class ReadOnlyClient:
        async def workflow_runs(self, workflow_id, *, limit):
            assert workflow_id == "selected"
            assert limit > 0
            common = {"started_at": "2026-12-04T10:00:00Z", "finished_at": None}
            return {"has_more": False, "runs": [
                {**common, "id": "recovered", "status": "aborted",
                 "worker_outcome_unconfirmed": True, "error": "private worker details"},
                {**common, "id": "ordinary", "status": "aborted"},
                {**common, "id": "active", "status": "running", "worker_lease_expired": True},
            ]}

    app = App()
    async with app.run_test(size=(96, 24)) as pilot:
        app.push_screen(WorkflowRunsScreen(ReadOnlyClient(), "selected"))
        await _screen_contains(pilot, "Showing 3 saved runs.")
        await _screen_contains(pilot, "Schedule: unavailable")
        rows = str(app.screen.query_one("#workflow-runs-rows", Label).render()).splitlines()
        assert "Worker outcome not confirmed; delivery may have occurred. Check before rerunning." in rows[0]
        assert "private worker details" not in rows[0]
        assert rows[1] == "ordinary · aborted · Started: 2026-12-04T10:00:00Z"
        assert "Worker lease expired; outcome unconfirmed." in rows[2]
        assert "Check before rerunning." not in rows[2]
