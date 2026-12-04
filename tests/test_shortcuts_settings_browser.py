"""Shortcut edits represent confirmed settings on desktop and mobile."""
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

const {base, account} = JSON.parse(process.env.MNERYS_SHORTCUTS_FIXTURE);
const path = '/api/auth/settings';
const headers = {Origin: base, 'Sec-Fetch-Site': 'same-origin'};
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const options of [{viewport: {width: 1280, height: 900}}, devices['Pixel 7']]) {
    const context = await browser.newContext({...options, serviceWorkers: 'block'});
    let release, observed;
    const held = new Promise(resolve => { release = resolve; });
    const seen = new Promise(resolve => { observed = resolve; });
    try {
      let mode = 'reject';
      let writes = 0;
      let readUnavailable = false;
      await context.route('**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin !== base) return route.abort();
        if (url.pathname !== path) return route.continue();
        if (request.method() === 'GET' && readUnavailable) return route.fulfill({status: 503, json: {}});
        if (request.method() !== 'POST') return route.continue();
        const body = request.postDataJSON();
        if (!Object.hasOwn(body, 'keybinds')) return route.continue();
        writes++;
        if (writes === 1) {
          observed();
          await held;
        }
        if (mode === 'reject') return route.fulfill({status: 403, json: {detail: 'Forbidden'}});
        if (mode === 'contradictory') return route.fulfill({status: 200, json: {keybinds: {search: 'ctrl+shift+k'}}});
        if (mode === 'reply-lost') {
          assert.equal((await route.fetch()).status(), 200);
          return route.abort('failed');
        }
        return route.continue();
      });
      assert.equal((await context.request.post(base + '/api/auth/login', {headers, data: account})).status(), 200);
      assert.equal((await context.request.post(base + path, {headers, data: {keybinds: {search: 'ctrl+shift+k'}}})).status(), 200);
      const page = await context.newPage();
      page.setDefaultTimeout(5000);
      await page.goto(base, {waitUntil: 'domcontentloaded'});
      await page.locator('#app-loader').waitFor({state: 'detached'});
      await page.locator('#user-bar-name').filter({hasText: account.username}).waitFor({state: 'attached'});
      if (await page.locator('#sidebar.hidden').count()) {
        const hamburger = page.locator('#hamburger-btn');
        if (await hamburger.isVisible()) await hamburger.click();
        else await page.locator('#rail-settings').click();
      }
      await page.locator('#sidebar:not(.hidden) #user-bar-settings').click();
      const tab = page.locator('#settings-modal [data-settings-tab="shortcuts"]');
      if (options.isMobile && !await tab.isVisible()) await page.locator('#settings-sidebar-toggle').click();
      await tab.click();
      const key = page.locator('.shortcut-row[data-action="search"] .shortcut-key');
      const reset = page.locator('#shortcuts-reset-btn');
      const status = page.locator('#shortcuts-save-status');
      const assertBinding = async (expected, caps) => {
        await key.getByText(caps, {exact: true}).waitFor();
        assert.equal(await page.evaluate(() => window._odysseusKeybinds.search), expected);
        assert.equal((await (await context.request.get(base + path)).json()).keybinds.search, expected);
      };

      await assertBinding('ctrl+shift+k', 'Shift');
      await reset.click();
      await seen;
      try {
        assert.equal(await reset.isDisabled(), true, 'a second reset must not race the full settings write');
        assert.equal(await key.isDisabled(), true, 'rebinding must wait for the pending reset');
        await assertBinding('ctrl+shift+k', 'Shift');
      } finally { release(); }
      await status.getByText('Admin access is required to change shortcuts. Showing stored shortcuts.', {exact: true}).waitFor();
      await assertBinding('ctrl+shift+k', 'Shift');
      assert.equal(await reset.isEnabled(), true);

      mode = 'contradictory';
      await reset.click();
      await status.getByText('Save not confirmed. Showing stored shortcuts.', {exact: true}).waitFor();
      await assertBinding('ctrl+shift+k', 'Shift');

      mode = 'reply-lost';
      await reset.click();
      await status.getByText('Save not confirmed. Showing stored shortcuts.', {exact: true}).waitFor();
      await page.waitForFunction(() => window._odysseusKeybinds.search === 'ctrl+k');
      await assertBinding('ctrl+k', 'Ctrl');
      assert.equal(await key.getByText('Shift', {exact: true}).count(), 0);

      mode = 'accept';
      await reset.click();
      await status.getByText('Shortcuts reset to defaults.', {exact: true}).waitFor();
      await assertBinding('ctrl+k', 'Ctrl');
      await key.click();
      await page.keyboard.press('Control+Shift+K');
      await page.keyboard.press('Enter');
      await status.getByText('Shortcut saved.', {exact: true}).waitFor();
      await assertBinding('ctrl+shift+k', 'Shift');
      await page.locator('.shortcut-row[data-action="search"] .shortcut-action-btn.is-reset').click();
      await status.getByText('Shortcut reset to default.', {exact: true}).waitFor();
      await assertBinding('ctrl+k', 'Ctrl');

      mode = 'contradictory';
      readUnavailable = true;
      await reset.click();
      await status.getByText('Save not confirmed. Stored shortcuts unavailable. Reload before making more changes.', {exact: true}).waitFor();
      assert.equal(await reset.isDisabled(), true);
      assert.equal(await key.isDisabled(), true);
      assert.equal(writes, 7, 'each explicit edit sends one write; reconciliation never retries it');
    } finally {
      release();
      await context.unrouteAll({behavior: 'wait'});
      await context.close();
    }
  }
} finally {
  await browser.close();
}
"""


def test_native_shortcuts_reset_confirms_before_updating_the_runtime(tmp_path):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    account = {"username": "shortcut-fixture-owner", "password": new_fixture_password()}
    with _native_app(None, tmp_path) as (http, _cli, base):
        assert http.post("/api/auth/setup", json=account).status_code == 200
        result = subprocess.run(
            [node, "--input-type=module", "--eval", _BROWSER], cwd=ROOT,
            env={**os.environ, "MNERYS_SHORTCUTS_FIXTURE": json.dumps({"base": base, "account": account})},
            text=True, capture_output=True, timeout=70,
        )
        assert result.returncode == 0, result.stdout + result.stderr
