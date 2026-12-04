"""The terminal advertises tool names without implying execution authority."""

import httpx
from textual.widgets import Label

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput
from tests.remote_gateway.v1_app_router import build_v1_app
from tests.test_tui_archive_native import _screen_contains


async def test_keyboard_tool_inventory_is_read_only_and_discards_stale_names(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    reads = []
    availability = "available"

    async def dispatch(request):
        assert request.method == "GET"
        if request.url.path == "/api/health":
            return httpx.Response(200)
        if request.url.path == "/api/v1/tools":
            assert request.headers.get("authorization") == "Bearer tok"
            assert not request.content and not request.url.query
            reads.append(availability)
            if availability == "unavailable":
                return httpx.Response(403, json={"detail": "private diagnostic"})
            if availability == "invalid":
                return httpx.Response(200, json={"tools": ["valid-name", "hidden\nname"]})
        return await transport.handle_async_request(request)

    gateway.state.tool_discovery = ["manage_notes", "[b]literal[/b]"]
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.MockTransport(dispatch)) as client:
        app = MnerysTui(client, "http://gateway.test")
        async with app.run_test(size=(78, 22)) as pilot:
            await _screen_contains(pilot, "web reply")
            assert reads == []
            chat = app.screen
            composer = chat.query_one(ChatInput)
            composer.load_text("leave this draft intact")
            composer.move_cursor((0, 4))
            await pilot.press("f1")
            await _screen_contains(pilot, "read advertised tool names")
            await pilot.press("escape", "f10")
            await _screen_contains(pilot, "manage_notes")
            await _screen_contains(pilot, "[b]literal[/b]")
            await _screen_contains(pilot, "Does not confirm permission or execution")

            availability = "unavailable"
            await pilot.press("r")
            await _screen_contains(pilot, "Could not confirm the advertised tool names")
            labels = [str(label.render()) for label in app.screen.query(Label)]
            assert not any("manage_notes" in label or "private diagnostic" in label for label in labels)

            availability = "invalid"
            await pilot.press("r")
            await _screen_contains(pilot, "Could not confirm the advertised tool names")
            assert all("valid-name" not in str(label.render()) for label in app.screen.query(Label))

            availability = "empty"
            gateway.state.tool_discovery = []
            await pilot.press("r")
            await _screen_contains(pilot, "No tool names advertised")
            await pilot.press("escape")
            assert app.screen is chat and composer.has_focus
            assert composer.text == "leave this draft intact" and composer.cursor_location == (0, 4)

    assert reads == ["available", "unavailable", "invalid", "empty"]
