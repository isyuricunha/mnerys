"""Keyboard-only archive handoff against the real Gateway and SQLite."""

import httpx
import pytest
from textual.widgets import Static

from core import database
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.chat import ChatInput

from tests.remote_gateway.v1_app_router import OWNER, FakeManager, build_v1_app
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


@pytest.mark.asyncio
@pytest.mark.parametrize("archived_elsewhere", [False, True])
async def test_reopening_current_conversation_preserves_draft(tmp_path, monkeypatch, archived_elsewhere):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.ASGITransport(app=gateway)) as client:
        app = _Harness(client, "web-1")
        async with app.run_test(size=(100, 32)) as pilot:
            await _screen_contains(pilot, "hello from the web")
            original = app.screen
            await pilot.press("d", "r", "a", "f", "t", "ctrl+s")
            await _screen_contains(pilot, "Web conversation")
            if archived_elsewhere:
                await client.set_session_archived("web-1", archived=True, expected_revision=0)
            await pilot.press("down", "enter")
            await _screen_contains(pilot, "hello from the web")
            assert app.screen is original
            composer = app.screen.query_one(ChatInput)
            assert composer.text == "draft"
            assert composer.disabled is archived_elsewhere
            if archived_elsewhere:
                await _screen_contains(pilot, "archived · read-only")
            else:
                assert composer.has_focus


@pytest.mark.asyncio
async def test_unavailable_selection_keeps_current_conversation_and_draft(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    transport = httpx.ASGITransport(app=gateway)

    vanished_id = "vanished"
    FakeManager().create_session(
        session_id=vanished_id, name="Another conversation",
        endpoint_url="http://model.invalid", model="fixture", owner=OWNER,
    )
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as client:
        app = _Harness(client, "web-1")
        async with app.run_test(size=(100, 32)) as pilot:
            await _screen_contains(pilot, "hello from the web")
            original = app.screen
            await pilot.press("d", "r", "a", "f", "t", "ctrl+s")
            await _screen_contains(pilot, "Another conversation")
            # The list was valid when loaded. Another client removes the selected row
            # before the real Gateway handles the detail request.
            with database.SessionLocal() as db:
                row = db.get(database.Session, vanished_id)
                assert row is not None
                db.execute(database.Session.__table__.delete().where(database.Session.id == vanished_id))
                db.commit()
            picker = app.screen
            for index, row in enumerate(picker.list_view.children):
                if row.id == f"session-{vanished_id}":
                    picker.list_view.index = index
                    break
            else:
                pytest.fail("Missing exact selectable row")
            await pilot.press("enter")
            await _screen_contains(pilot, "Could not open conversation")
            assert app.screen is original
            composer = app.screen.query_one(ChatInput)
            assert composer.has_focus and composer.text == "draft"


@pytest.mark.asyncio
async def test_session_picker_preserves_live_turn_controls_until_cancel(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    FakeManager().create_session(
        session_id="other", name="Another conversation",
        endpoint_url="http://model.invalid", model="fixture", owner=OWNER,
    )
    async with AsyncGatewayClient("http://gateway.test", "tok", transport=httpx.ASGITransport(app=gateway)) as client:
        app = _Harness(client, "web-1")
        async with app.run_test(size=(100, 32)) as pilot:
            await _screen_contains(pilot, "hello from the web")
            chat = app.screen
            chat.post_message(ChatInput.Submitted("wait-turn"))
            await _screen_contains(pilot, "turn streaming")
            pump = chat.active_pump
            assert pump is not None

            await pilot.press("ctrl+s")
            await _screen_contains(pilot, "Another conversation")
            attempts = []

            async def record_post(request):
                if request.method == "POST" and request.url.path == "/api/v1/sessions":
                    attempts.append(request)

            client._client.event_hooks["request"].append(record_post)
            await pilot.press("n", "n", "e", "w", "enter")
            await _screen_contains(pilot, "Finish or cancel the active turn before creating a conversation.")
            assert not attempts
            await pilot.press("escape")
            assert app.screen is chat

            async def select_other():
                await pilot.press("ctrl+s")
                await _screen_contains(pilot, "Another conversation")
                picker = app.screen
                picker.list_view.index = next(index for index, row in enumerate(picker.list_view.children)
                                              if row.id == "session-other")
                await pilot.press("enter")

            await select_other()
            assert app.screen is chat
            await _screen_contains(pilot, "Finish or cancel the active turn before switching conversations.")
            assert chat.active_pump is pump and chat._tracker_is_live()
            await pilot.press("escape")
            await _screen_contains(pilot, "turn cancelled")
            receipt = await client.turn_snapshot(pump.turn_id)
            assert receipt["turn_id"] == pump.turn_id and receipt["status"] == "cancelled"
            await select_other()
            assert app.screen.session_id == "other"


@pytest.mark.asyncio
async def test_restored_picker_result_does_not_replace_active_draft(tmp_path, monkeypatch):
    gateway = build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")
    FakeManager().create_session(
        session_id="recovered", name="Stored conversation",
        endpoint_url="http://model.invalid", model="fixture", owner=OWNER,
    )
    transport = httpx.ASGITransport(app=gateway)
    async with (
        AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as client,
        AsyncGatewayClient("http://gateway.test", "tok", transport=transport) as other,
    ):
        await other.set_session_archived("recovered", archived=True, expected_revision=0)
        app = _Harness(client, "web-1")
        async with app.run_test(size=(100, 32)) as pilot:
            await _screen_contains(pilot, "hello from the web")
            original = app.screen
            await pilot.press("d", "r", "a", "f", "t", "ctrl+s", "v")
            await _screen_contains(pilot, "Stored conversation")

            # The exact ID is still valid, but it is no longer an archived selection.
            await other.set_session_archived("recovered", archived=False, expected_revision=1)
            await pilot.press("down", "enter")
            await _screen_contains(pilot, "This conversation is no longer confirmed archived.")
            assert app.screen is original
            assert app.screen.query_one(ChatInput).has_focus
            assert app.screen.query_one(ChatInput).text == "draft"

            # A fresh selection in the active list can open the restored conversation.
            await pilot.press("ctrl+s")
            await _screen_contains(pilot, "Stored conversation")
            picker = app.screen
            picker.list_view.index = next(
                i for i, row in enumerate(picker.list_view.children) if row.id == "session-recovered"
            )
            await pilot.press("enter")
            await _screen_contains(pilot, "Stored conversation")
            assert app.screen.session_id == "recovered"
            assert not app.screen.query_one(ChatInput).disabled
            assert (await client.session_detail("recovered"))["history"] == []
