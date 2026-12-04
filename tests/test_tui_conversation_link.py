"""F8 resolves the active conversation with the same API as sessions link."""

import asyncio
import shlex
from types import SimpleNamespace

import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.errors import UsageError
from mnerys_cli.tui.app import ConversationLinkScreen, MnerysTui
from mnerys_cli.tui.chat import ChatScreen
from mnerys_cli.tui import conversation_link
from mnerys_cli.tui.conversation_link import confirmed_conversation_url, conversation_export_command


class LinkApp(MnerysTui):
    async def on_mount(self):
        await self.push_screen(ChatScreen(self.client, "selected"))


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["exact", "different", "forbidden", "stale"])
async def test_f8_confirms_owner_and_identity_before_display(reply, monkeypatch):
    monkeypatch.setattr(conversation_link, "sys", SimpleNamespace(platform="linux"))
    requested = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def handler(request):
        path = request.url.path
        if path == "/workspace/api/v1/sessions/selected/settings":
            requests.append((request.method, request.headers.get("Authorization")))
            requested.set()
            await release.wait()
            if reply == "forbidden":
                return httpx.Response(403, json={"error": "private failure detail"})
            return httpx.Response(200, json={
                "id": "different" if reply == "different" else "selected",
                "name": "", "revision": 1, "model": None, "endpoint_id": None,
                "mode": "chat", "archived": False,
            })
        if path.startswith("/workspace/api/v1/sessions/"):
            return httpx.Response(200, json={"session": {"id": path.rsplit("/", 1)[-1]}, "history": []})
        return httpx.Response(404, json={})

    endpoint = "https://gateway.test/workspace/"
    async with AsyncGatewayClient(endpoint, "fixture", transport=httpx.MockTransport(handler)) as client:
        app = LinkApp(client, endpoint, profile="team profile")
        async with app.run_test() as pilot:
            await pilot.press("f8")
            try:
                await asyncio.wait_for(requested.wait(), timeout=2)
                if reply == "stale":
                    app.pop_screen()
                    # Same ID intentionally: screen identity still changed.
                    await app.push_screen(ChatScreen(client, "selected"))
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert requests == [("GET", "Bearer fixture")]
            if reply == "exact":
                assert isinstance(app.screen, ConversationLinkScreen)
                assert app.screen.url == "https://gateway.test/workspace/#conversation=selected"
                assert str(app.screen.query_one("#conversation-web-url").render()) == app.screen.url
                command = app.screen.query_one("#conversation-export-command")
                assert str(command.render()) == "mnerys sessions export selected --profile 'team profile'"
                await pilot.press("escape")
            assert isinstance(app.screen, ChatScreen)


@pytest.mark.asyncio
@pytest.mark.parametrize(("endpoint", "session_id"), [
    ("https://gateway.test", "not/exact"),
    ("https://gateway.test", "-invalid"),
    ("https://account:private@gateway.test", "selected"),
    ("https://gateway.test?credential=private", "selected"),
])
async def test_invalid_link_does_not_make_an_authenticated_request(endpoint, session_id):
    def fail_if_requested(_request):
        pytest.fail("invalid direct link must not make any HTTP request")

    async with AsyncGatewayClient(endpoint, None, transport=httpx.MockTransport(fail_if_requested)) as client:
        with pytest.raises(UsageError) as exc:
            await confirmed_conversation_url(client, session_id)
        assert "private" not in str(exc.value)


@pytest.mark.parametrize("profile", [None, "plain", "team profile", "-not-an-option", "x'; echo nope"])
def test_rendered_export_command_round_trips_through_cli_parser(profile, monkeypatch):
    from mnerys_cli.cli import build_parser

    monkeypatch.setattr(conversation_link, "sys", SimpleNamespace(platform="linux"))
    command = conversation_export_command("exact-ID_123", profile)
    args = build_parser().parse_args(shlex.split(command)[1:])
    assert (args.view, args.session_id, args.profile) == ("export", "exact-ID_123", profile)


def test_export_command_handles_powershell_and_refuses_control_characters(monkeypatch):
    monkeypatch.setattr(conversation_link, "sys", SimpleNamespace(platform="win32"))
    assert conversation_export_command("id", "team's profile") == (
        "mnerys sessions export id --profile 'team''s profile'"
    )
    assert conversation_export_command("id", "unsafe\nprofile") is None


@pytest.mark.parametrize(("explicit", "environment", "expected"), [
    (None, None, "active"),
    ("other", None, "other"),
    ("other", "https://override.test", None),
])
def test_tui_launcher_passes_the_profile_used_for_connection(explicit, environment, expected, monkeypatch):
    from mnerys_cli import cli, tui

    monkeypatch.delenv("MNERYS_ENDPOINT", raising=False)
    monkeypatch.setenv("MNERYS_TOKEN", "fixture")
    profiles = {
        "active": "active",
        "profiles": {
            "active": {"endpoint": "https://active.test"},
            "other": {"endpoint": "https://other.test"},
        },
    }
    if environment:
        monkeypatch.setenv("MNERYS_ENDPOINT", environment)
    monkeypatch.setattr(cli, "load_profiles", lambda: profiles)

    def check_tui(endpoint, token, *, profile):
        assert endpoint == (environment or f"https://{expected}.test")
        assert token == "fixture"
        assert profile == expected
        return 0

    monkeypatch.setattr(tui, "run_tui", check_tui)
    assert cli._launch_tui(SimpleNamespace(profile=explicit)) == 0
