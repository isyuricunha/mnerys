"""A CLI workflow link reopens the shared owner-scoped run summary in Web."""

from datetime import datetime
import json
import os
import shutil
import subprocess

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import ScheduledTask, TaskRun
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


_BROWSER_CASE = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const { base, account, url } = JSON.parse(process.env.MNERYS_WORKFLOW_HISTORY_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const width of [375, 1150]) {
    const context = await browser.newContext({ viewport: { width, height: 760 } });
    try {
      await context.route('**/*', route => new URL(route.request().url()).origin === base
        ? route.continue() : route.abort());
      const signed = await context.request.post(base + '/api/auth/login', {
        headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
      });
      assert.equal(signed.status(), 200);
      const page = await context.newPage();
      page.setDefaultTimeout(7000);
      const response = await page.goto(url, { waitUntil: 'load' });
      assert.equal(response.status(), 200);
      await page.getByRole('heading', { name: 'Workflow history' }).waitFor();
      await page.getByText('orchard-run', { exact: true }).waitFor();
      assert.equal(await page.getByText('recipes-run', { exact: true }).count(), 0);
      assert.equal(await page.locator('main time').count(), 2);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => document.activeElement.getAttribute('href')), '/tasks');
      assert.equal(await page.getByRole('button').count(), 0);
    } finally {
      await context.close();
    }
  }
} finally {
  await browser.close();
}
"""


@pytest.mark.parametrize("browser_view", (False, True), ids=("native-http", "chromium"))
def test_installed_cli_opens_exact_read_only_workflow_run_history(live_env, tmp_path, browser_view):
    node = shutil.which("node")
    if browser_view and (node is None or not (REPO / "node_modules/playwright").is_dir()):
        pytest.skip("Chromium harness is not installed")
    account = {"username": "fixture-workflow-owner", "password": "Workflow-Fixture-Only-71!"}
    other = {"username": "fixture-workflow-reader", "password": "Workflow-Reader-Only-71!"}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=account).status_code == 200
        assert web.post("/api/auth/login", json=account).status_code == 200
        issued = web.post("/api/tokens", data={"name": "Workflow fixture", "profile": "chat"})
        assert issued.status_code == 200 and issued.json()["scopes"] == ["chat"]
        token = issued.json()["token"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)
        assert web.post("/api/auth/users", json=other).status_code == 200

        engine = create_engine(f"sqlite:///{tmp_path / 'native' / 'app.db'}")
        factory = sessionmaker(bind=engine)
        instant = datetime(2090, 12, 3, 21, 6)
        try:
            with factory.begin() as db:
                for owner, identifier in (
                    (account["username"], "orchard"),
                    (account["username"], "seedlings"),
                    (other["username"], "recipes"),
                ):
                    db.add(ScheduledTask(
                        id=identifier, owner=owner, name=identifier, schedule="once",
                        next_run=instant, created_at=instant, status="paused",
                        prompt="Private fixture task text",
                    ))
                db.flush()
                for identifier in ("orchard", "recipes"):
                    db.add(TaskRun(id=identifier + "-run", task_id=identifier, started_at=instant,
                                   finished_at=instant, status="success", result="Private fixture result"))
            shared = "/workflows/orchard/runs"
            assert web.get(shared).status_code == 200
            assert web.get("/workflows/missing/runs").status_code == 404
            assert web.get("/workflows/recipes/runs").status_code == 404
            with httpx.Client(base_url=endpoint, trust_env=False, timeout=5) as guest:
                assert guest.get(shared, follow_redirects=False).status_code in (302, 303, 401)
                delegated = guest.get(shared, headers={"Authorization": f"Bearer {token}"})
                assert delegated.status_code in (302, 303, 401, 403)
            url = json.loads(cli("workflows", "link", "orchard", "--json"))["url"]
            assert url == endpoint + shared
            assert token not in url
            exact = json.loads(cli("workflows", "runs", "orchard", "--json"))["runs"]
            assert exact == [{
                "id": "orchard-run", "status": "success", "started_at": "2090-12-03T21:06:00Z",
                "finished_at": "2090-12-03T21:06:00Z",
            }]
            page = web.get(url)
            assert page.status_code == 200
            assert page.headers["Cache-Control"] == "private, no-store"
            assert page.headers["Referrer-Policy"] == "no-referrer"
            assert "<h1" in page.text and "Workflow history" in page.text
            assert "orchard-run" in page.text and "2090-12-03T21:06:00Z" in page.text
            assert "mnerys workflows runs orchard" in page.text
            assert not any(text in page.text for text in (
                token, "recipes-run", "Private fixture task text", "Private fixture result",
            ))
            empty = web.get("/workflows/seedlings/runs")
            assert empty.status_code == 200 and "No saved runs" in empty.text
            if browser_view:
                result = subprocess.run(
                    [node, "--input-type=module", "--eval", _BROWSER_CASE],
                    cwd=REPO, capture_output=True, text=True, timeout=45, env={
                        **os.environ, "MNERYS_WORKFLOW_HISTORY_FIXTURE": json.dumps({
                            "base": endpoint, "account": account, "url": url,
                        }),
                    },
                )
                assert result.returncode == 0, result.stdout + result.stderr
            with factory() as db:
                assert db.query(TaskRun).count() == 2
                assert db.query(ScheduledTask.status).distinct().all() == [("paused",)]
        finally:
            engine.dispose()
