"""Desktop and mobile private-profile UI against the real Gateway API."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import pytest
import uvicorn

from routes import gateway_api
from src.agent_profiles import AgentProfileStore
from src.gateway_admission import Principal
from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import live_env


ROOT = Path(__file__).resolve().parents[1]


def test_private_profiles_are_editable_against_the_gateway(tmp_path, monkeypatch):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda _req: Principal("alice", "browser"))
    store = AgentProfileStore(tmp_path)
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    asset = (ROOT / "static/index.html").read_text()
    dialog = asset.split('<dialog id="agent-profiles-dialog"', 1)[1].split("</dialog>", 1)[0]

    @app.post("/fixture/edit/{profile_id}")
    def edit_from_another_client(profile_id: str):
        row = store.get("alice", profile_id)
        assert row is not None
        store.put("alice", profile_id, "Edited from another window", row["documents"], expected_revision=row["revision"])
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="en">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="stylesheet" href="/static/css/03-agent-chat.css">
        <body style="--fg:#eee;--bg:#151515;--border:#777">
        <button id="overflow-plus-btn">More tools</button>
        <button id="overflow-agent-profiles-btn">Private profiles</button>
        <dialog id="agent-profiles-dialog" """ + dialog + """</dialog>
        <script type="module">
          import {initAgentProfiles, appendAgentProfileSelection} from '/static/js/agentProfiles.js';
          initAgentProfiles('', () => 'chat-one', document.getElementById('overflow-plus-btn'));
          window.makeTurn = (id, options) => {
            const fd = new FormData();
            appendAgentProfileSelection(fd, id, options);
            return Object.fromEntries(fd);
          };
        </script></body></html>"""

    address = socket.socket()
    address.bind(("127.0.0.1", 0))
    address.listen()
    port = address.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [address]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        env = dict(os.environ, MNERYS_PRIVATE_PROFILE_BROWSER_ORIGIN=f"http://127.0.0.1:{port}")
        result = subprocess.run(
            [node, "--test", "tests/agentProfilesDialog.test.mjs"], cwd=ROOT,
            env=env, text=True, capture_output=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        address.close()


_NATIVE_SELECTION_BROWSER = r"""
import assert from 'node:assert/strict';
import { chromium, devices } from 'playwright';
const {endpoint, account} = JSON.parse(process.env.MNERYS_PROFILE_SELECTION_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
const headers = {Origin: endpoint, 'Sec-Fetch-Site': 'same-origin'};
const profile = uid => endpoint + '/api/v1/agent-profiles/' + uid;
try {
  for (const [device, options] of [['desktop', {viewport: {width: 1280, height: 900}}],
                                   ['phone', devices['Pixel 7']]]) {
    const context = await browser.newContext({...options, serviceWorkers: 'block'});
    try {
      await context.route('**/*', route => new URL(route.request().url()).origin === endpoint
        ? route.continue() : route.abort());
      assert.equal((await context.request.post(endpoint + '/api/auth/login', {headers, data: account})).status(), 200);
      const first = 'edit-' + device, missing = 'removed-' + device, next = 'switch-' + device;
      const create = async (id, name) => {
        const response = await context.request.put(profile(id), {
          headers, data: {name, documents: {'SOUL.md': 'Saved source for ' + name}},
        });
        assert.equal(response.status(), 200);
        return response.json();
      };
      const current = await create(first, 'Current ' + device);
      const obsolete = await create(missing, 'Obsolete ' + device);
      const replacement = await create(next, 'Replacement ' + device);
      const page = await context.newPage();
      page.setDefaultTimeout(6000);
      const editorWrites = [];
      page.on('request', request => {
        if (new URL(request.url()).pathname.startsWith('/api/v1/agent-profiles/')
            && request.method() !== 'GET') editorWrites.push(request.method());
      });
      await page.goto(endpoint + '/', {waitUntil: 'domcontentloaded'});
      await page.locator('#overflow-plus-btn').click();
      await page.getByRole('button', {name: 'Private profiles', exact: true}).click();
      const modal = page.getByRole('dialog', {name: 'Private profiles'});
      const select = modal.getByLabel('Edit a saved profile');
      const status = modal.locator('#agent-profiles-status');
      const name = modal.getByLabel('Name', {exact: true});
      const id = modal.getByLabel('Profile ID', {exact: true});
      const draft = modal.getByLabel('Document text');
      await select.selectOption(first);
      await id.waitFor();
      assert.equal(await id.inputValue(), first);
      await draft.fill('Unsaved document for ' + device);

      // Remove the still-listed option using the real API in another request.
      const removed = await context.request.delete(profile(missing) + '?expected_revision=' + obsolete.revision,
        {headers});
      assert.equal(removed.status(), 204);
      const rejected = page.waitForResponse(response => response.url() === profile(missing)
        && response.request().method() === 'GET');
      page.once('dialog', dialog => dialog.accept());
      await select.selectOption(missing);
      assert.equal((await rejected).status(), 404);
      await status.getByText('This item no longer exists. Refresh before trying again.').waitFor();
      assert.equal(await id.inputValue(), first);
      assert.equal(await name.inputValue(), current.name);
      assert.equal(await draft.inputValue(), 'Unsaved document for ' + device);
      assert.equal(await select.inputValue(), first,
        'the edit picker and retained draft must refer to the same profile after a rejected read');

      page.once('dialog', dialog => dialog.accept());
      await select.selectOption(next);
      await page.waitForFunction(value => document.getElementById('agent-profile-id').value === value, next);
      assert.equal(await select.inputValue(), next);
      assert.equal(await name.inputValue(), replacement.name);
      assert.deepEqual(editorWrites, [], 'selecting profiles must never write');
      const unchanged = await context.request.get(profile(first), {headers});
      assert.equal(unchanged.status(), 200);
      assert.deepEqual(await unchanged.json(), current);
    } finally {
      await context.close();
    }
  }
} finally {
  await browser.close();
}
"""


def test_native_profile_picker_preserves_draft_identity_on_missing_profile(live_env, tmp_path):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    account = {"username": "native-profile-owner", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (http, _cli, endpoint):
        assert http.post("/api/auth/setup", json=account).status_code == 200
        env = dict(os.environ, MNERYS_PROFILE_SELECTION_FIXTURE=json.dumps({
            "endpoint": endpoint, "account": account,
        }))
        result = subprocess.run(
            [node, "--input-type=module", "--eval", _NATIVE_SELECTION_BROWSER], cwd=ROOT,
            env=env, text=True, capture_output=True, timeout=40,
        )
        assert result.returncode == 0, result.stdout + result.stderr
