"""The installed CLI and signed-in Web agree on the same saved notification receipts."""
from datetime import datetime
import json
import os
import shutil
import subprocess

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import NotificationLog
from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


_BROWSER_CASE = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const { base, account, expected } = JSON.parse(process.env.MNERYS_NOTIFICATION_FIXTURE);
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
  page.setDefaultTimeout(8000);
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await page.locator('#rail-settings:visible, #user-bar-settings:visible').first().click();
  await page.locator('#settings-modal [data-settings-tab="system"]').click();
  const log = page.getByRole('tab', { name: 'Notification logs' });
  await log.focus();
  await page.keyboard.press('Enter');
  const panel = page.getByRole('tabpanel', { name: 'Notification logs' });
  await panel.getByText(expected[1].name, { exact: true }).waitFor();
  const entries = panel.getByRole('article');
  assert.deepEqual(await entries.locator('.notification-log-task').allTextContents(), expected.map(row => row.name));
  assert.deepEqual(await entries.locator('.notification-log-status').allTextContents(), ['Error', 'Success']);
  assert.deepEqual(await entries.locator('time').evaluateAll(nodes => nodes.map(node => node.dateTime)),
    expected.map(row => new Date(row.timestamp).toISOString()));
  assert.equal(await panel.getByText('Private body for the orchard fixture.', { exact: true }).count(), 1);
  assert.equal(await panel.getByText('Foreign account fixture', { exact: true }).count(), 0);
} finally {
  await browser.close();
}
"""


@pytest.mark.parametrize("browser_view", [False, True], ids=["native-http", "chromium"])
def test_native_web_and_installed_cli_share_stable_history(live_env, tmp_path, browser_view):
    node = shutil.which("node")
    if browser_view and (node is None or not (REPO / "node_modules/playwright").is_dir()):
        pytest.skip("Chromium harness is not installed")
    alice = {"username": "receipt-fixture-owner", "password": new_fixture_password()}
    bob = {"username": "receipt-fixture-reader", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=alice).status_code == 200
        assert web.post("/api/auth/login", json=alice).status_code == 200
        assert web.post("/api/auth/users", json=bob).status_code == 200
        token = web.post("/api/tokens", data={"name": "Receipt fixture", "profile": "chat"})
        assert token.status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token.json()["token"])
        engine = create_engine(f"sqlite:///{tmp_path / 'native' / 'app.db'}")
        factory = sessionmaker(bind=engine)
        instant = datetime(2090, 12, 3, 21, 6)
        try:
            with factory.begin() as db:
                db.add_all([
                    NotificationLog(id="receipt-a", owner=alice["username"], task_id="orchard",
                                    task_name="Orchard fixture", status="error", timestamp=instant,
                                    body="Private body for the orchard fixture."),
                    NotificationLog(id="receipt-b", owner=alice["username"], task_id="seeds",
                                    task_name="Seeds fixture", status="success", timestamp=instant),
                    NotificationLog(id="receipt-foreign", owner=bob["username"], task_id="foreign",
                                    task_name="Foreign account fixture", status="error", timestamp=instant),
                ])
            summary = json.loads(cli("workflows", "notifications", "--json"))
            expected = summary["notifications"]
            assert not summary["has_more"]
            assert [row["id"] for row in expected] == ["receipt-a", "receipt-b"]
            assert all("body" not in row for row in expected)
            limited = json.loads(cli("workflows", "notifications", "--limit", "1", "--json"))
            assert limited == {"notifications": expected[:1], "has_more": True}
            log = web.get("/api/tasks/notification-logs?limit=1")
            assert log.status_code == 200 and log.headers["Cache-Control"] == "private, no-store"
            row, = log.json()["notifications"]
            assert row == {"id": expected[0]["id"], "task_id": expected[0]["workflow_id"],
                           "task_name": expected[0]["name"], "status": expected[0]["status"],
                           "timestamp": expected[0]["timestamp"], "body": "Private body for the orchard fixture."}
            with httpx.Client(base_url=endpoint, trust_env=False, timeout=5,
                              headers={"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}) as other:
                assert other.post("/api/auth/login", json=bob).status_code == 200
                other_log = other.get("/api/tasks/notification-logs").json()["notifications"]
                assert [item["id"] for item in other_log] == ["receipt-foreign"]
            if browser_view:
                result = subprocess.run(
                    [node, "--input-type=module", "--eval", _BROWSER_CASE], cwd=REPO,
                    capture_output=True, text=True, timeout=45, env={
                        **os.environ, "MNERYS_NOTIFICATION_FIXTURE": json.dumps({
                            "base": endpoint, "account": alice, "expected": expected,
                        }),
                    },
                )
                assert result.returncode == 0, result.stdout + result.stderr
            assert json.loads(cli("workflows", "notifications", "--json")) == summary
            with factory() as db:
                assert db.query(NotificationLog).count() == 3
        finally:
            engine.dispose()
