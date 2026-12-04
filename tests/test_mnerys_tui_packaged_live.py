"""Drive the TUI from a built wheel outside the checkout on a TCP Gateway."""

import json
import os
import shutil
import subprocess
import sys

import httpx

from tests.test_mnerys_cli_live_gateway import _cli, _profile_env, live_env


_PACKAGED_PILOT = """
import asyncio
import os
from pathlib import Path
import sys

import httpx
from textual.widgets import ListView, OptionList, Select
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import ConversationLinkScreen, MnerysTui
from mnerys_cli.tui.chat import ChatInput, ChatScreen, SavedHistoryScreen
from mnerys_cli.tui.widgets import UserMessage
import mnerys_cli

assert Path(mnerys_cli.__file__).is_relative_to(Path(sys.prefix))


async def wait_until(predicate, phase, seconds=6):
    try:
        async with asyncio.timeout(seconds):
            while not predicate():
                await asyncio.sleep(0.02)
    except TimeoutError:
        raise AssertionError("Packaged TUI did not reach " + phase) from None


def focused_chat(screen):
    return isinstance(screen, ChatScreen) and any(widget.has_focus for widget in screen.query(ChatInput))


def one_search_result(screen):
    return any(len(view) == 1 for view in screen.query(ListView))


async def main():
    async with AsyncGatewayClient(os.environ["MNERYS_ENDPOINT"], os.environ["MNERYS_TOKEN"]) as client:
        tui_requests = []

        async def observe_request(request):
            tui_requests.append((request.method, request.url.path))

        client._client.event_hooks["request"].append(observe_request)
        app = MnerysTui(client, os.environ["MNERYS_ENDPOINT"])
        async with app.run_test(size=(84, 24)) as pilot:
            await wait_until(lambda: focused_chat(app.screen), "focused conversation composer")
            original = app.screen
            assert original.session_id == "image-session"
            selector = original.query_one("#reasoning-choice", Select)
            await wait_until(lambda: selector.value == "high", "saved account reasoning")
            async with httpx.AsyncClient(base_url=os.environ["MNERYS_ENDPOINT"], trust_env=False,
                                         cookies={"odysseus_session": "owner-cookie"}) as web:
                saved = await web.put("/api/v1/reasoning", json={"effort": "low"})
                assert saved.status_code == 200 and saved.json()["effort"] == "low"
            await pilot.press("ctrl+r")
            await wait_until(lambda: selector.value == "low" and not selector.disabled, "reasoning changed in Web")
            composer = original.query_one(ChatInput)
            composer.load_text("unsent packaged draft")
            await pilot.press("ctrl+s")
            await wait_until(
                lambda: any(row.id == "session-image-session"
                            for view in app.screen.query("#session-list") for row in view.children),
                "exact current conversation in the session picker",
            )
            sessions = app.screen.query_one("#session-list", ListView)
            assert len(sessions) == 1
            await pilot.press("down", "enter")
            await wait_until(lambda: app.screen is original and focused_chat(original), "current conversation reopened")
            assert composer.text == "unsent packaged draft"
            await pilot.press("f4")
            await wait_until(
                lambda: any("No active workflows." in str(widget.render())
                            for widget in app.screen.query("#workflow-list-notice")),
                "read-only active workflow filter",
            )
            await pilot.press("p")
            await wait_until(
                lambda: any("Showing 1 paused workflow." in str(widget.render())
                            for widget in app.screen.query("#workflow-list-notice")),
                "exact paused workflow owned by the signed-in account",
            )
            workflow_screen = app.screen
            workflows = workflow_screen.query_one("#workflow-list-body", OptionList)
            assert workflows.option_count == 1
            assert str(workflows.get_option_at_index(0).prompt) == "Example reminder · reminder"
            await pilot.press("enter")
            await wait_until(
                lambda: any("fixture-run · success" in str(widget.render())
                            for widget in app.screen.query("#workflow-runs-rows")),
                "exact read-only history from the real Gateway",
            )
            await pilot.press("escape")
            await wait_until(lambda: app.screen is workflow_screen and workflows.has_focus, "workflow list")
            await pilot.press("escape")
            await wait_until(lambda: app.screen is original and focused_chat(original), "composer after workflows")
            assert composer.text == "unsent packaged draft"
            await pilot.press("f8")
            await wait_until(lambda: isinstance(app.screen, ConversationLinkScreen), "confirmed conversation link")
            assert app.screen.url == os.environ["MNERYS_EXPECTED_LINK"]
            assert str(app.screen.query_one("#conversation-web-url").render()) == app.screen.url
            await pilot.press("escape")
            await wait_until(lambda: app.screen is original and focused_chat(original), "composer after link")
            assert composer.text == "unsent packaged draft"
            await pilot.press("f6")
            await wait_until(lambda: one_search_result(app.screen), "saved turn for the current conversation")
            await pilot.press("enter")
            await wait_until(
                lambda: any(
                    os.environ["MNERYS_EXPECTED_REPLY"] in str(widget.render())
                    for widget in app.screen.query("#saved-turn-text")
                ),
                "exact saved assistant reply from the Gateway",
            )
            assert os.environ["MNERYS_EXPECTED_TURN"] in str(app.screen.query_one("#saved-turn-notice").render())
            await pilot.press("escape")
            await wait_until(lambda: app.screen is original and focused_chat(original), "composer after saved turn")
            async with httpx.AsyncClient(base_url=os.environ["MNERYS_ENDPOINT"], trust_env=False,
                                         cookies={"odysseus_session": "owner-cookie"}) as web:
                created = await web.post("/api/v1/turns", json={
                    "session_id": "image-session", "message": "watch-visible-preview",
                })
                assert created.status_code == 201
                watched = created.json()["turn_id"]
                await pilot.press("f6")
                await wait_until(
                    lambda: any(len(view) == 2 for view in app.screen.query(ListView)),
                    "two saved turns for the current conversation",
                )
                await pilot.press("p")
                await wait_until(
                    lambda: any(
                        f"{watched} · running · watching" in str(widget.render())
                        for widget in app.screen.query("#saved-turn-notice")
                    ),
                    "watch follows the exact running Web turn",
                )
                await wait_until(
                    lambda: any(
                        "First <i>preview</i>" in str(widget.render())
                        for widget in app.screen.query("#saved-turn-preview")
                    ),
                    "released preview remains literal and separate from the saved reply",
                )
                assert "First <i>preview</i>" not in str(app.screen.query_one("#saved-turn-text").render())
                assert "private tool-shaped metadata" not in str(app.screen.query_one("#saved-turn-preview").render())
                await wait_until(
                    lambda: "Canonical final <em>literal</em>." in str(app.screen.query_one("#saved-turn-text").render()),
                    "watch displays the confirmed saved reply", seconds=12,
                )
                assert not app.screen.query_one("#saved-turn-preview").display
                turns = app.screen.query_one("#saved-turn-list", ListView)
                assert f"{watched} · completed" in str(turns.highlighted_child.query_one("Label").render())
                await pilot.press("down", "tab")
                assert app.screen.query_one("#saved-turn-body").has_focus
                start_recheck = len(tui_requests)
                await pilot.press("r")
                await wait_until(
                    lambda: len(tui_requests) > start_recheck and
                    f"{watched} · completed · read-only" in str(app.screen.query_one("#saved-turn-notice").render()),
                    "read-only recheck of displayed turn, not newly highlighted turn",
                )
                assert tui_requests[start_recheck:] == [("GET", f"/api/v1/turns/{watched}/saved-view")]
                same_turn = (await web.get(f"/api/v1/turns/{watched}/saved-view")).json()
                assert same_turn == {
                    "turn_id": watched, "status": "completed", "text": "Canonical final <em>literal</em>.",
                }
                await pilot.press("escape")
                await wait_until(lambda: app.screen is original and focused_chat(original), "composer after watch")
            await pilot.press("ctrl+f", "tab", "space", "shift+tab", "s", "a", "v", "e", "d", "enter")
            await wait_until(lambda: one_search_result(app.screen), "single archived search result")
            await pilot.press("down", "enter")
            await wait_until(lambda: (
                isinstance(app.screen, ChatScreen) and app.screen.session_id == "session-1"
                and any(widget.disabled for widget in app.screen.query(ChatInput))
            ), "read-only archived conversation")
            archived = app.screen
            assert archived.query_one(ChatInput).disabled
            assert (await client.session_detail("session-1"))["session"]["archived"] is True
            await pilot.press("f9")
            await wait_until(
                lambda: isinstance(app.screen, SavedHistoryScreen)
                and str(app.screen.query_one("#history-status").render()) == "History records 1–1 of 1."
                and any(
                    str(widget.render()) == os.environ["MNERYS_EXPECTED_HISTORY"]
                    for widget in app.screen.query_one("#history-page").query(UserMessage)
                ),
                "read-only history containing the same saved message as Web and CLI",
            )
            assert app.screen.session_id == "session-1"
            await pilot.press("escape")
            await wait_until(lambda: app.screen is archived, "archived preview after history")
            assert archived.query_one(ChatInput).disabled
            await pilot.press("escape")
            await wait_until(lambda: app.screen is original and focused_chat(original), "returned composer focus")
            assert original.query_one(ChatInput).has_focus
            assert composer.text == "unsent packaged draft"


asyncio.run(main())
"""


def install_tui_wheel(live_env, tmp_path):
    wheel = next((live_env["root"] / "dist").glob("*.whl"))
    uv = shutil.which("uv")
    assert uv is not None  # the live_env fixture has already required it
    venv = tmp_path / "tui-venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], cwd=tmp_path, check=True, timeout=60)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    install = subprocess.run(
        [uv, "pip", "install", "--python", str(python), str(wheel) + "[tui]"],
        cwd=tmp_path, text=True, capture_output=True, timeout=120,
    )
    assert install.returncode == 0, install.stdout + install.stderr
    return python


def test_installed_tui_extra_reopens_the_same_archived_cli_and_web_history(live_env, tmp_path):
    # Archive only the isolated TCP fixture. Both CLI and HTTP read the same
    # saved message before the TUI opens it without a send or restore action.
    assert json.loads(_cli(live_env, "sessions", "archive", "session-1", "--json").stdout)["archived"] is True
    assert json.loads(_cli(live_env, "reasoning", "high", "--json").stdout)["effort"] == "high"
    terminal = json.loads(_cli(live_env, "sessions", "search", "saved", "--archived", "--json").stdout)
    with httpx.Client(base_url=live_env["endpoint"], trust_env=False, timeout=5,
                      cookies={"odysseus_session": "owner-cookie"}) as web:
        response = web.post("/api/v1/sessions/search", json={"q": "saved", "archived": True})
        assert response.status_code == 200
        assert response.json() == terminal
        before = web.get("/api/v1/sessions/session-1").json()
    assert [item["message_id"] for item in terminal["results"]] == ["saved-message"]
    terminal_history = json.loads(_cli(live_env, "sessions", "show", "session-1", "--json").stdout)
    assert terminal_history["history"] == [
        {"role": row["role"], "content": row["content"]} for row in before["history"]
    ]
    assert len(before["history"]) == 1
    expected_link = json.loads(_cli(live_env, "sessions", "link", "image-session", "--json").stdout)["url"]
    assert expected_link == live_env["endpoint"] + "/#conversation=image-session"

    # A signed-in Web client creates a turn in the same conversation the TUI
    # will open. Read the exact final from both API entry points before review.
    with httpx.Client(base_url=live_env["endpoint"], trust_env=False, timeout=5,
                      cookies={"odysseus_session": "owner-cookie"}) as web:
        created = web.post("/api/v1/turns", json={"session_id": "image-session", "message": "read this later"})
        assert created.status_code == 201
        turn_id = created.json()["turn_id"]
        saved_turn = json.loads(_cli(live_env, "turns", "watch", turn_id, "--wait", "8", "--json").stdout)
        assert saved_turn["status"] == "completed" and saved_turn["text"] == "Olá, CLI!"
        assert saved_turn.pop("timed_out") is False
        assert web.get(f"/api/v1/turns/{turn_id}/saved-view").json() == saved_turn

    python = install_tui_wheel(live_env, tmp_path)
    env = {
        **os.environ, **_profile_env(tmp_path), "MNERYS_ENDPOINT": live_env["endpoint"],
        "MNERYS_TOKEN": "test-token",
        "MNERYS_EXPECTED_REPLY": saved_turn["text"], "MNERYS_EXPECTED_TURN": turn_id,
        "MNERYS_EXPECTED_LINK": expected_link,
        "MNERYS_EXPECTED_HISTORY": before["history"][0]["content"],
    }
    env.pop("PYTHONPATH", None)
    result = subprocess.run([str(python), "-I", "-c", _PACKAGED_PILOT],
                            cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(_cli(live_env, "reasoning", "--json").stdout)["effort"] == "low"

    with httpx.Client(base_url=live_env["endpoint"], trust_env=False, timeout=5,
                      cookies={"odysseus_session": "owner-cookie"}) as web:
        assert web.get("/api/v1/sessions/session-1").json() == before
