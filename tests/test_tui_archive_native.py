"""Keyboard-only archive handoff against the real Gateway and SQLite."""

import httpx
import pytest
from textual.widgets import Static

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.chat import ChatInput

from tests.remote_gateway.v1_app_router import build_v1_app
from tests.test_mnerys_tui_continuity import _Harness


async def _screen_contains(pilot, needle):
    for _ in range(60):
        await pilot.pause(0.05)
        if any(needle in str(w.render()) for w in pilot.app.screen.query(Static)):
            return
    pytest.fail(f"Expected TUI message: {needle}")


@pytest.mark.asyncio
async def test_keyboard_archive_restore_keeps_history_and_blocks_live_input(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    client = AsyncGatewayClient("http://gateway.test", "tok", transport=transport)
    app = _Harness(client, "web-1")
    async with app.run_test(size=(110, 36)) as pilot:
        await _screen_contains(pilot, "hello from the web")
        await pilot.press("ctrl+s")
        await _screen_contains(pilot, "Web conversation")
        await pilot.press("down", "x")
        await _screen_contains(pilot, "Conversation archived.")
        assert await client.sessions() == []
        await pilot.press("escape")
        await _screen_contains(pilot, "archived · read-only")
        assert app.screen.query_one(ChatInput).disabled
        await app.screen.send_user_message("Must not start an archived turn")
        assert [x["content"] for x in (await client.session_detail("web-1"))["history"]] == [
            "hello from the web", "web reply",
        ]

        await pilot.press("ctrl+s", "v")
        await _screen_contains(pilot, "Archived conversations")
        await _screen_contains(pilot, "Web conversation")
        await pilot.press("down", "x")
        await _screen_contains(pilot, "Conversation restored.")
        await pilot.press("escape")
        assert not app.screen.query_one(ChatInput).disabled
        assert [row["id"] for row in await client.sessions()] == ["web-1"]
        assert (await client.session_settings("web-1"))["revision"] == 2


@pytest.mark.asyncio
async def test_tui_can_read_a_conversation_archived_in_another_client(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)
    async with httpx.AsyncClient(base_url="http://gateway.test", transport=transport) as other:
        response = await other.post(
            "/api/v1/sessions/web-1/archive", json={"archived": True, "expected_revision": 0},
            headers={"Authorization": "Bearer tok"},
        )
        assert response.status_code == 200
    client = AsyncGatewayClient("http://gateway.test", "tok", transport=transport)
    app = _Harness(client, "web-1")
    async with app.run_test(size=(110, 36)) as pilot:
        await _screen_contains(pilot, "hello from the web")
        await _screen_contains(pilot, "archived · read-only")
        assert app.screen.query_one(ChatInput).disabled
        saved = await client.session_detail("web-1")
        assert saved["session"]["archived"] is True and len(saved["history"]) == 2


@pytest.mark.asyncio
async def test_archiving_a_tui_conversation_does_not_cancel_its_current_turn(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    client = AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.ASGITransport(app=gateway))
    app = _Harness(client, "web-1")
    async with app.run_test(size=(90, 32)) as pilot:
        await _screen_contains(pilot, "hello from the web")
        chat = app.screen
        chat.post_message(ChatInput.Submitted("wait-turn"))
        await _screen_contains(pilot, "turn streaming")
        await pilot.press("ctrl+s")
        await _screen_contains(pilot, "Web conversation")
        await pilot.press("down", "x")
        await _screen_contains(pilot, "Conversation archived.")
        assert chat._tracker_is_live()
        await pilot.press("escape")
        await _screen_contains(pilot, "archived · read-only")
        assert chat._tracker_is_live()
        await pilot.press("escape")
        await _screen_contains(pilot, "turn cancelled")
