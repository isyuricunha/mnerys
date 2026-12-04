"""Read the same private onboarding checklist through native Textual keys."""

from types import SimpleNamespace

import httpx
import pytest
from textual.containers import VerticalScroll
from textual.widgets import Label

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput
from routes import prefs_routes
from tests.remote_gateway.v1_app_router import OWNER, build_v1_app
from tests.test_tui_archive_native import _screen_contains


@pytest.mark.parametrize("failure", [401, 503, 404, 200])
async def test_keyboard_checklist_reads_owner_snapshot_without_changing_draft(tmp_path, monkeypatch, failure):
    app = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    app.state.auth_manager = SimpleNamespace(users={OWNER: {"created": 100.0}})
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "prefs.json"))
    gateway = httpx.ASGITransport(app=app)
    requests = []
    status_calls = 0

    async def dispatch(request):
        nonlocal status_calls
        requests.append((request.method, request.url.path))
        if request.url.path == "/api/health":
            return httpx.Response(200)
        if request.url.path in ("/api/v1/models", "/api/v1/agents"):
            return httpx.Response(200, json={request.url.path.rsplit("/", 1)[-1]: []})
        if request.url.path == "/api/v1/onboarding":
            assert request.headers.get("authorization") == "Bearer tok"
            assert not request.url.query and not request.content
            status_calls += 1
            if status_calls == 3:
                if failure == 401:
                    # Real route denies a token whose account is no longer active.
                    app.state.auth_manager.users = {}
                    denied = await gateway.handle_async_request(request)
                    assert denied.status_code == 401
                    return denied
                if failure == 200:
                    return httpx.Response(200, json={
                        "status": "completed", "revision": 4,
                        "steps": ["identity", "language", "provider", "memory", "tools", "telegram"],
                        "reviewed": ["identity"], "detail": "Private transport detail",
                    })
                return httpx.Response(failure, json={"detail": "Private transport detail"})
        return await gateway.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.MockTransport(dispatch)) as client:
        tui = MnerysTui(client, "http://gateway.test")
        async with tui.run_test(size=(72, 21)) as pilot:
            await _screen_contains(pilot, "web reply")
            chat = tui.screen
            composer = chat.query_one(ChatInput)
            composer.load_text("unchanged unsent draft")
            composer.move_cursor((0, 5))
            await pilot.press("f1")
            await _screen_contains(pilot, "read setup checklist progress")
            await pilot.press("escape")
            await pilot.resize_terminal(46, 12)
            await pilot.press("f2")
            await _screen_contains(pilot, "Not started · 0 of 6 reviewed")
            await _screen_contains(pilot, "Checklist review does not verify provider or tool access.")
            body = tui.screen.query_one("#setup-body", VerticalScroll)
            assert body.has_focus and body.max_scroll_y > 0
            await pilot.press("end")
            await pilot.pause(0.3)
            assert body.scroll_y > 0
            # Simulate an authorized account update through the real router.
            async with httpx.AsyncClient(transport=gateway, base_url="http://gateway.test",
                                         headers={"Authorization": "Bearer tok"}) as other:
                for action in [
                    {"action": "resume", "revision": 0},
                    {"action": "review", "step": "identity", "revision": 1},
                    {"action": "skip", "revision": 2},
                ]:
                    assert (await other.patch("/api/v1/onboarding", json=action)).status_code == 200
            await pilot.press("r")
            await _screen_contains(pilot, "Skipped · 1 of 6 reviewed")
            await _screen_contains(pilot, "Identity: reviewed")
            await pilot.press("r")
            await _screen_contains(pilot, "Could not confirm setup progress.")
            assert not any("Identity: reviewed" in str(row.render()) or "Private transport detail" in str(row.render())
                           for row in tui.screen.query(Label))
            await pilot.press("escape")
            assert tui.screen is chat and composer.has_focus
            assert composer.text == "unchanged unsent draft"
            assert composer.cursor_location == (0, 5)
    assert status_calls == 3
    assert all(method == "GET" for method, _ in requests)
    assert prefs_routes.read_onboarding_for_owner(OWNER, 100.0).revision == 3
