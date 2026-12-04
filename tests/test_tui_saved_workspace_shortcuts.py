"""The three read-only shortcuts coexist in the same active conversation."""
import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import ConversationLinkScreen, MnerysTui
from mnerys_cli.tui.chat import ChatInput, ChatScreen, SavedHistoryScreen


class _ActiveConversation(MnerysTui):
    async def on_mount(self):
        await self.push_screen(ChatScreen(self.client, "selected"))


@pytest.mark.asyncio
async def test_saved_workspace_shortcuts_do_not_change_the_active_draft():
    calls = []

    def handle(request):
        path = request.url.path
        calls.append((request.method, path))
        if path == "/api/v1/sessions/selected":
            return httpx.Response(200, json={
                "session": {"id": "selected", "archived": False},
                "history": [{"role": "assistant", "content": "saved reply", "metadata": {}}],
                "offset": 0, "limit": 200, "total": 1,
                "has_more_before": False, "has_more_after": False,
            })
        if path == "/api/v1/sessions/selected/settings":
            return httpx.Response(200, json={
                "id": "selected", "name": "", "revision": 1, "model": None,
                "endpoint_id": None, "mode": "chat", "archived": False,
            })
        if path == "/api/v1/workflows/notifications":
            return httpx.Response(200, json={"notifications": [], "has_more": False})
        return httpx.Response(404, json={})

    endpoint = "https://gateway.test"
    async with AsyncGatewayClient(
        endpoint, None, transport=httpx.MockTransport(handle),
    ) as client:
        app = _ActiveConversation(client, endpoint)
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            chat = app.screen
            assert isinstance(chat, ChatScreen)
            composer = chat.query_one(ChatInput)
            composer.load_text("unsent draft")

            await pilot.press("f7")
            await app.workers.wait_for_complete()
            assert app.screen is not chat
            assert ("GET", "/api/v1/workflows/notifications") in calls
            await pilot.press("escape")
            assert app.screen is chat

            await pilot.press("f8")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, ConversationLinkScreen)
            assert app.screen.url == endpoint + "/#conversation=selected"
            await pilot.press("escape")
            assert app.screen is chat

            await pilot.press("f9")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, SavedHistoryScreen)
            await pilot.press("escape")
            assert app.screen is chat
            assert composer.text == "unsent draft"

    assert all(method == "GET" for method, _ in calls)
