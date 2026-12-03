"""An installed-CLI link can open the exact archived history without restoring it."""

import json
import os
import shutil
import subprocess

import httpx
import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


BROWSER_TEST = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';
const { base, account, url, archived } = JSON.parse(process.env.MNERYS_ARCHIVE_LINK_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  const context = await browser.newContext({ viewport: { width: 1150, height: 760 } });
  await context.route('**/*', route => new URL(route.request().url()).origin === base
    ? route.continue() : route.abort());
  const signed = await context.request.post(base + '/api/auth/login', {
    headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
  });
  assert.equal(signed.status(), 200);
  const page = await context.newPage();
  page.setDefaultTimeout(7000);
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await page.locator('#chat-history').getByText('Stored lavender plan', { exact: true }).waitFor();
  await page.waitForFunction(id => window.__odysseusSessionReadyId === id, archived);
  assert.equal(await page.evaluate(() => window.sessionModule.getCurrentSessionId()), archived);
  assert.equal(await page.locator('#message').isDisabled(), true);
  assert.equal(new URL(page.url()).hash, '#conversation=' + archived);
  assert.equal(await page.locator('#chat-history').getByText('Other active plan', { exact: true }).count(), 0);
  console.log('Archive link verified');
} finally {
  await browser.close();
}
"""


def test_installed_cli_link_opens_archived_history_in_web(live_env, tmp_path):
    node = shutil.which("node")
    if not node or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")
    account = {"username": "fixture-archive-link", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        token = web.post("/api/tokens", data={"name": "Exact link", "profile": "chat"})
        assert token.status_code == 200 and token.json()["scopes"] == ["chat"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token.json()["token"])
        route = web.post("/api/model-endpoints", data={
            "name": "Inert link model", "base_url": "http://127.0.0.1:9/v1", "endpoint_kind": "local",
            "skip_probe": "true", "container_local": "true", "shared": "false",
            "pinned_models": '["fixture-model"]',
        })
        assert route.status_code == 200
        ids = []
        for title, message in (
            ("Archived notes", "Stored lavender plan"),
            ("Active notes", "Other active plan"),
        ):
            created = web.post("/api/v1/sessions", json={
                "name": title, "model": "fixture-model", "endpoint_id": route.json()["id"],
            })
            assert created.status_code == 201
            sid = created.json()["id"]
            ids.append(sid)
            assert web.post(f"/api/session/{sid}/message", json={"role": "user", "content": message}).status_code == 200
        archived = ids[0]
        assert web.post(f"/api/session/{archived}/archive").json() == {"status": "archived"}
        resolved = web.get(f"/api/v1/sessions/{archived}/archive-link")
        assert resolved.json() == {"id": archived, "archived": True}
        assert resolved.headers["cache-control"] == "private, no-store"
        assert web.get(f"/api/v1/sessions/{ids[1]}/archive-link").status_code == 404
        unrelated = {"username": "fixture-link-reader", "password": new_fixture_password()}
        assert web.post("/api/auth/users", json=unrelated).status_code == 200
        with httpx.Client(
            base_url=endpoint, headers={"Origin": endpoint, "Sec-Fetch-Site": "same-origin"},
            trust_env=False, timeout=5,
        ) as reader:
            assert reader.post("/api/auth/login", json=unrelated).status_code == 200
            assert reader.get(f"/api/v1/sessions/{archived}/archive-link").status_code == 404

        url = json.loads(cli("sessions", "link", archived, "--json"))["url"]
        assert url == f"{endpoint}/#conversation={archived}"
        result = subprocess.run(
            [node, "--input-type=module", "--eval", BROWSER_TEST], cwd=REPO, env={
                **os.environ, "MNERYS_ARCHIVE_LINK_FIXTURE": json.dumps({
                    "base": endpoint, "account": account, "url": url, "archived": archived,
                }),
            }, capture_output=True, text=True, timeout=55,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Archive link verified" in result.stdout
        assert [row["id"] for row in web.get("/api/sessions/archived").json()["sessions"]] == [archived]
        hidden = web.post("/api/v1/sessions", json={
            "name": "Nobody", "model": "fixture-model", "endpoint_id": route.json()["id"],
        })
        assert hidden.status_code == 201
        hidden_sid = hidden.json()["id"]
        assert web.post(f"/api/session/{hidden_sid}/archive").status_code == 200
        assert web.get(f"/api/v1/sessions/{hidden_sid}/archive-link").status_code == 404
