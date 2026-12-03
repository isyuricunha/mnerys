"""Installed CLI and signed-in Web see only the same private observations."""

import json
import os
import shutil
import subprocess

import httpx
import pytest

from mnerys_cli.client import GatewayClient
from mnerys_cli.errors import MnerysCliError
from tests.helpers.accounts import new_fixture_password
from tests.smoke.stub_provider import MODEL_PRIMARY, REPLY_MARKER, StubProvider
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


_BROWSER_CASE = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const { base, alice, bob, expected } = JSON.parse(process.env.MNERYS_PROVIDER_HEALTH_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const [width, account] of [[1150, alice], [375, alice], [375, bob]]) {
    const context = await browser.newContext({ viewport: { width, height: 760 } });
    try {
      await context.route('**/*', route => new URL(route.request().url()).origin === base
        ? route.continue() : route.abort());
      const signed = await context.request.post(base + '/api/auth/login', {
        headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
      });
      assert.equal(signed.status(), 200);
      const page = await context.newPage();
      page.setDefaultTimeout(8000);
      await page.goto(base, { waitUntil: 'domcontentloaded' });
      const openers = page.locator('#rail-settings:visible, #user-bar-settings:visible');
      if (width === 375 && await openers.count() === 0) {
        const mobileMenu = page.locator('#hamburger-btn');
        if (await mobileMenu.isVisible()) await mobileMenu.click();
      }
      await openers.first().click();
      const settings = page.locator('#settings-modal');
      const aiTab = settings.locator('[data-settings-tab="ai"]');
      if (!await aiTab.isVisible()) await settings.locator('#settings-sidebar-toggle').click();
      await aiTab.click();
      const diagnostics = settings.getByRole('region', { name: 'Provider activity' });
      const refresh = diagnostics.getByRole('button', { name: 'Refresh observations' });
      const list = diagnostics.getByRole('list', { name: 'Provider observations' });
      await diagnostics.getByText('No observations loaded.', { exact: true }).waitFor();
      await refresh.focus();
      await page.keyboard.press('Enter');
      if (account === alice) {
        await diagnostics.getByText('1 recent observation.', { exact: true }).waitFor();
        const item = list.getByRole('listitem');
        assert.equal(await item.locator('code').textContent(), expected.account_fingerprint);
        assert.equal((await item.textContent()).trim(),
          expected.account_fingerprint + ': Healthy (cooldown: ' + expected.cooldown_seconds_remaining + ' s)');
        const box = await diagnostics.boundingBox();
        assert.ok(box.width > 0 && box.x >= -1 && box.x + box.width <= width + 1);

        if (width === 1150) {
          // An older incompatible server must not render any prior rows.
          await page.route('**/api/v1/provider-accounts', route => route.fulfill({
            json: { accounts: [expected] },
          }), { times: 1 });
          await refresh.click();
          await diagnostics.getByText('Could not load private provider observations.', { exact: true }).waitFor();
          assert.equal(await list.count(), 0);
          await refresh.click();
          await diagnostics.getByText('1 recent observation.', { exact: true }).waitFor();
          await settings.locator('.close-btn').first().click();
          await settings.waitFor({ state: 'hidden' });
          await openers.first().click();
          if (!await diagnostics.isVisible()) await aiTab.click();
          await diagnostics.getByText('No observations loaded.', { exact: true }).waitFor();
          assert.equal(await list.count(), 0);
        }
      } else {
        await diagnostics.getByText('No recent observations for this account.', { exact: true }).waitFor();
        assert.equal(await diagnostics.getByText(expected.account_fingerprint).count(), 0);
      }
    } finally {
      await context.close();
    }
  }
} finally {
  await browser.close();
}
"""


def test_new_health_command_never_accepts_legacy_aggregate():
    old = {"accounts": [{"account_fingerprint": "abababab", "state": "healthy",
                        "cooldown_seconds_remaining": 0}]}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=old))
    with GatewayClient("http://gateway.fixture.invalid", "fixture", transport=transport) as gateway:
        with pytest.raises(MnerysCliError, match="did not confirm private"):
            gateway.provider_observations()


@pytest.mark.parametrize("browser_view", (False, True), ids=("native-http", "chromium"))
def test_native_provider_observations_follow_the_authenticated_account(live_env, tmp_path, browser_view):
    node = shutil.which("node")
    if browser_view and (node is None or not (REPO / "node_modules/playwright").is_dir()):
        pytest.skip("Chromium harness is not installed")
    alice = {"username": "health-fixture-owner", "password": new_fixture_password()}
    bob = {"username": "health-fixture-other", "password": new_fixture_password()}
    with StubProvider() as provider, _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=alice).status_code == 200
        assert web.post("/api/auth/login", json=alice).status_code == 200
        assert web.post("/api/auth/users", json=bob).status_code == 200
        token = web.post("/api/tokens", data={"name": "Health fixture", "profile": "chat"})
        assert token.status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token.json()["token"])
        assert json.loads(cli("models", "health", "--json")) == {
            "scope": "account_observations", "accounts": [],
        }
        registered = web.post("/api/model-endpoints", data={
            "name": "Private health fixture", "base_url": provider.base_url,
            "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
            "shared": "false", "pinned_models": json.dumps([MODEL_PRIMARY]),
        })
        assert registered.status_code == 200
        created = web.post("/api/v1/sessions", json={
            "name": "Private health fixture", "endpoint_id": registered.json()["id"], "model": MODEL_PRIMARY,
        })
        assert created.status_code == 201
        prompt = "Say hello to the health fixture garden."
        assert REPLY_MARKER in cli("chat", "--session", created.json()["id"], prompt)
        called = provider.recorder.prompts()
        assert prompt in called

        cli_view = json.loads(cli("models", "health", "--json"))
        response = web.get("/api/v1/provider-accounts")
        assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
        web_view = response.json()
        assert cli_view["scope"] == web_view["scope"] == "account_observations"
        assert len(cli_view["accounts"]) == len(web_view["accounts"]) == 1
        item = cli_view["accounts"][0]
        assert item["state"] == "healthy"
        assert item == {key: web_view["accounts"][0][key] for key in item}
        assert provider.base_url not in response.text

        with httpx.Client(base_url=endpoint, trust_env=False, timeout=5,
                          headers={"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}) as other:
            assert other.post("/api/auth/login", json=bob).status_code == 200
            assert other.get("/api/v1/provider-accounts").json()["accounts"] == []
        if browser_view:
            result = subprocess.run(
                [node, "--input-type=module", "--eval", _BROWSER_CASE], cwd=REPO,
                capture_output=True, text=True, timeout=55, env={
                    **os.environ, "MNERYS_PROVIDER_HEALTH_FIXTURE": json.dumps({
                        "base": endpoint, "alice": alice, "bob": bob, "expected": item,
                    }),
                },
            )
            assert result.returncode == 0, result.stdout + result.stderr
        assert provider.recorder.prompts() == called
