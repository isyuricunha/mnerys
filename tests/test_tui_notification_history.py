"""The TUI reads notification receipts without consuming notices."""
import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.chat import ChatInput
from tests.remote_gateway.v1_app_router import build_v1_app
from tests.test_mnerys_tui_continuity import _Harness
from tests.test_tui_archive_native import _screen_contains


@pytest.mark.parametrize("case", ["receipts", "empty", "denied", "oversized"])
async def test_notification_history_is_read_only(tmp_path, monkeypatch, case):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    asgi = httpx.ASGITransport(app=gateway)
    calls = []

    async def dispatch(request):
        calls.append((request.method, request.url.path))
        if request.url.path != "/api/v1/workflows/notifications":
            return await asgi.handle_async_request(request)
        assert request.url.params["limit"] == "20"
        if case == "denied":
            return httpx.Response(403, json={"detail": "not allowed"})
        receipt = {"id": "r1", "name": "[b]Literal receipt[/b]", "status": "success",
                   "timestamp": "2025-12-03T16:00:00Z", "body": "private message body"}
        rows = {"empty": [], "receipts": [receipt], "oversized": [receipt] * 21}[case]
        return httpx.Response(200, json={"notifications": rows, "has_more": case == "receipts"})

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(84, 24)) as pilot:
            await _screen_contains(pilot, "web reply")
            original = app.screen
            await pilot.press("f7")
            expected = {
                "receipts": "[b]Literal receipt[/b] · success · 2025-12-03T16:00:00Z",
                "empty": "No saved notification receipts.",
                "denied": "Could not read saved notifications.",
                "oversized": "Could not read saved notifications.",
            }
            await _screen_contains(pilot, expected[case])
            if case == "receipts":
                await _screen_contains(pilot, "Older receipts are not shown.")
            assert all("private message body" not in str(label.render())
                       for label in app.screen.query("Label"))
            await pilot.press("escape")
            assert app.screen is original
            assert original.query_one(ChatInput).has_focus
    assert calls.count(("GET", "/api/v1/workflows/notifications")) == 1
    assert all(method == "GET" for method, _ in calls)
