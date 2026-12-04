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
from textual.widgets import ListView, Select
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput, ChatScreen
import mnerys_cli

assert Path(mnerys_cli.__file__).is_relative_to(Path(sys.prefix))


async def wait_until(predicate, phase):
    try:
        async with asyncio.timeout(6):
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
            await pilot.press("ctrl+f", "tab", "space", "shift+tab", "s", "a", "v", "e", "d", "enter")
            await wait_until(lambda: one_search_result(app.screen), "single archived search result")
            await pilot.press("down", "enter")
            await wait_until(lambda: (
                isinstance(app.screen, ChatScreen) and app.screen.session_id == "session-1"
                and any(widget.disabled for widget in app.screen.query(ChatInput))
            ), "read-only archived conversation")
            assert app.screen.query_one(ChatInput).disabled
            assert (await client.session_detail("session-1"))["session"]["archived"] is True
            await pilot.press("escape")
            await wait_until(lambda: app.screen is original and focused_chat(original), "returned composer focus")
            assert original.query_one(ChatInput).has_focus


asyncio.run(main())
"""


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
    env = {
        **os.environ, **_profile_env(tmp_path), "MNERYS_ENDPOINT": live_env["endpoint"],
        "MNERYS_TOKEN": "test-token",
    }
    env.pop("PYTHONPATH", None)
    result = subprocess.run([str(python), "-I", "-c", _PACKAGED_PILOT],
                            cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(_cli(live_env, "reasoning", "--json").stdout)["effort"] == "low"

    with httpx.Client(base_url=live_env["endpoint"], trust_env=False, timeout=5,
                      cookies={"odysseus_session": "owner-cookie"}) as web:
        assert web.get("/api/v1/sessions/session-1").json() == before
