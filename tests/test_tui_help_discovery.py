"""Keyboard discoverability on a small terminal with a real saved conversation."""

import httpx
from textual.containers import VerticalScroll
from textual.widgets import Label

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import HelpScreen, MnerysTui
from mnerys_cli.tui.chat import ChatInput
from tests.remote_gateway.v1_app_router import build_v1_app
from tests.test_tui_archive_native import _screen_contains


async def test_small_terminal_help_can_scroll_and_preserves_the_chat_draft(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    calls = []

    async def dispatch(request):
        calls.append((request.method, request.url.path))
        assert request.method == "GET"
        if request.url.path == "/api/health":
            return httpx.Response(200)
        assert request.headers.get("authorization") == "Bearer tok"
        return await transport.handle_async_request(request)

    async with AsyncGatewayClient(
        "http://gateway.test", "tok", transport=httpx.MockTransport(dispatch),
    ) as client:
        app = MnerysTui(client, "http://gateway.test")
        async with app.run_test(size=(48, 14)) as pilot:
            await _screen_contains(pilot, "web reply")
            chat = app.screen
            composer = chat.query_one(ChatInput)
            composer.load_text("leave this draft intact")
            composer.move_cursor((0, 4))
            before = calls[:]

            await pilot.press("f1")
            assert isinstance(app.screen, HelpScreen)
            panel = app.screen.query_one("#help-panel")
            assert panel.region.x >= 0 and panel.region.right <= 48
            listing = app.screen.query_one("#help-shortcuts", VerticalScroll)
            assert listing.has_focus
            assert listing.max_scroll_y > 0
            labels = list(listing.query(Label))
            rows = "\n".join(label.render().plain for label in labels)
            assert "? / F1" in rows and "F9" in rows

            assert labels[-1].region.y >= listing.content_region.bottom
            await pilot.press("pagedown", "end")
            await pilot.pause(0.25)
            assert listing.scroll_y == listing.max_scroll_y
            assert listing.scroll_y > 0
            assert labels[-1].region.bottom <= listing.content_region.bottom
            await pilot.press("home")
            await pilot.pause(0.25)
            assert listing.scroll_y == 0
            await pilot.press("escape")

            assert app.screen is chat and composer.has_focus
            assert composer.text == "leave this draft intact"
            assert composer.cursor_location == (0, 4)
            assert calls == before
