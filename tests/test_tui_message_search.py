"""The interactive TUI searches the real Gateway without opening a new turn."""

import asyncio

import httpx
import pytest
from textual.widgets import Input

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.chat import ChatInput
from tests.remote_gateway.v1_app_router import build_v1_app
from tests.test_mnerys_tui_continuity import _Harness
from tests.test_tui_archive_native import _screen_contains


@pytest.mark.asyncio
async def test_keyboard_search_can_open_the_exact_archived_result_read_only(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    async with httpx.AsyncClient(base_url="http://gateway.test", transport=transport) as browser:
        response = await browser.post("/api/v1/sessions/web-1/archive",
                                      json={"archived": True, "expected_revision": 0},
                                      headers={"Authorization": "Bearer tok"})
        assert response.status_code == 200
    client = AsyncGatewayClient("http://gateway.test", "tok", transport=transport)
    app = _Harness(client, "web-1")
    async with app.run_test(size=(95, 32)) as pilot:
        await _screen_contains(pilot, "archived · read-only")
        await pilot.press("ctrl+f")
        query = app.screen.query_one("#session-search-query", Input)
        assert query.has_focus
        await pilot.press("h", "e", "l", "l", "o", "enter")
        await _screen_contains(pilot, "No saved messages match")
        await pilot.press("tab", "space", "shift+tab", "enter")
        await _screen_contains(pilot, "hello from the web")
        await pilot.press("down", "enter")
        await _screen_contains(pilot, "archived · read-only")
        assert app.screen.query_one(ChatInput).disabled
        assert (await client.session_detail("web-1"))["session"]["archived"] is True


@pytest.mark.asyncio
async def test_async_search_shares_confirmed_archive_scope(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as client:
        matches = await client.search_sessions("hello", limit=5)
        assert [hit["session_id"] for hit in matches["results"]] == ["web-1"]
        await client.set_session_archived("web-1", archived=True, expected_revision=0)
        assert (await client.search_sessions("hello", limit=5))["results"] == []
        matches = await client.search_sessions("hello", limit=5, archived=True)
        assert matches["archived"] is True
        assert [hit["session_id"] for hit in matches["results"]] == ["web-1"]


@pytest.mark.asyncio
async def test_restoring_a_hit_in_another_client_does_not_make_its_preview_editable(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as client:
        await client.set_session_archived("web-1", archived=True, expected_revision=0)
        before = (await client.session_detail("web-1"))["history"]
        app = _Harness(client, "web-1")
        async with app.run_test(size=(74, 24)) as pilot:
            original = app.screen
            await pilot.press("ctrl+f", "tab", "space", "shift+tab")
            await pilot.press("h", "e", "l", "l", "o", "enter")
            await _screen_contains(pilot, "hello from the web")
            await client.set_session_archived("web-1", archived=False, expected_revision=1)
            await pilot.press("down", "enter")
            await _screen_contains(pilot, "read-only preview")
            await _screen_contains(pilot, "hello from the web")
            assert app.screen is not original
            assert app.screen.session_id == "web-1"
            assert app.screen.query_one(ChatInput).disabled
            await app.screen.send_user_message("This preview must never send")
            await pilot.press("escape")
            assert app.screen is original
            detail = await client.session_detail("web-1")
            assert detail["session"]["archived"] is False
            assert detail["history"] == before


@pytest.mark.asyncio
async def test_search_does_not_replace_a_new_scope_with_a_late_response(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    started = asyncio.Event()
    deliver_late = asyncio.Event()
    finished = asyncio.Event()

    class SlowActiveClient(AsyncGatewayClient):
        async def search_sessions(self, query, *, limit, archived=False):
            page = await super().search_sessions(query, limit=limit, archived=archived)
            if archived:
                return page
            started.set()
            try:
                await deliver_late.wait()
            except asyncio.CancelledError:
                # Model a transport that already has the response when cancellation arrives.
                await deliver_late.wait()
            finally:
                finished.set()
            return page

    async with SlowActiveClient("http://gateway.test", "tok", transport=transport) as client:
        app = _Harness(client, "web-1")
        async with app.run_test(size=(84, 26)) as pilot:
            original = app.screen
            await pilot.press("ctrl+f", "h", "e", "l", "l", "o", "enter")
            await asyncio.wait_for(started.wait(), 2)
            await pilot.press("tab", "space", "shift+tab", "enter")
            await _screen_contains(pilot, "No saved messages match")
            deliver_late.set()
            await asyncio.wait_for(finished.wait(), 2)
            await pilot.pause()
            assert len(app.screen.query_one("#session-search-results").children) == 0
            await pilot.press("escape")
            assert app.screen is original
            assert app.screen.query_one(ChatInput).has_focus


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["idle", "pending-approval", "cancelling", "unconfirmed-page"])
async def test_active_search_refreshes_only_confirmed_history_when_idle(tmp_path, monkeypatch, state):
    from types import SimpleNamespace

    from core import database

    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as client:
        app = _Harness(client, "web-1")
        async with app.run_test(size=(84, 26)) as pilot:
            original = app.screen
            await _screen_contains(pilot, "web reply")

            async def unexpected_model_limits(*args, **kwargs):
                pytest.fail("Passive history refresh must not probe model limits")

            monkeypatch.setattr(client, "model_limits", unexpected_model_limits)
            await pilot.press("d", "r", "a", "f", "t", "left", "left")
            composer = original.query_one(ChatInput)
            original_cursor = composer.cursor_location
            with database.SessionLocal() as db:
                db.add(database.ChatMessage(
                    id="web-late", session_id="web-1", role="user",
                    content="newly saved elsewhere", timestamp=database.utcnow_naive(),
                ))
                db.commit()
            await pilot.press("ctrl+f", "n", "e", "w", "l", "y", "enter")
            await _screen_contains(pilot, "newly saved elsewhere")
            if state == "pending-approval":
                original.pending_approval_id = "fixture-pending"
            elif state == "cancelling":
                original.active_pump = SimpleNamespace(_cancel_requested=True)
            elif state == "unconfirmed-page":
                real_detail = client.session_detail

                async def unconfirmed_detail(*args, **kwargs):
                    detail = await real_detail(*args, **kwargs)
                    return {**detail, "total": -1}

                monkeypatch.setattr(client, "session_detail", unconfirmed_detail)
            await pilot.press("down", "enter")
            assert app.screen is original
            if state == "idle":
                await _screen_contains(pilot, "newly saved elsewhere")
            else:
                await _screen_contains(pilot, (
                    "Latest saved history could not be confirmed" if state == "unconfirmed-page"
                    else "A turn is still settling"
                ))
                await _screen_contains(pilot, "web reply")
                from mnerys_cli.tui.widgets import UserMessage
                assert not any("newly saved elsewhere" in str(row.render())
                               for row in original.query(UserMessage))
            assert composer.has_focus and composer.text == "draft"
            assert composer.cursor_location == original_cursor
    with database.SessionLocal() as db:
        assert db.query(database.GatewayTurn).count() == 0


@pytest.mark.asyncio
async def test_missing_archived_search_result_keeps_the_focused_draft(tmp_path, monkeypatch):
    from core import database

    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    with database.SessionLocal() as db:
        db.add(database.Session(
            id="draft-1", name="Draft conversation", owner="alice", model="m1",
            endpoint_url="http://127.0.0.1:9/v1", revision=0,
            incarnation_id="epoch-draft", created_at=database.utcnow_naive(),
            updated_at=database.utcnow_naive(),
        ))
        db.commit()
    transport = httpx.ASGITransport(app=gateway)
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as client:
        await client.set_session_archived("web-1", archived=True, expected_revision=0)
        app = _Harness(client, "draft-1")
        async with app.run_test(size=(84, 26)) as pilot:
            original = app.screen
            await pilot.press("d", "r", "a", "f", "t", "ctrl+f", "tab", "space", "shift+tab")
            await pilot.press("h", "e", "l", "l", "o", "enter")
            await _screen_contains(pilot, "hello from the web")
            with database.SessionLocal() as db:
                db.query(database.ChatMessage).filter_by(session_id="web-1").delete()
                db.query(database.Session).filter_by(id="web-1").delete()
                db.commit()
            await pilot.press("down", "enter")
            assert app.screen is original
            await _screen_contains(pilot, "Could not open search result")
            composer = original.query_one(ChatInput)
            assert composer.has_focus and composer.text == "draft"
        with database.SessionLocal() as db:
            assert db.query(database.GatewayTurn).count() == 0
