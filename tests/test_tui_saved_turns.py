"""Keyboard access to the same durable turn projection used by Web and CLI."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.chat import ChatInput
from mnerys_cli.tui import saved_turns
from tests.remote_gateway.v1_app_router import OWNER, build_v1_app
from tests.test_mnerys_tui_continuity import _Harness
from tests.test_tui_archive_native import _screen_contains


async def test_keyboard_can_read_saved_turn_without_sending_or_cancelling(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="running-turn")
    records.append_event(turn_id="running-turn", owner=OWNER, sequence=1,
                         kind="message.delta", payload={"text": "Unreleased draft"})
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="saved-turn")
    records.append_event(turn_id="saved-turn", owner=OWNER, sequence=1,
                         kind="message.delta", payload={"text": "unsaved partial"})
    records.append_event(turn_id="saved-turn", owner=OWNER, sequence=2,
                         kind="message.final", payload={"text": "Saved [b]literal[/b] reply"})
    records.finalize_turn(turn_id="saved-turn", owner=OWNER, status="completed")
    calls = []
    asgi = httpx.ASGITransport(app=gateway)

    async def dispatch(request):
        calls.append((request.method, request.url.path))
        return await asgi.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(95, 28)) as pilot:
            await _screen_contains(pilot, "web reply")
            original = app.screen
            await pilot.press("f6")
            await _screen_contains(pilot, "saved-turn")
            await pilot.press("enter")
            await _screen_contains(pilot, "Saved [b]literal[/b] reply")
            assert "unsaved partial" not in str(app.screen.query_one("#saved-turn-text").render())
            await pilot.press("tab")
            assert app.screen.query_one("#saved-turn-body").has_focus
            await pilot.press("shift+tab", "down", "enter")
            await _screen_contains(pilot, "running-turn · running · read-only")
            await _screen_contains(pilot, "No saved reply for this turn.")
            assert "Unreleased draft" not in str(app.screen.query_one("#saved-turn-text").render())
            await pilot.press("escape")
            assert app.screen is original
            assert original.query_one(ChatInput).has_focus
    assert ("GET", "/api/v1/sessions/web-1/turns") in calls
    assert ("GET", "/api/v1/turns/saved-turn/saved-view") in calls
    assert all(method == "GET" for method, _path in calls)
    assert records.read_turn(turn_id="running-turn", owner=OWNER)["status"] == "running"

@pytest.mark.parametrize("mismatch", ["session", "turn"])
async def test_async_reads_reject_another_identity(mismatch):
    def wrong_identity(request):
        assert request.method == "GET"
        if mismatch == "session":
            return httpx.Response(200, json={"session_id": "another-session", "turns": []})
        return httpx.Response(200, json={"turn_id": "another-turn", "status": "completed", "text": "Other reply"})

    async with AsyncGatewayClient("https://gateway.test", "tok",
                                  transport=httpx.MockTransport(wrong_identity)) as client:
        with pytest.raises(MnerysCliError, match="did not confirm"):
            if mismatch == "session":
                await client.session_turns("web-1", limit=20)
            else:
                await client.saved_turn_view("saved-turn")


async def test_watch_follows_one_running_turn_to_its_confirmed_saved_reply(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="exact-turn")
    records.append_event(turn_id="exact-turn", owner=OWNER, sequence=1,
                         kind="message.delta", payload={"text": "Unreleased preview"})
    calls = []
    asgi = httpx.ASGITransport(app=gateway)

    async def dispatch(request):
        calls.append((request.method, request.url.path))
        return await asgi.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(95, 28)) as pilot:
            await _screen_contains(pilot, "web reply")
            await pilot.press("f6")
            await _screen_contains(pilot, "exact-turn")
            await pilot.press("w")
            await _screen_contains(pilot, "exact-turn · running · watching")
            await _screen_contains(pilot, "No saved reply for this turn.")
            records.append_event(turn_id="exact-turn", owner=OWNER, sequence=2,
                                 kind="message.final", payload={"text": "Exact final from Gateway"})
            records.finalize_turn(turn_id="exact-turn", owner=OWNER, status="completed")
            await _screen_contains(pilot, "Exact final from Gateway")
            await _screen_contains(pilot, "exact-turn · completed · read-only")
            await pilot.press("escape")
    saved_reads = [path for method, path in calls if "/saved-view" in path]
    assert len(saved_reads) >= 2
    assert set(saved_reads) == {"/api/v1/turns/exact-turn/saved-view"}
    assert all(method == "GET" for method, _path in calls)


@pytest.mark.parametrize("end_watch", ["stop", "timeout"])
async def test_watch_never_cancels_the_gateway_turn(tmp_path, monkeypatch, end_watch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="running-turn")
    monkeypatch.setattr(saved_turns, "_WATCH_INTERVAL", 0.05)
    if end_watch == "timeout":
        monkeypatch.setattr(saved_turns, "_WATCH_SECONDS", 0.3)
    asgi = httpx.ASGITransport(app=gateway)
    calls = []

    async def dispatch(request):
        calls.append((request.method, request.url.path))
        return await asgi.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(94, 28)) as pilot:
            await _screen_contains(pilot, "web reply")
            await pilot.press("f6")
            await _screen_contains(pilot, "running-turn")
            await pilot.press("w")
            if end_watch == "stop":
                await _screen_contains(pilot, "running-turn · running · watching")
                await pilot.press("w")
                await _screen_contains(pilot, "Stopped watching running-turn.")
            else:
                await _screen_contains(pilot, "Watch timed out for running-turn.")
            await _screen_contains(pilot, "R rechecks this turn · Esc closes")
            reads = len(calls)
            await pilot.pause(0.2)
            assert len(calls) == reads
            assert records.read_turn(turn_id="running-turn", owner=OWNER)["status"] == "running"
            await pilot.press("escape")
    assert all(method == "GET" for method, _path in calls)


async def test_reading_another_turn_discards_a_late_watch_response(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="other-turn")
    records.append_event(turn_id="other-turn", owner=OWNER, sequence=1, kind="message.final",
                         payload={"text": "Chosen reply"})
    records.finalize_turn(turn_id="other-turn", owner=OWNER, status="completed")
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="slow-turn")
    started, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    asgi = httpx.ASGITransport(app=gateway)
    paths = []

    async def dispatch(request):
        paths.append((request.method, request.url.path))
        if request.url.path == "/api/v1/turns/slow-turn/saved-view":
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()  # Model a response already queued at cancellation.
            delivered.set()
        return await asgi.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(95, 28)) as pilot:
            try:
                await _screen_contains(pilot, "web reply")
                await pilot.press("f6")
                await _screen_contains(pilot, "slow-turn")
                await pilot.press("w")
                await asyncio.wait_for(started.wait(), timeout=2)
                await pilot.press("down", "enter")
                await _screen_contains(pilot, "Chosen reply")
                release.set()
                await asyncio.wait_for(delivered.wait(), timeout=2)
                await pilot.pause(0.1)
                assert "Chosen reply" in str(app.screen.query_one("#saved-turn-text").render())
                assert "other-turn · completed" in str(app.screen.query_one("#saved-turn-notice").render())
                await pilot.press("escape")
            finally:
                release.set()
    assert all(method == "GET" for method, _path in paths)


async def test_preview_follows_released_text_and_keeps_final_reply_separate(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="preview-turn")
    records.append_event(turn_id="preview-turn", owner=OWNER, sequence=1,
                         kind="message.delta", payload={"text": "First [b]literal[/b]"})
    records.append_event(turn_id="preview-turn", owner=OWNER, sequence=2,
                         kind="tool.completed", payload={"text": "private tool metadata"})
    monkeypatch.setattr(saved_turns, "_WATCH_INTERVAL", 0.06)
    http = httpx.ASGITransport(app=gateway)
    reads = []

    async def dispatch(request):
        if request.url.path.endswith("/saved-view"):
            reads.append((request.method, request.url.path, request.url.params.get("after_text")))
        return await http.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(95, 28)) as pilot:
            await _screen_contains(pilot, "web reply")
            await pilot.press("f6")
            await _screen_contains(pilot, "preview-turn")
            await pilot.press("w")
            await _screen_contains(pilot, "preview-turn · running · watching")
            assert not any(cursor is not None for _, _, cursor in reads)
            await pilot.press("p")
            await _screen_contains(pilot, "Live preview (incomplete)")
            await _screen_contains(pilot, "First [b]literal[/b]")
            await pilot.press("p")  # Keeping preview on the same turn is idempotent.
            records.append_event(turn_id="preview-turn", owner=OWNER, sequence=3,
                                 kind="message.delta", payload={"text": " and next"})
            await _screen_contains(pilot, "First [b]literal[/b] and next")
            preview = app.screen.query_one("#saved-turn-preview")
            body = str(preview.render())
            assert body.count("First") == 1 and "private tool metadata" not in body
            assert "First" not in str(app.screen.query_one("#saved-turn-text").render())
            records.append_event(turn_id="preview-turn", owner=OWNER, sequence=4,
                                 kind="message.final", payload={"text": "Saved final differs"})
            records.finalize_turn(turn_id="preview-turn", owner=OWNER, status="completed")
            await _screen_contains(pilot, "Saved final differs")
            assert not preview.display
            assert "First" not in str(preview.render())
            await pilot.press("escape")
    assert ("GET", "/api/v1/turns/preview-turn/saved-view", "0") in reads
    assert ("GET", "/api/v1/turns/preview-turn/saved-view", "1") in reads
    assert all(method == "GET" for method, _path, _cursor in reads)


async def test_preview_cap_switches_to_status_only_without_limiting_the_final(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="capped-turn")
    records.append_event(turn_id="capped-turn", owner=OWNER, sequence=1,
                         kind="message.delta", payload={"text": "12345 discarded"})
    monkeypatch.setattr(saved_turns, "_WATCH_INTERVAL", 0.06)
    monkeypatch.setattr(saved_turns, "_PREVIEW_LIMIT", 5)
    asgi = httpx.ASGITransport(app=gateway)
    status_only = asyncio.Event()
    cursors = []

    async def dispatch(request):
        if request.url.path.endswith("/saved-view"):
            cursor = request.url.params.get("after_text")
            cursors.append(cursor)
            if cursor is None:
                status_only.set()
        return await asgi.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(95, 28)) as pilot:
            await _screen_contains(pilot, "web reply")
            await pilot.press("f6")
            await _screen_contains(pilot, "capped-turn")
            await pilot.press("p")
            await _screen_contains(pilot, "[Preview limit reached.]")
            await asyncio.wait_for(status_only.wait(), timeout=2)
            preview = app.screen.query_one("#saved-turn-preview")
            assert "12345" in str(preview.render()) and "discarded" not in str(preview.render())
            records.append_event(turn_id="capped-turn", owner=OWNER, sequence=2,
                                 kind="message.final", payload={"text": "Complete saved reply"})
            records.finalize_turn(turn_id="capped-turn", owner=OWNER, status="completed")
            await _screen_contains(pilot, "Complete saved reply")
            assert not preview.display
    assert cursors[0] == "0" and all(cursor is None for cursor in cursors[1:])


async def test_async_preview_refuses_a_cursor_that_moves_backwards():
    def wrong_cursor(request):
        assert request.url.params["after_text"] == "4"
        return httpx.Response(200, json={
            "turn_id": "turn", "status": "running", "text": None,
            "preview": "Not a confirmed continuation", "next_after_text": 3,
        })

    async with AsyncGatewayClient("https://gateway.test", "tok",
                                  transport=httpx.MockTransport(wrong_cursor)) as client:
        with pytest.raises(MnerysCliError, match="did not confirm"):
            await client.saved_turn_view("turn", after_text=4)


async def test_recheck_updates_exact_displayed_review_without_writing(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="other-turn")
    records.finalize_turn(turn_id="other-turn", owner=OWNER, status="completed")
    records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="review-turn")
    records.finalize_turn(turn_id="review-turn", owner=OWNER, status="awaiting_approval")
    reads = []
    unavailable = False
    asgi = httpx.ASGITransport(app=gateway)

    async def dispatch(request):
        reads.append((request.method, request.url.path))
        if unavailable and request.url.path.endswith("/saved-view"):
            return httpx.Response(503)
        return await asgi.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(95, 28)) as pilot:
            await _screen_contains(pilot, "web reply")
            original = app.screen
            original.query_one(ChatInput).load_text("unsent draft")
            await pilot.press("f6")
            await _screen_contains(pilot, "review-turn · awaiting_approval")
            await pilot.press("enter")
            await _screen_contains(pilot, "review-turn · awaiting_approval · read-only")
            await pilot.press("down", "tab")
            assert app.screen.query_one("#saved-turn-body").has_focus
            pending_list = app.screen.query_one("#saved-turn-list")
            pending, other = pending_list.children
            assert pending.turn_id == "review-turn" and other.turn_id == "other-turn"
            assert pending_list.highlighted_child is other
            records.interrupt_stale_turns(before=datetime.now(timezone.utc) + timedelta(seconds=2))
            unavailable = True
            await pilot.press("r")
            await _screen_contains(pilot, "Could not confirm saved turn review-turn.")
            await _screen_contains(pilot, "R rechecks this turn · Esc closes")
            assert pending_list.highlighted_child is other
            assert app.screen.query_one("#saved-turn-body").has_focus
            assert "awaiting_approval" in str(pending.query_one(saved_turns.Label).render())
            unavailable = False
            await pilot.press("r")
            await _screen_contains(pilot, "review-turn · interrupted · read-only")
            await _screen_contains(pilot, "Effects could not be confirmed.")
            await _screen_contains(pilot, "Verify what happened before trying again.")
            assert "interrupted" in str(pending.query_one(saved_turns.Label).render())
            assert "completed" in str(other.query_one(saved_turns.Label).render())
            assert app.screen.query_one("#saved-turn-body").has_focus
            await pilot.press("escape")
            assert app.screen is original
            assert original.query_one(ChatInput).has_focus
            assert original.query_one(ChatInput).text == "unsent draft"
    assert [(method, path) for method, path in reads if path.endswith("/saved-view")] == [
        ("GET", "/api/v1/turns/review-turn/saved-view"),
    ] * 3
    assert all(method == "GET" for method, _path in reads)


@pytest.mark.parametrize("initially_unavailable", [True, False])
async def test_recheck_recovers_same_saved_turn_list_without_reopening(
    tmp_path, monkeypatch, initially_unavailable,
):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    records = gateway.state.gateway_turn_records
    calls = []
    list_path = "/api/v1/sessions/web-1/turns"
    asgi = httpx.ASGITransport(app=gateway)
    unavailable = initially_unavailable

    async def dispatch(request):
        calls.append((request.method, request.url.path))
        if unavailable and request.url.path == list_path:
            return httpx.Response(503)
        return await asgi.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(95, 28)) as pilot:
            await _screen_contains(pilot, "web reply")
            original = app.screen
            original.query_one(ChatInput).load_text("unsent draft")
            await pilot.press("f6")
            await _screen_contains(
                pilot, "The Gateway did not confirm this conversation's saved turns"
                if initially_unavailable else "No saved turns for this conversation",
            )
            screen = app.screen
            assert calls.count(("GET", list_path)) == 1
            unavailable = False
            records.open_turn(owner=OWNER, session_id="web-1", incarnation_id="epoch-a", turn_id="exact-turn")
            records.finalize_turn(turn_id="exact-turn", owner=OWNER, status="completed")
            await pilot.press("r")
            await _screen_contains(pilot, "exact-turn · completed")
            assert app.screen is screen
            assert screen.query_one("#saved-turn-list").has_focus
            await pilot.press("enter")
            await _screen_contains(pilot, "exact-turn · completed · read-only")
            await pilot.press("escape")
            assert app.screen is original
            assert original.query_one(ChatInput).has_focus
            assert original.query_one(ChatInput).text == "unsent draft"
    assert calls.count(("GET", list_path)) == 2
    assert [(method, path) for method, path in calls if path.endswith("/saved-view")] == [
        ("GET", "/api/v1/turns/exact-turn/saved-view"),
    ]
    assert all(method == "GET" for method, _path in calls)
