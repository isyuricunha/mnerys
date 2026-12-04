"""The TUI reads the active conversation's saved root, not the local shell's."""

import httpx
import pytest
from textual.widgets import Label

from core.database import Session
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput
from tests.remote_gateway.v1_app_router import build_v1_app
from tests.test_tui_archive_native import _screen_contains


@pytest.mark.parametrize("problem", ["missing", "wrong", "denied", "control"])
async def test_working_directory_reads_exact_session_and_preserves_draft(tmp_path, monkeypatch, problem):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    table = Session.__table__
    path = str(tmp_path / "[literal] workspace")
    reads = []

    def change_settings(**fields):
        with gateway.state.test_engine.begin() as db:
            db.execute(table.update().where(table.c.id == "web-1").values(**fields))

    async def dispatch(request):
        assert request.method == "GET"
        if request.url.path == "/api/health":
            return httpx.Response(200)
        if request.url.path in ("/api/v1/models", "/api/v1/agents"):
            return httpx.Response(200, json={request.url.path.rsplit("/", 1)[-1]: []})
        if request.url.path.endswith("/settings"):
            reads.append(request.url.path)
            assert request.headers.get("authorization") == "Bearer tok"
            assert not request.url.query and not request.content
            if len(reads) == 3:
                if problem == "missing":
                    return httpx.Response(200, json={"id": "web-1", "revision": 1})
                if problem == "wrong":
                    return httpx.Response(200, json={
                        "id": "other-session", "cwd": "/foreign/private", "revision": 1,
                    })
                if problem == "control":
                    return httpx.Response(200, json={
                        "id": "web-1", "cwd": "/unsafe\n/foreign/private", "revision": 1,
                    })
                return await transport.handle_async_request(request)
        return await transport.handle_async_request(request)

    async with AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.MockTransport(dispatch)) as client:
        app = MnerysTui(client, "http://gateway.test")
        async with app.run_test(size=(78, 22)) as pilot:
            await _screen_contains(pilot, "web reply")
            chat = app.screen
            composer = chat.query_one(ChatInput)
            composer.load_text("keep this draft")
            composer.move_cursor((0, 4))
            await pilot.press("f1")
            await _screen_contains(pilot, "read the saved working directory")
            await pilot.press("escape")
            await pilot.press("f3")
            await _screen_contains(pilot, "No working directory is saved.")
            await _screen_contains(pilot, "Does not verify access or set a local directory.")
            change_settings(cwd=path, revision=1)
            await pilot.press("r")
            await _screen_contains(pilot, path)
            if problem == "denied":
                change_settings(owner="different-owner")
            await pilot.press("r")
            await _screen_contains(pilot, "Could not confirm the saved directory.")
            labels = [str(label.render()) for label in app.screen.query(Label)]
            assert all(path not in label and "/foreign/private" not in label for label in labels)
            await pilot.press("escape")
            assert app.screen is chat and composer.has_focus
            assert composer.text == "keep this draft" and composer.cursor_location == (0, 4)
    assert reads == ["/api/v1/sessions/web-1/settings"] * 3
