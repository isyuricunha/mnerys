"""The keyboard TUI uses the same owner-scoped Gateway workflow filter as CLI."""

from datetime import datetime, timedelta

import httpx
from sqlalchemy.orm import sessionmaker
from textual.widgets import Label

from core.database import ScheduledTask
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.chat import ChatInput
from src.gateway_workflow_views import GatewayWorkflowViews
from tests.remote_gateway.v1_app_router import OWNER, build_v1_app
from tests.test_mnerys_tui_continuity import _Harness
from tests.test_tui_archive_native import _screen_contains


async def test_workflow_scope_filters_before_limit_and_never_changes_tasks(tmp_path, monkeypatch):
    app = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    ScheduledTask.__table__.create(app.state.test_engine, checkfirst=True)
    factory = sessionmaker(bind=app.state.test_engine)
    app.state.gateway_workflow_views = GatewayWorkflowViews(factory)
    instant = datetime(2026, 12, 4, 10)
    with factory.begin() as db:
        db.add(ScheduledTask(id="paused", name="[b]Paused orchard[/b]", owner=OWNER,
                             schedule="once", status="paused", created_at=instant,
                             prompt="private workflow prompt"))
        for number in range(21):
            db.add(ScheduledTask(id=f"active-{number}", name=f"Active workflow {number}", owner=OWNER,
                                 schedule="once", status="active", next_run=instant,
                                 created_at=instant + timedelta(seconds=number + 1)))
        db.add(ScheduledTask(id="foreign", name="Foreign workflow", owner="bob",
                             schedule="once", status="paused", created_at=instant))

    gateway = httpx.ASGITransport(app=app)
    calls, substituted = [], False

    async def dispatch(request):
        calls.append((request.method, request.url.path, request.url.params.get("status")))
        if substituted and request.url.path == "/api/v1/workflows":
            # Legacy Gateway ignored the status filter.
            return httpx.Response(200, json={"workflows": [], "has_more": False})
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
            content = tui.screen.query_one("#workflow-list-rows", Label)
            assert "Active workflow 20 · active-20 · next 2026-12-04T10:00:00Z" in str(content.render())
            substituted = True
            await pilot.press("p")
            await _screen_contains(pilot, "Could not confirm paused workflows.")
            assert not str(content.render())
            substituted = False
            await pilot.press("r")
            await _screen_contains(pilot, "Showing 1 paused workflow.")
            assert str(content.render()) == "[b]Paused orchard[/b] · paused"
            await pilot.press("a")
            await _screen_contains(pilot, "Showing 20 active workflows.")
            await pilot.press("escape")
            assert tui.screen is original
            composer = original.query_one(ChatInput)
            assert composer.has_focus and composer.text == "unsent draft"

    assert [status for _, path, status in calls if path == "/api/v1/workflows"] == [
        "active", "paused", "paused", "active",
    ]
    assert all(method == "GET" for method, _, _ in calls)
    with factory() as db:
        assert db.query(ScheduledTask).count() == 23
        assert db.get(ScheduledTask, "paused").status == "paused"
