"""The TUI reads notification receipts without consuming notices."""
import asyncio

import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput
from textual.widgets import Label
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


def _receipt(number):
    return {"id": f"r{number}", "name": f"Receipt {number:03}",
            "status": "queued" if number % 2 == 0 else "success",
            "timestamp": "2025-12-03T16:00:00Z", "body": "private message body"}


async def test_notification_history_expands_ordered_snapshot_up_to_cli_limit(tmp_path, monkeypatch):
    gateway = httpx.ASGITransport(app=build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1"))
    requests = []

    async def dispatch(request):
        if request.url.path != "/api/v1/workflows/notifications":
            return await gateway.handle_async_request(request)
        limit = int(request.url.params["limit"])
        requests.append((request.method, limit))
        # A notification arrives after the first read.
        newest = 120 if limit == 20 else 121
        return httpx.Response(200, json={
            "notifications": [_receipt(i) for i in range(newest, newest - limit, -1)],
            "has_more": True,
        })

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(84, 24)) as pilot:
            await _screen_contains(pilot, "web reply")
            await pilot.press("f7")
            await _screen_contains(pilot, "Showing 20")
            await _screen_contains(pilot, "M load older")
            for limit in (40, 60, 80, 100):
                await pilot.press("m")
                await _screen_contains(pilot, f"Showing {limit}")
            await _screen_contains(pilot, "100-receipt limit")
            await pilot.press("m")
            rows = str(app.screen.query_one("#receipt-rows", Label).render()).splitlines()
            assert [line.split(" · ")[0] for line in rows] == [
                f"Receipt {i:03}" for i in range(121, 21, -1)
            ]
            assert rows[0].endswith("success · 2025-12-03T16:00:00Z")
            assert "private message body" not in "\n".join(rows)
    assert requests == [("GET", limit) for limit in (20, 40, 60, 80, 100)]


@pytest.mark.parametrize("malformed", [True, False])
async def test_notification_history_preserves_last_snapshot_when_expansion_is_incomplete(
    tmp_path, monkeypatch, malformed
):
    gateway = httpx.ASGITransport(app=build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1"))
    limits = []

    async def dispatch(request):
        if request.url.path != "/api/v1/workflows/notifications":
            return await gateway.handle_async_request(request)
        limit = int(request.url.params["limit"])
        limits.append(limit)
        if limits == [20]:
            return httpx.Response(200, json={"notifications": [_receipt(2)], "has_more": True})
        if limits == [20, 40]:
            partial = {"notifications": [_receipt(3)]}
            if not malformed:
                partial["has_more"] = True
            return httpx.Response(200, json=partial)
        return httpx.Response(200, json={
            "notifications": [_receipt(2), _receipt(1)], "has_more": False,
        })

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(84, 24)) as pilot:
            await _screen_contains(pilot, "web reply")
            await pilot.press("f7")
            await _screen_contains(pilot, "Receipt 002")
            await pilot.press("m")
            await _screen_contains(pilot, "Could not load older receipts")
            await _screen_contains(pilot, "Receipt 002")
            assert "Receipt 003" not in str(app.screen.query_one("#receipt-rows", Label).render())
            await pilot.press("m")
            await _screen_contains(pilot, "Receipt 001")
            await pilot.press("m")
    assert limits == [20, 40, 40]


async def test_notification_history_ignores_busy_key_and_late_response_after_close(tmp_path, monkeypatch):
    gateway = httpx.ASGITransport(app=build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1"))
    limits = []
    reading = asyncio.Event()
    release = asyncio.Event()
    returned = asyncio.Event()

    async def dispatch(request):
        if request.url.path != "/api/v1/workflows/notifications":
            return await gateway.handle_async_request(request)
        limit = int(request.url.params["limit"])
        limits.append(limit)
        if limit == 20:
            return httpx.Response(200, json={"notifications": [_receipt(2)], "has_more": True})
        reading.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Imitate a transport that completes despite client cancellation.
            pass
        returned.set()
        return httpx.Response(200, json={"notifications": [_receipt(1)], "has_more": False})

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = _Harness(tui, "web-1")
        async with app.run_test(size=(84, 24)) as pilot:
            await _screen_contains(pilot, "web reply")
            original = app.screen
            await pilot.press("f7")
            await _screen_contains(pilot, "Receipt 002")
            try:
                await pilot.press("m")
                await asyncio.wait_for(reading.wait(), timeout=2)
                await pilot.press("m", "m", "escape")
            finally:
                release.set()
            await asyncio.wait_for(returned.wait(), timeout=2)
            assert app.screen is original
            assert original.query_one(ChatInput).has_focus
            await pilot.press("f7")
            await _screen_contains(pilot, "Receipt 002")
            assert "Receipt 001" not in str(app.screen.query_one("#receipt-rows", Label).render())
    assert limits == [20, 40, 20]


async def test_notification_history_refresh_retries_and_preserves_latest_snapshot(tmp_path, monkeypatch):
    gateway = httpx.ASGITransport(app=build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1"))
    reads = []

    async def dispatch(request):
        if request.url.path == "/api/health":
            return httpx.Response(200, text="ok")
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json={"models": []})
        if request.url.path == "/api/v1/agents":
            return httpx.Response(200, json={"agents": []})
        if request.url.path != "/api/v1/workflows/notifications":
            return await gateway.handle_async_request(request)
        reads.append((request.method, request.url.params["limit"]))
        if len(reads) in {1, 3}:
            return httpx.Response(503, json={"detail": "private diagnostic"})
        return httpx.Response(200, json={
            "notifications": [_receipt(2), _receipt(1)] if len(reads) == 4 else [_receipt(1)],
            "has_more": False,
        })

    async with AsyncGatewayClient("http://gateway.test", "tok",
                                  transport=httpx.MockTransport(dispatch)) as tui:
        app = MnerysTui(tui, "http://gateway.test")
        async with app.run_test(size=(84, 24)) as pilot:
            await _screen_contains(pilot, "web reply")
            await pilot.press("f7")
            await _screen_contains(pilot, "Could not read saved notifications.")
            await pilot.press("r")
            await _screen_contains(pilot, "Receipt 001")
            await pilot.press("r")
            await _screen_contains(pilot, "Could not refresh receipts")
            await _screen_contains(pilot, "Receipt 001")
            await pilot.press("r")
            await _screen_contains(pilot, "Receipt 002")
            rows = str(app.screen.query_one("#receipt-rows", Label).render()).splitlines()
            assert [row.split(" · ")[0] for row in rows] == ["Receipt 002", "Receipt 001"]
            assert all("private diagnostic" not in str(label.render()) for label in app.screen.query("Label"))
    assert reads == [("GET", "20")] * 4
