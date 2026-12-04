"""M4.3 integration: the TUI streams real turns through the Gateway router.

The ChatScreen runs against the actual production Gateway v1 router mounted
in an isolated app with a real temporary SQLite database and the real
durable record store. The router's global seams (principal, model
registry, session factory) are patched scoped to the continuity suite only,
so this module never pollutes other tests: in-process router tests own
their global patches.
"""

import httpx
import pytest

from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.chat import ChatInput
from mnerys_cli.tui.widgets import AssistantMessage
from textual.widgets import Static

from tests.test_mnerys_tui_continuity import _Harness
from tests.remote_gateway.v1_app_router import build_v1_app


@pytest.fixture()
def v1_app(tmp_path, monkeypatch):
    return build_v1_app(monkeypatch, tmp_path, seed_session_id="web-1")


@pytest.fixture()
def fixture_client(v1_app) -> AsyncGatewayClient:
    return AsyncGatewayClient(
        "http://gateway.test", "tok",
        transport=httpx.ASGITransport(app=v1_app),
    )


async def _settle(pilot, needle: str, tries=60) -> str:
    texts = ""
    for _ in range(tries):
        await pilot.pause(0.05)
        parts: list[str] = []
        for screen in pilot.app.screen_stack:
            parts += [str(s.render()) for s in screen.query(Static)]
            parts += [b.current_text for b in screen.query(AssistantMessage)]
        texts = " | ".join(parts)
        if needle in texts:
            return texts
    raise AssertionError(f"'{needle}' never appeared: {texts}")


async def test_tui_streams_a_turn_through_the_real_router(fixture_client):
    app = _Harness(fixture_client, "web-1")
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause(0.2)
        app.screen.post_message(ChatInput.Submitted("2+2"))
        await _settle(pilot, "2+2")
        await _settle(pilot, "turn completed")


async def test_tui_cancel_reaches_the_real_router(fixture_client):
    app = _Harness(fixture_client, "web-1")
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause(0.2)
        app.screen.post_message(ChatInput.Submitted("wait-turn"))
        await _settle(pilot, "turn streaming")
        await pilot.press("escape")
        await _settle(pilot, "turn cancelled")


async def test_tui_model_picker_preserves_exact_route_and_refuses_an_old_selection(v1_app, fixture_client, monkeypatch):
    from core import database
    from core.database import ModelEndpoint, Session
    from src.gateway_model_catalog import list_gateway_models

    v1_app.state.model_discovery = lambda owner: list_gateway_models(database.SessionLocal, owner)
    monkeypatch.setattr("src.session_model_limits._fetch_provider_limits", lambda base, _key, _model: {
        "context_length": 65536 if ":9/" in base else 131072,
    })
    with database.SessionLocal.begin() as db:
        for endpoint_id, port in (("one", 9), ("two", 19)):
            db.add(ModelEndpoint(
                id=endpoint_id, owner="alice", name=endpoint_id, is_enabled=True,
                base_url=f"http://127.0.0.1:{port}/v1", endpoint_kind="api", pinned_models='["m1"]',
            ))
        db.get(Session, "web-1").endpoint_id = "one"

    other_session = await fixture_client.create_session(name="Other conversation")
    other_id = other_session["id"]
    other_before = await fixture_client.session_settings(other_id)
    app = _Harness(fixture_client, "web-1")

    async def picker(pilot):
        await pilot.press("c")
        await _settle(pilot, "Select the session model · ID: web-1")
        screen = app.screen
        assert {(route.model, route.endpoint_id) for route in screen.routes} == {("m1", "one"), ("m1", "two")}
        screen.list_view.index = next(i for i, route in enumerate(screen.routes) if route.endpoint_id == "two")
        return screen

    async with app.run_test(size=(110, 36)) as pilot:
        await _settle(pilot, "model m1 · route one · connection: unnamed · context 65,536 (provider)")
        await pilot.press("ctrl+s")
        await _settle(pilot, "enter open")
        await _settle(pilot, "Other conversation")
        sessions = app.screen
        for _ in range(2):
            await pilot.press("down")
            if sessions.list_view.highlighted_child.id == f"session-{other_id}":
                break
        assert sessions.list_view.highlighted_child.id == f"session-{other_id}"
        await pilot.press("c")
        assert app.screen is sessions
        await _settle(pilot, "Open the highlighted conversation before changing its model.")
        assert (await fixture_client.session_settings("web-1"))["revision"] == 0
        assert (await fixture_client.session_settings(other_id)) == other_before
        await pilot.press("v", "c")
        assert app.screen is sessions
        await _settle(pilot, "Return to active conversations to change a model.")
        await pilot.press("v")
        await _settle(pilot, "Other conversation")
        # Reopen the currently selected chat explicitly before changing settings.
        for _ in range(2):
            await pilot.press("down")
            if sessions.list_view.highlighted_child.id == "session-web-1":
                break
        assert sessions.list_view.highlighted_child.id == "session-web-1"
        model_screen = await picker(pilot)
        assert model_screen.revision == 0
        # A second client updates the same persisted settings after the picker loads.
        async with httpx.AsyncClient(
            base_url="http://gateway.test", headers={"Authorization": "Bearer tok"},
            transport=httpx.ASGITransport(app=v1_app), trust_env=False,
        ) as other:
            change = await other.patch("/api/v1/sessions/web-1", json={
                "name": "Edited from the other client", "expected_revision": 0,
            })
            assert change.status_code == 200 and change.json()["revision"] == 1
        await pilot.press("enter")
        await _settle(pilot, "Change not confirmed.")
        assert app.screen is model_screen
        unchanged = await fixture_client.session_settings("web-1")
        assert (unchanged["endpoint_id"], unchanged["revision"], unchanged["name"]) == (
            "one", 1, "Edited from the other client",
        )

        await pilot.press("escape")
        reopened = await picker(pilot)
        assert reopened.revision == 1
        await pilot.press("enter")
        for _ in range(30):
            if app.screen is not reopened:
                break
            await pilot.pause(0.05)
        assert app.screen is not reopened
        saved = await fixture_client.session_settings("web-1")
        assert (saved["model"], saved["endpoint_id"], saved["revision"]) == ("m1", "two", 2)
        await _settle(pilot, "model m1 · route two · connection: unnamed · context 131,072 (provider)")
        assert (await fixture_client.session_settings(other_id)) == other_before
