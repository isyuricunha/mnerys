"""Keyboard acceptance for owner-scoped saved history pages."""

import asyncio

import pytest
from textual.app import App
from textual.widgets import Label

from mnerys_cli.tui.chat import ChatInput, ChatScreen, SavedHistoryScreen
from mnerys_cli.tui.widgets import UserMessage


class Harness(App):
    def __init__(self, chat):
        super().__init__()
        self.chat = chat

    async def on_mount(self):
        await self.push_screen(self.chat)


class Gateway:
    def __init__(self):
        self.reads = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.hold_old = False
        self.wrong_id = False
        self.archived = False

    async def session_detail(self, session_id, *, offset=0, limit=200):
        self.reads.append((session_id, offset, limit))
        if self.hold_old and session_id == "one" and offset == 0:
            self.entered.set()
            await self.release.wait()
        total = 201
        # Persisted offsets count hidden messages, not the rendered subset.
        return {
            "session": {"id": "unrelated" if self.wrong_id else session_id, "archived": self.archived},
            "offset": offset, "limit": limit, "total": total,
            "has_more_before": offset > 0, "has_more_after": offset + limit < total,
            "history": [{"role": "user", "content": f"{session_id} record {offset}"}],
        }

    async def model_limits(self, session_id):
        return None

    async def reasoning(self):
        return {"effort": "auto"}


def visible(screen):
    return [str(widget.render()) for widget in screen.query(UserMessage)]


@pytest.mark.asyncio
async def test_latest_window_and_keyboard_history_do_not_discard_draft():
    gateway = Gateway()
    chat = ChatScreen(gateway, "one")
    app = Harness(chat)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert visible(chat) == ["one record 1"]
        assert gateway.reads == [("one", 0, 200), ("one", 1, 200)]
        chat.query_one(ChatInput).load_text("unsent draft")
        await pilot.press("f9")
        await pilot.pause()
        assert isinstance(app.screen, SavedHistoryScreen)
        assert visible(app.screen) == ["one record 200"]
        await pilot.press("right")
        await pilot.pause()
        assert gateway.reads.count(("one", 200, 200)) == 1
        await pilot.press("left")
        await pilot.pause()
        assert visible(app.screen) == ["one record 0"]
        await pilot.press("left", "right")
        await pilot.pause()
        assert visible(app.screen) == ["one record 200"]
        await pilot.press("escape")
        assert app.screen is chat
        assert chat.query_one(ChatInput).text == "unsent draft"
        assert visible(chat) == ["one record 1"]


@pytest.mark.asyncio
async def test_page_with_wrong_conversation_is_not_rendered():
    gateway = Gateway()
    chat = ChatScreen(gateway, "one")
    app = Harness(chat)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.press("f9")
        await pilot.pause()
        gateway.wrong_id = True
        await pilot.press("left")
        await pilot.pause()
        assert visible(app.screen) == ["one record 200"]
        assert "Could not confirm" in str(app.screen.query_one("#history-status", Label).render())


@pytest.mark.asyncio
async def test_dismissed_delayed_page_cannot_land_in_a_new_conversation():
    gateway = Gateway()
    chat = ChatScreen(gateway, "one")
    app = Harness(chat)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.press("f9")
        await pilot.pause()
        gateway.hold_old = True
        await pilot.press("left")
        await asyncio.wait_for(gateway.entered.wait(), 2)
        await pilot.press("escape")
        assert app.screen is chat
        await app.switch_screen(ChatScreen(gateway, "two"))
        gateway.release.set()
        await pilot.pause()
        assert visible(app.screen) == ["two record 1"]
        await pilot.press("f9")
        await pilot.pause()
        assert visible(app.screen) == ["two record 200"]


@pytest.mark.asyncio
async def test_archived_preview_stays_read_only_across_history_pages():
    gateway = Gateway()
    gateway.archived = True
    chat = ChatScreen(gateway, "one", search_preview=True)
    app = Harness(chat)
    async with app.run_test(size=(100, 30)) as pilot:
        assert chat.query_one(ChatInput).disabled
        await pilot.press("f9", "left")
        await pilot.pause()
        assert isinstance(app.screen, SavedHistoryScreen)
        await pilot.press("left")
        await pilot.pause()
        assert visible(app.screen) == ["one record 0"]
        await pilot.press("escape")
        assert app.screen is chat
        assert chat.query_one(ChatInput).disabled
