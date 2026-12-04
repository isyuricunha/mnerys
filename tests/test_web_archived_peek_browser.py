"""Archived Web history is read-only and a late preview cannot steal a selection."""

import json
import os
import shutil
import subprocess

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


BROWSER_TEST = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';
const { base, account, active, archive } = JSON.parse(process.env.MNERYS_ARCHIVE_PEEK_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
const archivePath = '/api/history/' + archive;
let start;
let unblock;
const started = new Promise(resolve => { start = resolve; });
const held = new Promise(resolve => { unblock = resolve; });
let holdNext = false;
let context;
try {
  context = await browser.newContext({ viewport: { width: 1200, height: 850 } });
  await context.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin !== base) return route.abort();
    if (holdNext && url.pathname === archivePath) {
      holdNext = false;
      start();
      await held;
    }
    await route.continue();
  });
  const login = await context.request.post(base + '/api/auth/login', {
    headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
  });
  assert.equal(login.status(), 200);
  const page = await context.newPage();
  page.setDefaultTimeout(7000);
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => typeof window.sessionModule?.selectSession === 'function');

  async function visitActive() {
    await page.evaluate(id => window.sessionModule.selectSession(id), active);
    await page.locator('#chat-history').getByText('Current rose garden', { exact: true }).waitFor();
  }
  async function openArchive() {
    await page.evaluate(async () => {
      window.documentModule = undefined;
      (await import('/static/js/sessions.js')).openLibrary('archive');
    });
    await page.locator('#lib-grid [data-session-id="' + archive + '"]').click();
  }
  const composer = page.locator('#message');
  async function verifyReadOnly() {
    await page.locator('#chat-history').getByText('Historic lavender garden', { exact: true }).waitFor();
    await page.waitForFunction(id => window.__odysseusSessionReadyId === id, archive);
    assert.equal(await composer.isDisabled(), true, 'The archived chat composer must remain disabled');
  }
  await visitActive();
  await page.evaluate(() => window.documentModule.openLibrary({ tab: 'archive' }));
  const modernCard = page.locator('#doclib-arc-grid [data-arckey="chats:' + archive + '"]');
  await modernCard.locator('._arc-menu').click();
  await page.locator('._lib-dd').getByText('Open', { exact: true }).click();
  await verifyReadOnly();
  await visitActive();
  await openArchive();
  await verifyReadOnly();
  await visitActive();
  assert.equal(await composer.isEnabled(), true);

  // Keep one interception layer while navigation and background requests run.
  holdNext = true;
  await openArchive();
  await started;
  await visitActive();
  const oldResponse = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === base && url.pathname === archivePath;
  });
  unblock();
  assert.equal(await (await oldResponse).finished(), null);
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.evaluate(() => window.sessionModule.getCurrentSessionId()), active,
    'A late archive preview must not replace the newly selected conversation');
  assert.equal(await page.locator('#chat-history').getByText('Historic lavender garden', { exact: true }).count(), 0);
  assert.equal(await composer.isEnabled(), true);
  console.log('Archive peek checked');
} finally {
  unblock();
  try {
    // Drain context interception before Chromium starts cancelling requests.
    await context?.unrouteAll({ behavior: 'wait' });
  } finally {
    await browser.close();
  }
}
"""


def test_archived_web_peek_is_read_only_and_respects_navigation(live_env, tmp_path):
    node = shutil.which("node")
    if not node or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")
    account = {"username": "fixture-archive-peek", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, _cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        route = web.post("/api/model-endpoints", data={
            "name": "Inert archive peek route", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": '["fixture-model"]',
        })
        assert route.status_code == 200
        sessions = {}
        for key, text in (("active", "Current rose garden"), ("archive", "Historic lavender garden")):
            created = web.post("/api/v1/sessions", json={
                "name": text, "endpoint_id": route.json()["id"], "model": "fixture-model",
            })
            assert created.status_code == 201
            sid = created.json()["id"]
            sessions[key] = sid
            assert web.post(
                f"/api/session/{sid}/message", json={"role": "user", "content": text},
            ).status_code == 200
        assert web.post(f"/api/session/{sessions['archive']}/archive").json() == {"status": "archived"}
        result = subprocess.run(
            [node, "--input-type=module", "--eval", BROWSER_TEST], cwd=REPO, env={
                **os.environ, "MNERYS_ARCHIVE_PEEK_FIXTURE": json.dumps({
                    "base": endpoint, "account": account, **sessions,
                }),
            }, capture_output=True, text=True, timeout=65,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Archive peek checked" in result.stdout
        assert [s["id"] for s in web.get("/api/sessions/archived").json()["sessions"]] == [sessions["archive"]]
