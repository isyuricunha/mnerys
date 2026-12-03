"""Real onboarding Web and installed CLI use the same passive model inventory."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import subprocess
from threading import Thread

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


_BROWSER = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const { base, owner, other, expected } = JSON.parse(process.env.MNERYS_ONBOARDING_CATALOG_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const [width, account] of [[1150, owner], [390, owner], [390, other]]) {
    const context = await browser.newContext({ viewport: { width, height: 760 } });
    try {
      await context.route('**/*', route => new URL(route.request().url()).origin === base
        ? route.continue() : route.abort());
      const signIn = await context.request.post(base + '/api/auth/login', {
        headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
      });
      assert.equal(signIn.status(), 200);
      const page = await context.newPage();
      page.setDefaultTimeout(8000);
      await page.goto(base, { waitUntil: 'domcontentloaded' });
      const launch = async () => {
        if (width < 768) {
          await page.getByRole('button', { name: 'More tools', exact: true }).click();
          await page.locator('#overflow-onboarding-btn').click();
        } else {
          await page.locator('#welcome-onboarding-btn').click();
        }
      };
      await launch();
      const dialog = page.getByRole('dialog', { name: 'Setup checklist' });
      const catalog = dialog.getByRole('region', { name: 'Configured models' });
      const refresh = catalog.getByRole('button', { name: 'List configured models' });
      const rows = catalog.getByRole('list', { name: 'Registered models' });
      await refresh.focus();
      await page.keyboard.press('Enter');
      if (account === owner) {
        await catalog.getByText('2 registered model routes. Inference not tested.', { exact: true }).waitFor();
        assert.deepEqual(await rows.getByRole('listitem').evaluateAll(items => items.map(item =>
          [...item.querySelectorAll('code')].map(code => code.textContent))), expected);
        const box = await rows.boundingBox();
        assert.ok(box.width > 0 && box.x >= -1 && box.x + box.width <= width + 1);
        if (width >= 768) {
          await page.route('**/api/v1/models', route => route.fulfill({ json: { models: [] }, status: 503 }), { times: 1 });
          await refresh.click();
          await catalog.getByText('Could not load configured models.', { exact: true }).waitFor();
          assert.equal(await rows.count(), 0);
          await refresh.click();
          await catalog.getByText('2 registered model routes. Inference not tested.', { exact: true }).waitFor();
          await dialog.getByRole('button', { name: 'Close', exact: true }).click();
          await launch();
          await refresh.waitFor();
          assert.equal(await rows.count(), 0);
        }
      } else {
        await catalog.getByText('No configured models are visible to this account.', { exact: true }).waitFor();
        assert.equal(await rows.count(), 0);
      }
    } finally {
      await context.close();
    }
  }
} finally {
  await browser.close();
}
"""


def test_onboarding_browser_and_installed_cli_discover_only_configured_routes(live_env, tmp_path):
    node = shutil.which("node")
    if node is None or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")
    owner = {"username": "onboarding-model-owner", "password": new_fixture_password()}
    other = {"username": "onboarding-model-other", "password": new_fixture_password()}
    seen = []

    class FixtureProvider(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def record_unexpected_contact(self):
            seen.append((self.command, self.path))
            self.send_response(503)
            self.end_headers()

        do_GET = do_POST = record_unexpected_contact

    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureProvider) as provider:
        thread = Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
                assert web.post("/api/auth/setup", json=owner).status_code == 200
                assert web.post("/api/auth/login", json=owner).status_code == 200
                assert web.post("/api/auth/users", json=other).status_code == 200
                issued = web.post("/api/tokens", data={"name": "Catalog fixture", "profile": "chat"})
                assert issued.status_code == 200
                cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=issued.json()["token"])
                registered = web.post("/api/model-endpoints", data={
                    "name": "Onboarding catalog fixture", "base_url": f"http://127.0.0.1:{provider.server_port}/v1",
                    "endpoint_kind": "local", "container_local": "true", "skip_probe": "true", "shared": "false",
                    "pinned_models": json.dumps(["fixture-orchard", "fixture-garden"]),
                })
                assert registered.status_code == 200
                models = json.loads(cli("models", "list", "--json"))
                assert {row["id"] for row in models} == {"fixture-orchard", "fixture-garden"}
                assert web.get("/api/v1/models").headers["Cache-Control"] == "private, no-store"
                assert seen == []
                checked = subprocess.run(
                    [node, "--input-type=module", "--eval", _BROWSER], cwd=REPO,
                    text=True, capture_output=True, timeout=40, env={
                        **os.environ, "MNERYS_ONBOARDING_CATALOG_FIXTURE": json.dumps({
                            "base": endpoint, "owner": owner, "other": other,
                            "expected": [[row["id"], row["endpoint_id"]] for row in models],
                        }),
                    },
                )
                assert checked.returncode == 0, checked.stdout + checked.stderr
                assert seen == []
        finally:
            provider.shutdown()
            thread.join(timeout=4)
        assert not thread.is_alive()
