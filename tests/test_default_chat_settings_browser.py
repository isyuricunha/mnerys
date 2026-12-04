"""Default Chat settings persist in the order shown to the browser user."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app


ROOT = Path(__file__).resolve().parents[1]

_BROWSER = r"""
import assert from 'node:assert/strict';
import { chromium, devices } from 'playwright';

const {base, account, endpointId} = JSON.parse(process.env.MNERYS_DEFAULT_CHAT_FIXTURE);
const path = '/api/auth/settings';
const headers = {Origin: base, 'Sec-Fetch-Site': 'same-origin'};
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const options of [{viewport: {width: 1280, height: 900}}, devices['Pixel 7']]) {
    const context = await browser.newContext({...options, serviceWorkers: 'block'});
    try {
      await context.route('**/*', route => new URL(route.request().url()).origin === base
        ? route.continue() : route.abort());
      assert.equal((await context.request.post(base + '/api/auth/login', {headers, data: account})).status(), 200);
      const reset = await context.request.post(base + path, {headers, data: {
        default_endpoint_id: endpointId, default_model: 'fixture-one',
      }});
      assert.equal(reset.status(), 200);
      const page = await context.newPage();
      page.setDefaultTimeout(5000);
      let releaseFirst, firstSeen;
      const held = new Promise(resolve => {releaseFirst = resolve;});
      const started = new Promise(resolve => {firstSeen = resolve;});
      const writes = [];
      let reject = false;
      await page.route(base + path, async route => {
        const request = route.request();
        if (request.method() !== 'POST') return route.continue();
        const data = request.postDataJSON();
        if (!Object.hasOwn(data, 'default_model')) return route.continue();
        writes.push(data);
        if (writes.length === 1) {
          firstSeen();
          await held;
        }
        if (reject) return route.abort('failed');
        return route.continue();
      });
      const ai = page.locator('#settings-modal [data-settings-tab="ai"]');
      const openDefaultChat = async () => {
        // Startup applies the responsive sidebar mode before removing its
        // loader. Use the signed-in sidebar control only after that settles.
        await page.locator('#app-loader').waitFor({state: 'detached'});
        await page.locator('#user-bar-name').filter({hasText: account.username}).waitFor({state: 'attached'});
        if (await page.locator('#sidebar.hidden').count()) {
          const hamburger = page.locator('#hamburger-btn');
          if (await hamburger.isVisible()) await hamburger.click();
          else await page.locator('#rail-settings').click();
        }
        await page.locator('#sidebar:not(.hidden) #user-bar-settings').click();
        await page.locator('#settings-modal').waitFor({state: 'visible'});
        if (options.isMobile && !await ai.isVisible()) await page.locator('#settings-sidebar-toggle').click();
        await ai.click();
      };
      await page.goto(base, {waitUntil: 'domcontentloaded'});
      await openDefaultChat();
      const model = page.locator('#set-defaultModelSelect');
      const provider = page.locator('#set-defaultEpSelect');
      const status = page.locator('#set-defaultChatMsg');
      await model.locator('option[value="fixture-two"]').waitFor({state: 'attached'});
      assert.equal(await model.inputValue(), 'fixture-one');
      try {
        await model.selectOption('fixture-two');
        await started;
        assert.equal(await model.isDisabled(), true, 'do not accept a newer selection while the prior write is pending');
        assert.equal(await provider.isDisabled(), true, 'provider changes share the same persisted pair');
        assert.equal(await status.textContent(), 'Saving…');
        assert.equal((await (await context.request.get(base + path)).json()).default_model, 'fixture-one');
      } finally {
        releaseFirst();
      }
      await status.getByText('Saved', {exact: true}).waitFor();
      const saved = await (await context.request.get(base + path)).json();
      assert.equal(saved.default_endpoint_id, endpointId);
      assert.equal(saved.default_model, 'fixture-two');
      assert.equal(await model.inputValue(), 'fixture-two');
      assert.equal(await model.isEnabled(), true);

      reject = true;
      await model.selectOption('fixture-one');
      await status.getByText('Save not confirmed. Showing the stored default.', {exact: true}).waitFor();
      assert.equal(await model.inputValue(), 'fixture-two', 'a failed write restores the exact persisted choice');
      assert.equal(await model.isEnabled(), true);
      assert.equal((await (await context.request.get(base + path)).json()).default_model, 'fixture-two');
      assert.deepEqual(writes.map(row => row.default_model), ['fixture-two', 'fixture-one']);

      const catalogUrl = base + '/api/model-endpoints';
      let omitStoredModel = true;
      let omitStoredEndpoint = false;
      await page.route(catalogUrl, async route => {
        const response = await route.fetch();
        const endpoints = await response.json();
        const mask = models => Array.isArray(models) ? models.filter(name => name !== 'fixture-two') : models;
        if (omitStoredModel) {
          const pair = endpoints.find(row => row.id === endpointId);
          pair.models = mask(pair.models);
          pair.pinned_models = mask(pair.pinned_models);
        }
        await route.fulfill({response, json: omitStoredEndpoint ? endpoints.filter(row => row.id !== endpointId) : endpoints});
      });
      const refreshEndpoints = () => page.evaluate(async () => {
        const settingsUrl = [...document.scripts].find(script => /\/js\/settings\.js/.test(script.src)).src;
        await (await import(settingsUrl)).refreshAiModelEndpoints();
      });
      await refreshEndpoints();
      await status.getByText('The stored default is not in the current catalog.', {exact: true}).waitFor();
      assert.equal(await provider.inputValue(), endpointId);
      assert.equal(await model.inputValue(), '', 'a retained endpoint must not display a substitute model');
      assert.equal((await (await context.request.get(base + path)).json()).default_model, 'fixture-two');
      assert.equal(writes.length, 2, 'catalog refresh must not write a default');

      await page.reload({waitUntil: 'domcontentloaded'});
      await openDefaultChat();
      await status.getByText('The stored default is not in the current catalog.', {exact: true}).waitFor();
      assert.equal(await model.inputValue(), '', 'fresh settings load must not display a substitute');
      omitStoredEndpoint = true;
      await refreshEndpoints();
      assert.equal(await provider.inputValue(), '', 'an available different endpoint is not the saved default');
      assert.equal(await model.inputValue(), '');
      omitStoredEndpoint = false;
      omitStoredModel = false;
      await refreshEndpoints();
      assert.equal(await provider.inputValue(), endpointId);
      assert.equal(await model.inputValue(), 'fixture-two', 'restored inventory must redisplay the same saved pair');
      assert.equal(writes.length, 2, 'recovering the stored route still does not write');
    } finally {
      await context.close();
    }
  }
} finally {
  await browser.close();
}
"""


def test_native_default_chat_serializes_and_reconciles_auto_save(tmp_path):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    account = {"username": "default-chat-owner", "password": new_fixture_password()}
    with _native_app(None, tmp_path) as (http, _cli, base):
        assert http.post("/api/auth/setup", json=account).status_code == 200
        assert http.post("/api/auth/login", json=account).status_code == 200
        registered = http.post("/api/model-endpoints", data={
            "name": "Local selection fixture", "base_url": "http://127.0.0.1:9/v1",
            "endpoint_kind": "local", "container_local": "true", "skip_probe": "true",
            "shared": "false", "pinned_models": json.dumps(["fixture-one", "fixture-two"]),
        })
        assert registered.status_code == 200
        endpoint_id = http.get("/api/v1/models").json()["models"][0]["endpoint_id"]
        other = http.post("/api/model-endpoints", data={
            "name": "Other local route fixture", "base_url": "http://127.0.0.1:10/v1",
            "endpoint_kind": "local", "container_local": "true", "skip_probe": "true",
            "shared": "false", "pinned_models": json.dumps(["fixture-two"]),
        })
        assert other.status_code == 200
        result = subprocess.run(
            [node, "--input-type=module", "--eval", _BROWSER], cwd=ROOT,
            env={**os.environ, "MNERYS_DEFAULT_CHAT_FIXTURE": json.dumps({
                "base": base, "account": account, "endpointId": endpoint_id,
            })},
            text=True, capture_output=True, timeout=45,
        )
        assert result.returncode == 0, result.stdout + result.stderr
