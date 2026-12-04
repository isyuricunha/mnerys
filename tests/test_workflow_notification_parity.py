"""The installed terminal clients and signed-in Web agree on saved receipt metadata."""
from datetime import datetime
import json
import os
import shutil
import subprocess
import time

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Document, NotificationLog
from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env
from tests.test_mnerys_tui_packaged_live import install_tui_wheel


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


_TUI_CASE = """
import asyncio
import json
import os
from pathlib import Path
import sys

import mnerys_cli
from mnerys_cli.async_client import AsyncGatewayClient
from mnerys_cli.tui.app import MnerysTui
from mnerys_cli.tui.chat import ChatInput, ChatScreen

assert Path(mnerys_cli.__file__).is_relative_to(Path(sys.prefix))


async def wait_until(predicate, phase):
    try:
        async with asyncio.timeout(6):
            while not predicate():
                await asyncio.sleep(0.02)
    except TimeoutError:
        raise AssertionError("Packaged TUI did not reach " + phase) from None


def focused_chat(screen):
    # Textual can select the screen before composing its children. Until a
    # composer actually has focus, keep waiting rather than querying for it.
    focused = screen.focused if isinstance(screen, ChatScreen) else None
    return isinstance(focused, ChatInput) and focused.has_focus


async def main():
    endpoint = os.environ["MNERYS_RECEIPT_ENDPOINT"]
    expected = json.loads(os.environ["MNERYS_RECEIPT_ROWS"])
    async with AsyncGatewayClient(endpoint, sys.stdin.readline().strip()) as client:
        app = MnerysTui(client, endpoint)
        async with app.run_test(size=(84, 24)) as pilot:
            await wait_until(lambda: focused_chat(app.screen), "focused conversation composer")
            original = app.screen
            assert original.session_id == os.environ["MNERYS_RECEIPT_SESSION"]
            await pilot.press("f7")
            def receipt_rows():
                rows = list(app.screen.query("#receipt-rows"))
                return str(rows[0].render()).splitlines() if rows else []

            await wait_until(lambda: len(receipt_rows()) == len(expected),
                             "saved workflow receipts")
            actual = receipt_rows()
            assert actual == [
                " · ".join((row["name"], row["status"], row["timestamp"])) for row in expected
            ]
            await pilot.press("escape")
            await wait_until(lambda: app.screen is original and focused_chat(original), "composer restored")


asyncio.run(main())
"""


@pytest.mark.parametrize("browser_view", [False, True], ids=["native-http", "chromium"])
def test_native_web_and_installed_terminal_share_stable_history(live_env, tmp_path, browser_view):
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
            model = web.post("/api/model-endpoints", data={
                "name": "Inert receipt fixture", "base_url": "http://127.0.0.1:9/v1",
                "endpoint_kind": "local", "skip_probe": "true", "container_local": "true",
                "shared": "false", "pinned_models": '["receipt-fixture-model"]',
            })
            assert model.status_code == 200
            created = web.post("/api/v1/sessions", json={
                "name": "Read-only receipt fixture", "endpoint_id": model.json()["id"],
                "model": "receipt-fixture-model",
            })
            assert created.status_code == 201
            session_url = f"/api/v1/sessions/{created.json()['session_id']}"
            before = web.get(session_url).json()
            python = install_tui_wheel(live_env, tmp_path)
            env = {**os.environ, "MNERYS_RECEIPT_ENDPOINT": endpoint,
                   "MNERYS_RECEIPT_SESSION": created.json()["session_id"],
                   "MNERYS_RECEIPT_ROWS": json.dumps(expected)}
            env.pop("PYTHONPATH", None)
            result = subprocess.run(
                [str(python), "-I", "-c", _TUI_CASE], cwd=tmp_path,
                input=token.json()["token"] + "\n", capture_output=True, text=True,
                timeout=30, env=env,
            )
            assert token.json()["token"] not in result.stdout + result.stderr
            assert result.returncode == 0, result.stdout + result.stderr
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
            assert web.get(session_url).json() == before
            assert json.loads(cli("workflows", "notifications", "--json")) == summary
            with factory() as db:
                assert db.query(NotificationLog).count() == 3
        finally:
            engine.dispose()



_ACTION_BROWSER_CASE = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const { base, owner, other, name, body, taskId } = JSON.parse(process.env.MNERYS_ACTION_NOTICE_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
const noticePoll = response => new URL(response.url()).pathname === '/api/tasks/notifications';
async function openAs(account) {
  const context = await browser.newContext({ viewport: { width: 1150, height: 760 } });
  await context.route('**/*', route => new URL(route.request().url()).origin === base
    ? route.continue() : route.abort());
  const signed = await context.request.post(base + '/api/auth/login', {
    headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
  });
  assert.equal(signed.status(), 200);
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const repeatedLogs = [];
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/tasks/notification-logs') {
      const record = request.postDataJSON();
      if (record?.body?.includes(body)) repeatedLogs.push(record.body);
    }
  });
  const poll = page.waitForResponse(noticePoll);
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  const response = await poll;
  assert.equal(response.status(), 200);
  return { context, page, repeatedLogs, notes: (await response.json()).notifications };
}
try {
  const foreign = await openAs(other);
  assert.deepEqual(foreign.notes, []);
  assert.equal(await foreign.page.getByText(name + ': ' + body, {exact: true}).count(), 0);
  const foreignLog = await foreign.context.request.get(base + '/api/tasks/notification-logs');
  assert.equal(foreignLog.status(), 200);
  assert.deepEqual((await foreignLog.json()).notifications, []);
  await foreign.context.close();

  const mine = await openAs(owner);
  assert.notEqual(await mine.page.evaluate(() => Notification.permission), 'granted');
  const [notice] = mine.notes;
  assert.equal(mine.notes.length, 1);
  assert.equal(notice.task_id, taskId);
  assert.equal(notice.task_name, name);
  assert.equal(notice.body, body);
  const toast = mine.page.locator('#toast.show .toast-message').filter({hasText: name + ': ' + body});
  await toast.waitFor();
  assert.equal(await toast.textContent(), name + ': ' + body);
  const repoll = mine.page.waitForResponse(noticePoll);
  await mine.page.reload({ waitUntil: 'domcontentloaded' });
  const nextResponse = await repoll;
  assert.equal(nextResponse.status(), 200);
  assert.deepEqual((await nextResponse.json()).notifications, []);
  assert.equal(await toast.count(), 0);
  assert.deepEqual(mine.repeatedLogs, [], 'rendering the saved receipt must not log another copy');

  const history = await mine.context.request.get(base + '/api/tasks/notification-logs');
  assert.equal(history.status(), 200);
  assert.deepEqual((await history.json()).notifications.map(row => [row.task_id, row.body]), [[taskId, body]]);
  await mine.context.close();
} finally {
  await browser.close();
}
"""


def test_configured_action_displays_once_without_duplicating_the_saved_receipt(live_env, tmp_path):
    node = shutil.which("node")
    if node is None or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")
    owner = {"username": "action-notice-owner", "password": new_fixture_password()}
    other = {"username": "action-notice-reader", "password": new_fixture_password()}
    name = "Discard empty fixture document"
    body = "Removed 1 of 1: Orchard empty fixture (empty) · 0 kept"
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=owner).status_code == 200
        assert web.post("/api/auth/login", json=owner).status_code == 200
        assert web.post("/api/auth/users", json=other).status_code == 200
        grant = web.post("/api/tokens", data={"name": "Action receipt fixture", "profile": "chat"})
        assert grant.status_code == 200
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=grant.json()["token"])

        # The built-in tidy action operates only on one deliberately empty,
        # aged synthetic document in this test's private SQLite database.
        engine = create_engine(f"sqlite:///{tmp_path / 'native' / 'app.db'}")
        try:
            with sessionmaker(bind=engine).begin() as db:
                db.add(Document(id="empty-notice-fixture", title="Orchard empty fixture",
                                owner=owner["username"], current_content="",
                                created_at=datetime(2000, 1, 1)))
        finally:
            engine.dispose()
        response = web.post("/api/tasks", json={
            "name": name, "task_type": "action", "action": "tidy_documents",
            "schedule": "daily", "output_target": "notification", "notifications_enabled": True,
        })
        assert response.status_code == 200
        task_id = response.json()["id"]
        assert web.post(f"/api/tasks/{task_id}/run").status_code == 200

        # Foreground HTTP requests can suspend a scheduler run. Observe the
        # SQLite receipt directly until the manually triggered action settles.
        engine = create_engine(f"sqlite:///{tmp_path / 'native' / 'app.db'}")
        try:
            factory = sessionmaker(bind=engine)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with factory() as db:
                    if db.query(NotificationLog).filter_by(task_id=task_id).count():
                        break
                time.sleep(0.05)
            else:
                pytest.fail("The local action did not persist a notification receipt")
        finally:
            engine.dispose()
        rows = web.get("/api/tasks/notification-logs").json()["notifications"]
        receipt, = rows
        assert (receipt["task_id"], receipt["status"], receipt["body"]) == (task_id, "success", body)
        rows = web.get(f"/api/tasks/{task_id}/runs").json()["runs"]
        assert len(rows) == 1 and rows[0]["status"] == "success"

        data = {"base": endpoint, "owner": owner, "other": other, "name": name, "body": body,
                "taskId": task_id}
        result = subprocess.run(
            [node, "--input-type=module", "--eval", _ACTION_BROWSER_CASE], cwd=REPO,
            capture_output=True, text=True, timeout=45,
            env={**os.environ, "MNERYS_ACTION_NOTICE_FIXTURE": json.dumps(data)},
        )
        assert not any(account["password"] in result.stdout + result.stderr for account in (owner, other))
        assert result.returncode == 0, result.stdout + result.stderr

        expected = {"id": receipt["id"], "workflow_id": task_id, "name": name,
                    "status": "success", "timestamp": receipt["timestamp"]}
        for _ in range(2):
            summary = cli("workflows", "notifications", "--json")
            assert body not in summary
            assert json.loads(summary) == {"notifications": [expected], "has_more": False}
        assert web.get("/api/tasks/notification-logs").json()["notifications"] == [receipt]
