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

const { base, owner, other, expected, expectedAgents, expectedTools } = JSON.parse(process.env.MNERYS_ONBOARDING_CATALOG_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const [width, account] of [[1150, owner], [320, owner], [320, other]]) {
    const compact = width < 768;
    const context = await browser.newContext({
      viewport: { width, height: compact ? 568 : 760 },
      reducedMotion: compact ? 'reduce' : 'no-preference',
    });
    try {
      await context.route('**/*', route => new URL(route.request().url()).origin === base
        ? route.continue() : route.abort());
      const signIn = await context.request.post(base + '/api/auth/login', {
        headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
      });
      assert.equal(signIn.status(), 200);
      const page = await context.newPage();
      page.setDefaultTimeout(8000);
      if (account === owner && !compact) await page.clock.install();
      await page.goto(base, { waitUntil: 'domcontentloaded' });
      const launch = async () => {
        if (compact) {
          await page.getByRole('button', { name: 'More tools', exact: true }).focus();
          await page.keyboard.press('Enter');
          await page.locator('#overflow-onboarding-btn').focus();
          await page.keyboard.press('Enter');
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
      if (compact) {
        assert.equal(await page.evaluate(() => matchMedia('(prefers-reduced-motion: reduce)').matches), true);
      }
      if (account === owner) {
        await catalog.getByText('2 registered model routes. Inference not tested.', { exact: true }).waitFor();
        assert.deepEqual(await rows.getByRole('listitem').evaluateAll(items => items.map(item =>
          [...item.querySelectorAll('code')].map(code => code.textContent))), expected);
        const box = await rows.boundingBox();
        assert.ok(box.width > 0 && box.x >= -1 && box.x + box.width <= width + 1);
        const inventory = dialog.locator('#onboarding-advertised');
        await inventory.locator('summary').focus();
        await page.keyboard.press('Enter');
        assert.equal(await inventory.evaluate(node => node.open), true);
        const agents = inventory.getByRole('button', { name: 'List advertised agent modes' });
        const tools = inventory.getByRole('button', { name: 'List advertised tool names' });
        const advertised = inventory.getByRole('list', { name: 'Advertised inventory' });
        const shown = () => advertised.getByRole('listitem').evaluateAll(items => items.map(item =>
          [...item.querySelectorAll('code')].map(code => code.textContent)));
        await agents.focus();
        await page.keyboard.press('Enter');
        await inventory.getByText(`Advertised agents · ${expectedAgents.length}`, { exact: true }).waitFor();
        assert.deepEqual(await shown(), expectedAgents);
        await tools.click();
        await inventory.getByText(`Advertised tools · ${expectedTools.length}`, { exact: true }).waitFor();
        assert.deepEqual(await shown(), expectedTools);
        assert.ok(await inventory.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
        if (width >= 768) {
          let releaseOlder, settleOlder;
          const holdOlder = new Promise(resolve => { releaseOlder = resolve; });
          const olderDone = new Promise(resolve => { settleOlder = resolve; });
          await page.route('**/api/v1/agents', async route => {
            await holdOlder;
            try {
              await route.fulfill({ json: { agents: [{ id: 'older-inventory' }] } });
            } catch (_) {
              // A successful AbortController cancellation may close the route.
            } finally {
              settleOlder();
            }
          }, { times: 1 });
          const olderStarted = page.waitForRequest('**/api/v1/agents');
          try {
            await agents.click();
            await olderStarted;
            await tools.click();
            await inventory.getByText(`Advertised tools · ${expectedTools.length}`, { exact: true }).waitFor();
            releaseOlder();
            await olderDone;
            await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
            assert.deepEqual(await shown(), expectedTools);
          } finally {
            releaseOlder();
          }
          await page.route('**/api/v1/agents', route => route.fulfill({ json: {} }), { times: 1 });
          await agents.click();
          await inventory.getByText('Could not load advertised agents.', { exact: true }).waitFor();
          assert.equal(await advertised.count(), 0);
          await page.route('**/api/v1/agents', route => route.fulfill({ json: { agents: [] } }), { times: 1 });
          await agents.click();
          await inventory.getByText('No agents were advertised by the Gateway.', { exact: true }).waitFor();
          assert.equal(await advertised.count(), 0);
          await page.route('**/api/v1/models', route => route.fulfill({ json: { models: [] }, status: 503 }), { times: 1 });
          await refresh.click();
          await catalog.getByText('Could not load configured models.', { exact: true }).waitFor();
          assert.equal(await rows.count(), 0);
          await refresh.click();
          await catalog.getByText('2 registered model routes. Inference not tested.', { exact: true }).waitFor();

          // Hold the same-origin read past its deadline. A timed-out GET must
          // neither claim the catalog is empty nor leave the control unusable.
          let releaseModels, settleModels;
          const holdModels = new Promise(resolve => { releaseModels = resolve; });
          const heldDone = new Promise(resolve => { settleModels = resolve; });
          await page.route('**/api/v1/models', async route => {
            await holdModels;
            try {
              await route.fulfill({ json: { models: [{ id: 'late-model', endpoint_id: 'late-route' }] } });
            } catch (_) {
              // The request may already be canceled by the browser.
            } finally {
              settleModels();
            }
          }, { times: 1 });
          let modelReads = 0;
          page.on('request', request => {
            if (new URL(request.url()).pathname === '/api/v1/models') modelReads++;
          });
          const heldStarted = page.waitForRequest('**/api/v1/models');
          try {
            await refresh.focus();
            await page.keyboard.press('Enter');
            await heldStarted;
            await catalog.getByText('Loading configured models…', { exact: true }).waitFor();
            assert.equal(await refresh.getAttribute('aria-disabled'), 'true');
            await page.clock.fastForward(13000);
            await catalog.getByText('Configured models did not respond in time. Try again.', { exact: true })
              .waitFor({ timeout: 1500 });
            assert.equal(await rows.count(), 0);
            assert.equal(await refresh.getAttribute('aria-disabled'), null);
            assert.equal(await refresh.evaluate(button => button === document.activeElement), true);
            assert.equal(modelReads, 1, 'the timed-out request is not retried automatically');
            await page.keyboard.press('Enter');
            await catalog.getByText('2 registered model routes. Inference not tested.', { exact: true }).waitFor();
            releaseModels();
            await heldDone;
            assert.deepEqual(await rows.getByRole('listitem').evaluateAll(items => items.map(item =>
              [...item.querySelectorAll('code')].map(code => code.textContent))), expected);
            assert.equal(modelReads, 2, 'one explicit retry restores the actual catalog');
          } finally {
            releaseModels();
          }
          await dialog.getByRole('button', { name: 'Close', exact: true }).click();
          await launch();
          await refresh.waitFor();
          assert.equal(await rows.count(), 0);
          assert.equal(await inventory.evaluate(node => node.open), false);
        }
      } else {
        const status = catalog.getByRole('status');
        await status.getByText('No configured models are visible to this account.', { exact: true }).waitFor();
        assert.equal(await rows.count(), 0);
        assert.equal(await refresh.evaluate(button => button === document.activeElement), true);
      }
      if (compact) {
        assert.ok(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
        await page.keyboard.press('Escape');
        await dialog.waitFor({ state: 'hidden' });
        await page.waitForFunction(() => document.activeElement.id === 'overflow-plus-btn');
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
                agents = json.loads(cli("agents", "list", "--json"))
                tools = json.loads(cli("tools", "list", "--json"))
                assert {row["id"] for row in models} == {"fixture-orchard", "fixture-garden"}
                assert web.get("/api/v1/models").headers["Cache-Control"] == "private, no-store"
                assert seen == []
                checked = subprocess.run(
                    [node, "--input-type=module", "--eval", _BROWSER], cwd=REPO,
                    text=True, capture_output=True, timeout=40, env={
                        **os.environ, "MNERYS_ONBOARDING_CATALOG_FIXTURE": json.dumps({
                            "base": endpoint, "owner": owner, "other": other,
                            "expected": [[row["id"], row["endpoint_id"]] for row in models],
                            "expectedAgents": [[row["id"], *row.get("modes", ())] for row in agents],
                            "expectedTools": [[name] for name in tools],
                        }),
                    },
                )
                assert checked.returncode == 0, checked.stdout + checked.stderr
                assert seen == []
        finally:
            provider.shutdown()
            thread.join(timeout=4)
        assert not thread.is_alive()
