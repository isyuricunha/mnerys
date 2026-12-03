"""The TUI reports only the account setting confirmed by the real Gateway."""

import httpx
import pytest
from textual.widgets import Select

from mnerys_cli.async_client import AsyncGatewayClient
from tests.remote_gateway.v1_app_router import build_v1_app
from tests.test_mnerys_tui_continuity import _Harness
from tests.test_tui_archive_native import _screen_contains


class ObservedTransport(httpx.ASGITransport):
    def __init__(self, app):
        super().__init__(app=app)
        self.seen = []
        self.read_unavailable = False
        self.wrong_receipt = False

    async def handle_async_request(self, request):
        if request.url.path == "/api/v1/reasoning":
            self.seen.append(request.method)
            if request.method == "GET" and self.read_unavailable:
                return httpx.Response(503, json={"detail": "Fixture preference unavailable"})
            if request.method == "PUT" and self.wrong_receipt:
                return httpx.Response(200, json={"effort": "off"})
        return await super().handle_async_request(request)


def _gateway(tmp_path, monkeypatch):
    from routes import prefs_routes

    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "prefs.json"))
    return build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")


@pytest.mark.asyncio
async def test_tui_hydrates_and_refreshes_without_writing_back_over_another_client(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path, monkeypatch)
    transport = ObservedTransport(gateway)
    async with (
        AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as terminal,
        AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.ASGITransport(app=gateway)) as other,
    ):
        await other.set_reasoning("high")
        app = _Harness(terminal, "web-1")
        async with app.run_test(size=(91, 28)) as pilot:
            selector = app.screen.query_one("#reasoning-choice", Select)
            assert selector.value == "high" and not selector.disabled
            assert transport.seen == ["GET"]
            await other.set_reasoning("low")
            await pilot.press("ctrl+r")
            assert selector.value == "low" and not selector.disabled
            assert transport.seen == ["GET", "GET"]
            assert (await other.reasoning())["effort"] == "low"
            selector.focus()
            await pilot.press("enter", "end", "enter")
            await _screen_contains(pilot, "Global reasoning: max")
            assert selector.value == "max"
            assert transport.seen == ["GET", "GET", "PUT"]
            assert (await other.reasoning())["effort"] == "max"


@pytest.mark.asyncio
async def test_tui_never_displays_unknown_or_unconfirmed_reasoning_as_saved(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path, monkeypatch)
    transport = ObservedTransport(gateway)
    transport.read_unavailable = True
    async with (
        AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as terminal,
        AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.ASGITransport(app=gateway)) as other,
    ):
        await other.set_reasoning("medium")
        app = _Harness(terminal, "web-1")
        async with app.run_test(size=(91, 28)) as pilot:
            selector = app.screen.query_one("#reasoning-choice", Select)
            assert selector.is_blank() and selector.disabled
            assert transport.seen == ["GET"]
            transport.read_unavailable = False
            await pilot.press("ctrl+r")
            assert selector.value == "medium" and not selector.disabled
            transport.wrong_receipt = True
            selector.focus()
            await pilot.press("enter", "end", "enter")
            await _screen_contains(pilot, "reasoning preference not confirmed")
            assert selector.is_blank() and selector.disabled
            assert transport.seen == ["GET", "GET", "PUT"]
            assert (await other.reasoning())["effort"] == "medium"
