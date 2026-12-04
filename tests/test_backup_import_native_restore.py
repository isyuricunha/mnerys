"""Restore a real private export through the browser and reopen the installation."""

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

const {base, account, archive, mobile} = JSON.parse(process.env.MNERYS_NATIVE_BACKUP_FIXTURE);
const headers = {Origin: base, 'Sec-Fetch-Site': 'same-origin'};
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  const options = mobile ? devices['Pixel 7'] : {viewport: {width: 1280, height: 900}};
  const context = await browser.newContext({...options, serviceWorkers: 'block'});
  await context.route('**/*', route => new URL(route.request().url()).origin === base
    ? route.continue() : route.abort());
  assert.equal((await context.request.post(base + '/api/auth/login',
    {headers, data: account})).status(), 200);

  const page = await context.newPage();
  page.setDefaultTimeout(5000);
  let writes = 0;
  page.on('request', request => {
    if (request.method() === 'POST' && request.url() === base + '/api/import') writes++;
  });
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
  if (mobile && !await tab.isVisible()) await page.locator('#settings-sidebar-toggle').click();
  await tab.click();
  const chooser = page.waitForEvent('filechooser');
  await page.locator('#adm-importDataBtn').click();
  await (await chooser).setFiles({
    name: 'portable-private-fixture.json', mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(archive)),
  });

  const review = page.getByRole('dialog', {name: 'Review backup import'});
  await review.waitFor();
  assert.deepEqual(await review.getByRole('listitem').allTextContents(), [
    'Memories', 'Skills', 'Account preferences',
  ]);
  assert.equal(writes, 0);
  const receipt = page.waitForResponse(response =>
    response.request().method() === 'POST' && response.url() === base + '/api/import');
  const confirm = review.getByRole('button', {name: 'Import reviewed data'});
  if (mobile) await confirm.tap();
  else await confirm.click();
  const response = await receipt;
  assert.equal(response.status(), 200);
  const result = await response.json();
  assert.deepEqual(result.imported, ['1 memories', '1 skills', 'preferences']);
  await page.locator('#adm-backupMsg').getByText('Import confirmed.', {exact: true}).waitFor();
  assert.equal(writes, 1);
  await context.unrouteAll({behavior: 'wait'});
} finally {
  await browser.close();
}
"""


def _login(http, account, *, setup=False):
    if setup:
        assert http.post("/api/auth/setup", json=account).status_code == 200
    assert http.post("/api/auth/login", json=account).status_code == 200


def _export(http):
    response = http.get("/api/export")
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "emulated-mobile"])
def test_native_browser_restores_private_export_across_restart(tmp_path, mobile):
    node = shutil.which("node")
    if node is None or not (ROOT / "node_modules/playwright").is_dir():
        pytest.skip("Playwright dependencies not installed")
    source = {"username": "backup-native-source", "password": new_fixture_password()}
    destination = {"username": "backup-native-destination", "password": new_fixture_password()}

    with _native_app(None, tmp_path / "source") as (http, _, _):
        _login(http, source, setup=True)
        assert http.post("/api/import", json={
            "memories": [{"text": "Synthetic portable entry", "owner": source["username"]}],
            "skills": [{"title": "Synthetic portable skill", "owner": source["username"], "status": "published"}],
            "preferences": {"theme": "dark"},
        }).status_code == 200
        exported = _export(http)
        # The native export also includes built-ins. Exercise the private
        # subset without importing shared records or built-in skill definitions.
        compact = {
            **{key: exported[key] for key in ("version", "preferences")},
            **{key: [row for row in exported[key] if row["owner"] == source["username"]]
               for key in ("memories", "skills")},
        }
        assert [item["status"] for item in compact["skills"]] == ["published"]

    data_dir = tmp_path / "destination-data"
    with _native_app(None, tmp_path / "destination", data_dir=data_dir) as (http, _, base):
        _login(http, destination, setup=True)
        assert http.post("/api/import", json={"preferences": {"locale": "pt-BR"}}).status_code == 200
        before = _export(http)
        assert all(
            item["owner"] != destination["username"]
            for key in ("memories", "skills")
            for item in before[key]
        )
        result = subprocess.run(
            [node, "--input-type=module", "--eval", _BROWSER], cwd=ROOT,
            env={**os.environ, "MNERYS_NATIVE_BACKUP_FIXTURE": json.dumps({
                "base": base, "account": destination, "archive": compact, "mobile": mobile,
            })},
            text=True, capture_output=True, timeout=70,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    with _native_app(None, tmp_path / "restarted", data_dir=data_dir) as (http, _, _):
        _login(http, destination)
        restored = _export(http)
        private = {
            key: [item for item in restored[key] if item["owner"] == destination["username"]]
            for key in ("memories", "skills")
        }
        assert [(item["id"], item["text"]) for item in private["memories"]] == [
            (compact["memories"][0]["id"], "Synthetic portable entry"),
        ]
        assert [(item["title"], item["status"]) for item in private["skills"]] == [
            ("Synthetic portable skill", "draft"),
        ]
        for key in ("memories", "skills"):
            assert [item for item in restored[key] if item["owner"] != destination["username"]] == before[key]
        assert restored["preferences"] == {"locale": "pt-BR", "theme": "dark"}
        assert all(restored[key] == before[key] for key in ("settings", "features", "presets"))
