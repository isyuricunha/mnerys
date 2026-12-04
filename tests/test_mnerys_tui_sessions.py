"""M4.4 acceptance: session navigation and model selection in the TUI.

The SessionsScreen lists, creates and opens owner-scoped sessions; the
ModelScreen picks a model through the server-validated preference update.
Everything shown comes from the Gateway mock; nothing is fabricated.
"""

import json

import httpx
import pytest
from textual.app import App
from textual.widgets import Input, Static

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.chat import ChatInput, ChatScreen


def _ok(body, status=200):
    return httpx.Response(
        status, json=body, request=httpx.Request("GET", "http://gateway.test"),
    )


def _session_gateway() -> tuple[AsyncGatewayClient, dict]:
    state: dict = {"created": [], "patched": [], "details": [], "limits": [], "settings": []}

    def handler(request):
        path = request.url.path
        method = request.method
        if path == "/api/v1/sessions" and method == "GET":
            return _ok({"sessions": [
                {"id": "s1", "name": "Alpha", "model": "m1", "mode": "chat"},
                {"id": "s2", "name": "Beta", "model": "vendor/big", "mode": "chat"},
            ]})
        if path == "/api/v1/sessions" and method == "POST":
            body = json.loads(request.content)
            state["created"].append(body.get("name"))
            return _ok({"id": "s3", "session_id": state.get("created_session_id", "s3"),
                        "name": body["name"], "model": "vendor/new"}, 201)
        if path == "/api/v1/models":
            if state.get("catalog_unavailable"):
                return _ok({"detail": "private route error"}, 503)
            return _ok({"models": [
                {"id": "m1", "host": "a", "endpoint_id": "route-a"},
                {"id": "vendor/big", "host": "b", "endpoint_id": "route-b"},
                {"id": "vendor/new", "host": "same-host", "endpoint_id": "route-c"},
                *([] if state.get("route_disappeared") else [
                    {"id": "vendor/new", "host": "same-host", "endpoint_id": "route-d"},
                ]),
                {"id": "missing-endpoint"},
            ]})
        if path.startswith("/api/v1/sessions/s") and method == "PATCH":
            body = json.loads(request.content)
            state["patched"].append((path.rsplit("/", 1)[-1], body))
            session_id = path.rsplit("/", 1)[-1]
            if body["expected_revision"] != state.get("revision", 4):
                return _ok({"detail": "settings changed"}, 409)
            return _ok({"id": session_id, "name": "n", "model": body["model"],
                        "endpoint_id": body["endpoint_id"], "revision": body["expected_revision"] + 1})
        if path == "/api/v1/sessions/s1/settings" and method == "GET":
            state["settings"].append(path)
            model, endpoint = state.get("saved_route", ("m1", "route-a"))
            return _ok({"id": "s1", "model": model, "endpoint_id": endpoint,
                        "revision": state.get("revision", 4)})
        if path.startswith("/api/v1/sessions/s") and path.endswith("/limits") and method == "GET":
            session_id = path.split("/")[-2]
            state["limits"].append(session_id)
            return _ok({
                "session_id": session_id,
                "model": {"s1": "m1", "s2": "vendor/big", "s3": "vendor/new"}.get(session_id),
                "context_length": 32768 if session_id == "s2" else 8192,
                "max_output_tokens": 4096,
                "context_source": "provider",
                "max_output_source": "provider",
            })
        if path.startswith("/api/v1/sessions/s") and method == "GET":
            session_id = path.rsplit("/", 1)[-1]
            state["details"].append(session_id)
            models = {
                "s1": "m1", "s2": "vendor/big", "s3": "vendor/new",
            }
            return _ok({
                "session": {"id": session_id, "name": "n", "model": models.get(session_id, "m1"), "mode": "chat"},
                "history": [{"role": "user", "content": "olá"}],
                "total": 1, "offset": 0, "limit": 200,
                "has_more_before": False, "has_more_after": False,
            })
        return _ok({}, 404)

    return AsyncGatewayClient(
        "http://gateway.test", "tok", transport=httpx.MockTransport(handler),
    ), state


class _Harness(App[None]):
    def __init__(self, client):
        super().__init__()
        self.client = client

    def on_mount(self) -> None:
        self.push_screen(ChatScreen(self.client, "s1", session_name="Alpha"))


async def _settle(pilot, needle: str, tries=60) -> str:
    texts = ""
    for _ in range(tries):
        await pilot.pause(0.05)
        parts: list[str] = []
        for screen in pilot.app.screen_stack:
            parts += [str(s.render()) for s in screen.query(Static)]
        texts = " | ".join(parts)
        if needle in texts:
            return texts
    raise AssertionError(f"'{needle}' never appeared: {texts}")


async def test_sessions_screen_lists_owner_sessions():
    client, _state = _session_gateway()
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        await pilot.press("ctrl+s")
        await _settle(pilot, "enter open")
        await _settle(pilot, "Beta")
        await pilot.press("escape")
        await pilot.pause(0.1)


async def test_session_names_with_control_characters_render_inert():
    """Control characters in server session names never reach the widgets."""

    def handler(request):
        path = request.url.path
        if path == "/api/v1/sessions" and request.method == "GET":
            return _ok({"sessions": [
                {"id": "evil", "name": "Bad\x1b[31mRed", "model": "m\x1b[32m1", "mode": "chat"},
            ]})
        if path == "/api/v1/models":
            return _ok({"models": [{"id": "m1"}]})
        if path == "/api/v1/sessions/s1":
            return _ok({
                "session": {"id": "s1", "name": "Alpha", "model": "m1", "mode": "chat"},
                "history": [], "total": 0, "offset": 0, "limit": 200,
                "has_more_before": False, "has_more_after": False,
            })
        if path == "/api/v1/sessions/evil":
            return _ok({
                "session": {"id": "evil", "name": "Bad\x1b[31mRed", "model": "m1", "mode": "chat"},
                "history": [], "total": 0, "offset": 0, "limit": 200,
                "has_more_before": False, "has_more_after": False,
            })
        return _ok({}, 404)

    client = AsyncGatewayClient(
        "http://gateway.test", "tok", transport=httpx.MockTransport(handler),
    )
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        await pilot.press("ctrl+s")
        await _settle(pilot, "Bad")
        texts = " | ".join(
            str(s.render())
            for screen in app.screen_stack
            for s in screen.query(Static)
        )
        assert "\x1b" not in texts
        assert "Bad" in texts
        await pilot.press("enter")
        await _settle(pilot, "Bad")
        after = " | ".join(
            str(s.render())
            for screen in app.screen_stack
            for s in screen.query(Static)
        )
        assert "\x1b" not in after


async def test_create_failure_with_control_characters_renders_inert_in_the_placeholder():
    """A rejected create keeps its message visible but never raw controls."""

    def handler(request):
        path = request.url.path
        if path == "/api/v1/sessions" and request.method == "POST":
            return _ok({"detail": "bad\x1b]52;c;QUJDRA==\x1b\\name"}, 400)
        if path == "/api/v1/sessions" and request.method == "GET":
            return _ok({"sessions": [{"id": "s1", "name": "Alpha", "model": "m1", "mode": "chat"}]})
        if path == "/api/v1/sessions/s1":
            return _ok({
                "session": {"id": "s1", "name": "Alpha", "model": "m1", "mode": "chat"},
                "history": [], "total": 0, "offset": 0, "limit": 200,
                "has_more_before": False, "has_more_after": False,
            })
        return _ok({}, 404)

    client = AsyncGatewayClient(
        "http://gateway.test", "tok", transport=httpx.MockTransport(handler),
    )
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        await pilot.press("ctrl+s")
        await _settle(pilot, "enter open")
        await pilot.press("n")
        await pilot.press("N", "a", "m", "e")
        await pilot.press("enter")
        input_box = app.screen.query_one("#new-session-input", Input)
        for _ in range(40):
            await pilot.pause(0.05)
            if "create failed" in input_box.placeholder:
                break
        # The rejection stays visible and readable, with zero control bytes.
        assert "create failed: Gateway error 400:" in input_box.placeholder
        assert "\x1b" not in input_box.placeholder
        assert "bad" in input_box.placeholder and "name" in input_box.placeholder


async def test_open_switches_to_the_selected_session():
    client, state = _session_gateway()
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        await pilot.press("ctrl+s")
        await _settle(pilot, "enter open")
        await _settle(pilot, "Beta")
        sessions_screen = next(
            s for s in app.screen_stack if type(s).__name__ == "SessionsScreen"
        )
        sessions_screen.list_view.index = 1
        await pilot.press("enter")
        await _settle(pilot, "model vendor/big")
        await _settle(pilot, "context 32,768 (provider)")
        assert state["details"][-1] == "s2"
        assert state["limits"][-1] == "s2"
        chat = next(
            s for s in pilot.app.screen_stack
            if isinstance(s, ChatScreen)
        )
        assert chat.session_id == "s2"


async def test_create_session_goes_through_the_gateway():
    client, state = _session_gateway()
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        await pilot.press("ctrl+s")
        await _settle(pilot, "enter open")
        await pilot.press("n")
        await pilot.pause(0.2)
        # The new-session input has focus: type a name and confirm.
        for key in ("N", "o", "v", "o"):
            await pilot.press(key)
        await pilot.press("enter")
        await _settle(pilot, "vendor/new")
        assert "Novo" in state["created"]


async def test_uncertain_manual_create_keeps_the_current_conversation_and_blocks_repeat():
    client, state = _session_gateway()
    state["created_session_id"] = "different"
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        chat = app.screen
        composer = chat.query_one(ChatInput)
        composer.load_text("Unsent draft")
        await pilot.press("ctrl+s", "n")
        picker = app.screen
        name = picker.query_one("#new-session-input", Input)
        name.value = "New conversation"
        await pilot.press("enter")
        await _settle(pilot, "Creation was not confirmed")
        assert app.screen is picker and name.value == "New conversation"
        await pilot.press("enter")
        await _settle(pilot, "Close and reopen the session list")
        assert state["created"] == ["New conversation"]
        assert "s3" not in state["details"]
        await pilot.press("escape")
        assert app.screen is chat and composer.text == "Unsent draft"


async def test_model_change_is_server_validated_and_updates_the_header():
    client, state = _session_gateway()
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        await pilot.press("ctrl+s")
        await _settle(pilot, "enter open")
        await pilot.press("c")
        await _settle(pilot, "Select the session model")
        model_screen = next(
            s for s in app.screen_stack if type(s).__name__ == "ModelScreen"
        )
        await _settle(pilot, "route-d")
        assert "route-c" in await _settle(pilot, "route-d")
        assert len(model_screen.list_view.children) == 4
        model_screen.list_view.index = 3
        await pilot.press("enter")
        await _settle(pilot, "model vendor/new")
        assert state["patched"][-1] == ("s1", {
            "model": "vendor/new", "endpoint_id": "route-d", "expected_revision": 4,
        })

async def test_model_picker_highlights_exact_saved_route_and_never_guesses_a_replacement():
    client, state = _session_gateway()
    state["saved_route"] = ("vendor/new", "route-d")
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        draft = app.screen.query_one(ChatInput)
        draft.text = "keep this draft"
        await pilot.press("ctrl+s", "c")
        await _settle(pilot, "route-d")
        picker = app.screen
        assert picker.list_view.highlighted_child.id == "model-3"
        await pilot.press("enter")
        await _settle(pilot, "Already saved")
        assert not state["patched"]

        # The saved endpoint is no longer in this account's visible catalog.
        # A route with the same name is not the saved route.
        state.update(route_disappeared=True, revision=5)
        await pilot.press("r")
        await _settle(pilot, "No saved route is in the current list")
        assert picker.list_view.highlighted_child is None
        await pilot.press("enter")
        assert not state["patched"]
        await pilot.press("down", "down", "down", "enter")
        await _settle(pilot, "model vendor/new")
        assert state["patched"] == [("s1", {
            "model": "vendor/new", "endpoint_id": "route-c", "expected_revision": 5,
        })]
        await pilot.press("escape")
        await pilot.pause()
        assert draft.text == "keep this draft" and draft.has_focus


async def test_failed_model_selection_requires_refresh_then_explicit_new_choice():
    client, state = _session_gateway()
    app = _Harness(client)
    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1")
        draft = app.screen.query_one(ChatInput)
        draft.text = "keep this draft"
        await pilot.press("ctrl+s", "c")
        await _settle(pilot, "route-d")
        picker = app.screen
        picker.list_view.index = 3
        state.update(revision=5, route_disappeared=True)
        await pilot.press("enter")
        await _settle(pilot, "Change not confirmed")
        assert picker.list_view.disabled
        assert len(state["patched"]) == 1
        await pilot.press("enter")
        assert len(state["patched"]) == 1

        state["catalog_unavailable"] = True
        await pilot.press("r")
        rendered = await _settle(pilot, "Could not confirm the current routes")
        assert "private route error" not in rendered
        assert picker.list_view.disabled and not picker.list_view.children
        assert len(state["patched"]) == 1

        state["catalog_unavailable"] = False
        await pilot.press("r")
        await _settle(pilot, "Routes refreshed")
        assert picker.list_view.has_focus and not picker.list_view.disabled
        assert len(picker.list_view.children) == 3
        assert len(state["patched"]) == 1
        assert state["settings"] == ["/api/v1/sessions/s1/settings"] * 2
        await pilot.press("down", "down", "down", "enter")
        await _settle(pilot, "model vendor/new")
        assert state["patched"][-1] == ("s1", {
            "model": "vendor/new", "endpoint_id": "route-c", "expected_revision": 5,
        })
        assert len(state["patched"]) == 2
        await pilot.press("escape")
        await pilot.pause()
        assert draft.text == "keep this draft" and draft.has_focus


async def test_late_limits_for_same_model_on_old_route_are_discarded():
    import asyncio
    from types import SimpleNamespace

    old_started, old_finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch_limits(_session):
        nonlocal calls
        calls += 1
        if calls == 1:
            old_started.set()
            await old_finish.wait()
            return {"session_id": "s1", "model": "same-model", "endpoint_id": "old-route",
                    "revision": 1, "context_length": 100}
        return {"session_id": "s1", "model": "same-model", "endpoint_id": "new-route",
                "revision": 2, "context_length": 200}

    screen = ChatScreen(SimpleNamespace(model_limits=fetch_limits), "s1")
    screen._update_header = lambda: None
    screen.session_model, screen.session_endpoint_id, screen.session_revision = "same-model", "old-route", 1
    old = asyncio.create_task(screen._refresh_model_limits())
    try:
        await asyncio.wait_for(old_started.wait(), timeout=1)
        screen.session_endpoint_id, screen.session_revision = "new-route", 2
        await screen._refresh_model_limits()
    finally:
        old_finish.set()
        await asyncio.wait_for(old, timeout=1)
    assert screen.model_limits["context_length"] == 200


@pytest.mark.parametrize("endpoint,revision", [("different-route", 9), ("same-route", 8)])
async def test_limits_for_unreviewed_saved_route_not_displayed(endpoint, revision):
    from types import SimpleNamespace

    async def fetch_limits(_id):
        return {"session_id": "s1", "model": "same-model", "endpoint_id": endpoint,
                "revision": revision, "context_length": 200}

    screen = ChatScreen(SimpleNamespace(model_limits=fetch_limits), "s1")
    screen._update_header = lambda: None
    screen.session_model, screen.session_endpoint_id, screen.session_revision = "same-model", "same-route", 9
    await screen._refresh_model_limits()
    assert screen.model_limits is None


async def test_session_picker_disambiguates_duplicate_titles_without_renaming(monkeypatch):
    from textual.widgets import Label

    client, _state = _session_gateway()

    async def listed_sessions(*, archived=False):
        return [
            {"id": "s1", "name": "Alpha"},
            {"id": "s2", "name": "Same title", "model": "vendor/big"},
            {"id": "s3", "name": "Same title", "model": "vendor/big"},
        ]

    monkeypatch.setattr(client, "sessions", listed_sessions)
    async with client:
        async with _Harness(client).run_test(size=(110, 36)) as pilot:
            await _settle(pilot, "model m1")
            await pilot.press("ctrl+s")
            await _settle(pilot, "Same title")
            picker = pilot.app.screen
            assert "(ID: s2)" in str(picker.query_one("#session-s2 Label", Label).render())
            assert "(ID: s3)" in str(picker.query_one("#session-s3 Label", Label).render())
            assert "(ID: s1)" not in str(picker.query_one("#session-s1 Label", Label).render())
            picker.list_view.index = 2
            await pilot.press("enter")
            await _settle(pilot, "model vendor/new")
            assert pilot.app.screen.session_id == "s3"
