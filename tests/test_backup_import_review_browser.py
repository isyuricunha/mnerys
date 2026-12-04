"""Backup imports require an explicit local review on desktop and mobile."""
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

const {base, account} = JSON.parse(process.env.MNERYS_BACKUP_REVIEW_FIXTURE);
const headers = {Origin: base, 'Sec-Fetch-Site': 'same-origin'};
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const options of [{viewport: {width: 1280, height: 900}}, devices['Pixel 7']]) {
    const context = await browser.newContext({...options, serviceWorkers: 'block'});
    const writes = [];
    let response = {ok: true, imported: ['settings', 'preferences']};
    let onWrite;
    const firstWrite = new Promise(resolve => { onWrite = resolve; });
    try {
      await context.route('**/*', async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin !== base) return route.abort();
        if (url.pathname !== '/api/import' || request.method() !== 'POST') return route.continue();
        writes.push(request.postDataJSON());
        onWrite();
        // The UI can attempt the native route; never send this fixture to it.
        return route.fulfill({status: 200, json: response});
      });
      assert.equal((await context.request.post(base + '/api/auth/login', {headers, data: account})).status(), 200);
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
      const tab = page.locator('#settings-modal [data-settings-tab="system"]');
      if (options.isMobile && !await tab.isVisible()) await page.locator('#settings-sidebar-toggle').click();
      await tab.click();
      const importButton = page.locator('#adm-importDataBtn');
      const review = page.getByRole('dialog', {name: 'Review backup import'});
      const status = page.locator('#adm-backupMsg');
      const payload = {settings: {example: 'fixture-content'}, preferences: {theme: 'dark'}, unrelated: 'not-importable'};
      const select = async (buffer) => {
        const chooser = page.waitForEvent('filechooser');
        await importButton.click();
        await (await chooser).setFiles({name: 'fixture-private.json', mimeType: 'application/json', buffer: Buffer.from(buffer)});
      };
      await select(JSON.stringify(payload));
      assert.equal(await Promise.race([review.waitFor().then(() => 'review'), firstWrite.then(() => 'write')]),
        'review', 'reading a file must not write to the server');
      assert.equal(writes.length, 0);
      assert.equal(await review.getByText('Server settings', {exact: true}).count(), 1);
      assert.equal(await review.getByText('Account preferences', {exact: true}).count(), 1);
      assert.doesNotMatch(await review.innerText(), /fixture-content|fixture-private|not-importable/);
      assert.equal(await review.getByRole('button', {name: 'Cancel'}).evaluate(el => el === document.activeElement), true);
      if (options.isMobile) await review.getByRole('button', {name: 'Cancel'}).tap();
      else await page.keyboard.press('Escape');
      await review.waitFor({state: 'hidden'});
      await status.getByText('Import canceled. No data sent.', {exact: true}).waitFor();
      assert.equal(await importButton.evaluate(el => el === document.activeElement), true);
      assert.equal(writes.length, 0);

      await select('{"settings": null}');
      await status.getByText('No recognized data found in the file.', {exact: true}).waitFor();
      assert.equal(writes.length, 0);

      await select(JSON.stringify(payload));
      await review.waitFor();
      assert.equal(writes.length, 0);
      await review.getByRole('button', {name: 'Import reviewed data'}).click();
      await status.getByText('Import confirmed.', {exact: true}).waitFor();
      const reviewed = {settings: payload.settings, preferences: payload.preferences};
      assert.deepEqual(writes, [reviewed]);

      response = {ok: true, imported: ['settings']};
      await select(JSON.stringify(payload));
      await review.waitFor();
      await review.getByRole('button', {name: 'Import reviewed data'}).click();
      await status.getByText('Import not confirmed. Some data may have changed; check existing data before retrying.', {exact: true}).waitFor();
      assert.deepEqual(writes, [reviewed, reviewed], 'a missing receipt must not automatically retry');
    } finally {
      await context.unrouteAll({behavior: 'wait'});
      await context.close();
    }
  }
} finally {
  await browser.close();
}
"""


def test_native_admin_backup_import_requires_explicit_review(tmp_path):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    account = {"username": "backup-review-fixture-admin", "password": new_fixture_password()}
    with _native_app(None, tmp_path) as (http, _cli, base):
        assert http.post("/api/auth/setup", json=account).status_code == 200
        result = subprocess.run(
            [node, "--input-type=module", "--eval", _BROWSER], cwd=ROOT,
            env={**os.environ, "MNERYS_BACKUP_REVIEW_FIXTURE": json.dumps({"base": base, "account": account})},
            text=True, capture_output=True, timeout=70,
        )
        assert result.returncode == 0, result.stdout + result.stderr
