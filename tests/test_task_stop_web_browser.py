"""Chromium verifies the Tasks UI sends and requires the exact stop receipt."""
from datetime import datetime
import json
import os
import shutil
import subprocess

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import ScheduledTask, TaskRun
from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


_BROWSER = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';
const { endpoint, account, runId } = JSON.parse(process.env.MNERYS_STOP_RUN_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  const context = await browser.newContext();
  await context.route('**/*', route => new URL(route.request().url()).origin === endpoint
    ? route.continue() : route.abort());
  assert.equal((await context.request.post(endpoint + '/api/auth/login', {
    headers: { Origin: endpoint, 'Sec-Fetch-Site': 'same-origin' }, data: account,
  })).status(), 200);
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const writes = [];
  let releasePending;
  const holdPending = new Promise(resolve => { releasePending = resolve; });
  await page.route('**/api/tasks/orchard/stop**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    assert.equal(request.method(), 'POST');
    assert.equal(url.searchParams.get('run_id'), runId);
    writes.push(url.pathname);
    if (writes.length === 2) await holdPending;
    return route.fulfill({ status: writes.length === 2 ? 202 : 200, json: {
      ok: true, task_id: 'orchard',
      run_id: writes.length === 1 ? 'unrelated-receipt' : runId,
      status: writes.length === 2 ? 'stop_requested' : 'aborted',
    } });
  });
  const isCompletedFeed = (request) => {
    const url = new URL(request.url());
    return url.pathname === '/api/tasks/runs/recent' && url.searchParams.get('max_result_chars') === '10000';
  };
  let releaseCompleted;
  const holdCompleted = new Promise(resolve => { releaseCompleted = resolve; });
  await page.route('**/api/tasks/runs/recent?*', async route => {
    if (isCompletedFeed(route.request())) await holdCompleted;
    await route.continue();
  });
  const opening = page.waitForRequest(isCompletedFeed);
  await page.goto(endpoint + '/tasks', { waitUntil: 'domcontentloaded' });
  await opening;
  const tasks = page.locator('#tasks-modal');
  const activity = tasks.getByRole('tab', { name: /^Activity/ });
  await activity.click();
  const row = tasks.locator('.task-log-row').filter({ hasText: 'Orchard stop fixture' });
  const stop = row.getByRole('button', { name: 'Stop this run' });
  try {
    await stop.waitFor({ state: 'visible' });
    const slow = page.waitForResponse(response => isCompletedFeed(response.request()));
    releaseCompleted();
    assert.equal(await (await slow).finished(), null);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await activity.getAttribute('aria-selected'), 'true');
  } finally {
    releaseCompleted();
  }
  await stop.click();
  await page.getByText('The server did not confirm stopping this run', { exact: true }).waitFor();
  assert.equal(await page.getByText('Task run stopped', { exact: true }).count(), 0);
  await stop.click();
  const taskList = tasks.locator('.tasks-tab[data-tab="tasks"]');
  await taskList.click();
  try {
    await tasks.locator('.task-card[data-id="orchard"]').waitFor({ state: 'visible' });
  } finally {
    releasePending();
  }
  await page.getByText('Stop requested; waiting for the worker.', { exact: true }).waitFor();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.getByText('Task run stopped', { exact: true }).count(), 0);
  assert.equal(await taskList.getAttribute('aria-selected'), 'true');
  assert.equal(await tasks.locator('.task-card[data-id="orchard"]').isVisible(), true,
    'the late stop receipt must not replace the selected Tasks tab with Activity');
  await activity.click();
  await stop.click();
  await page.getByText('Task run stopped', { exact: true }).waitFor();
  assert.equal(writes.length, 3);
} finally {
  await browser.close();
}
"""


def test_web_distinguishes_mismatched_pending_and_confirmed_stops(live_env, tmp_path):
    node = shutil.which("node")
    if node is None or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")

    account = {"username": "stop-fixture-owner", "password": new_fixture_password()}
    run_id = "4a35fc0b-86d5-47d8-95b9-2885155f3a49"
    with _native_app(live_env["entry"], tmp_path) as (http, _cli, endpoint):
        assert http.post("/api/auth/setup", json=account).status_code == 200
        engine = create_engine(f"sqlite:///{tmp_path / 'native' / 'app.db'}")
        factory = sessionmaker(bind=engine)
        try:
            with factory.begin() as db:
                db.add(ScheduledTask(id="orchard", owner=account["username"], name="Orchard stop fixture",
                                     task_type="llm", status="active"))
                db.flush()
                db.add(TaskRun(id=run_id, task_id="orchard", status="queued", started_at=datetime.now()))
            checked = subprocess.run(
                [node, "--input-type=module", "--eval", _BROWSER], cwd=REPO,
                text=True, capture_output=True, timeout=35,
                env={**os.environ, "MNERYS_STOP_RUN_FIXTURE": json.dumps({
                    "endpoint": endpoint, "account": account, "runId": run_id,
                })},
            )
            assert checked.returncode == 0, checked.stdout + checked.stderr
            with factory() as db:
                assert db.get(TaskRun, run_id).status == "queued"
        finally:
            engine.dispose()
