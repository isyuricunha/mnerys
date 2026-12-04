"""A CLI workflow link reopens the shared owner-scoped run summary in Web."""

from datetime import datetime, timedelta
import json
import os
import shutil
import subprocess

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import ScheduledTask, TaskRun, TaskRunLease
from src import task_run_leases
from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


_BROWSER_CASE = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const { base, account, url, emptyUrl } = JSON.parse(process.env.MNERYS_WORKFLOW_HISTORY_FIXTURE);
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  for (const width of [320, 1150]) {
    const context = await browser.newContext({ viewport: { width, height: width === 320 ? 568 : 760 } });
    try {
      await context.route('**/*', route => new URL(route.request().url()).origin === base
        ? route.continue() : route.abort());
      const signed = await context.request.post(base + '/api/auth/login', {
        headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' }, data: account,
      });
      assert.equal(signed.status(), 200);
      const page = await context.newPage();
      page.setDefaultTimeout(7000);
      await page.goto(base + '/tasks', { waitUntil: 'domcontentloaded' });
      const tasks = page.locator('#tasks-modal');
      await tasks.getByRole('tab', { name: /^Tasks/ }).click();
      const paused = tasks.locator('#tasks-filter-chips').getByRole('button', { name: /^paused\s*\(/i });
      await paused.click();
      assert.equal(await tasks.locator('.task-card[data-id="seedlings"]').count(), 0);
      const openHistory = async () => {
        const card = tasks.locator('.task-card[data-id="orchard"]');
        await card.getByTitle('Actions', { exact: true }).click();
        await page.getByText('History', { exact: true }).click();
      };
      if (width === 320) {
        let release;
        const held = new Promise(resolve => { release = resolve; });
        const path = '**/api/tasks/orchard/runs?*';
        await page.route(path, async route => {
          await held;
          await route.continue();
        });
        const started = page.waitForRequest(request => request.url().includes('/api/tasks/orchard/runs?'));
        await openHistory();
        await started;
        await tasks.getByRole('tab', {name: /^Tasks/}).click();
        const late = page.waitForResponse(response => response.url().includes('/api/tasks/orchard/runs?'));
        release();
        await (await late).finished();
        await page.unroute(path);
        await tasks.getByRole('heading', {name: /Ongoing Tasks/}).waitFor();
        assert.equal(await page.getByRole('link', {name: 'Read-only history and CLI command'}).count(), 0);
      }
      await openHistory();
      const receipt = page.getByRole('link', { name: 'Read-only history and CLI command' });
      await receipt.waitFor();
      assert.equal(new URL(await receipt.getAttribute('href'), base).href, url);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
      await receipt.focus();
      const [response] = await Promise.all([page.waitForNavigation(), page.keyboard.press('Enter')]);
      assert.equal(response.status(), 200);
      await page.getByRole('heading', { name: 'Workflow history' }).waitFor();
      await page.getByText('Schedule: paused', { exact: true }).waitFor();
      await page.getByText('orchard-run', { exact: true }).waitFor();
      assert.equal(await page.getByText('recipes-run', { exact: true }).count(), 0);
      assert.equal(await page.locator('main time').count(), 2);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => document.activeElement.getAttribute('href')), '/tasks');
      assert.equal(await page.getByRole('button').count(), 0);

      if (width === 320) {
        assert.equal((await page.goto(emptyUrl, { waitUntil: 'domcontentloaded' })).status(), 200);
        const history = page.getByRole('main');
        await history.getByRole('heading', { name: 'Workflow history', exact: true }).waitFor();
        await history.getByText('No saved runs.', { exact: true }).waitFor();
        await history.getByText('Schedule: active', { exact: true }).waitFor();
        assert.equal(await history.getByRole('list').count(), 0);
        assert.equal(await history.getByRole('button').count(), 0);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
        const back = history.getByRole('link', { name: 'Back to tasks', exact: true });
        await page.keyboard.press('Tab');
        assert.ok(await back.evaluate(node => node === document.activeElement && node.matches(':focus-visible')));
        const [returned] = await Promise.all([page.waitForNavigation(), page.keyboard.press('Enter')]);
        assert.equal(returned.status(), 200);
        assert.equal(new URL(page.url()).pathname, '/tasks');
      }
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
    account = {"username": "fixture-workflow-owner", "password": new_fixture_password()}
    other = {"username": "fixture-workflow-reader", "password": new_fixture_password()}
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
                        next_run=instant,
                        created_at=instant + timedelta(seconds=1) if identifier == "seedlings" else instant,
                        status="active" if identifier == "seedlings" else "paused",
                        prompt="Private fixture task text",
                    ))
                db.flush()
                for identifier in ("orchard", "recipes"):
                    db.add(TaskRun(id=identifier + "-run", task_id=identifier, started_at=instant,
                                   finished_at=instant, status="success", result="Private fixture result"))
            unfiltered = json.loads(cli("workflows", "list", "--limit", "1", "--json"))
            assert [row["id"] for row in unfiltered["workflows"]] == ["seedlings"]
            paused = json.loads(cli("workflows", "list", "--status", "paused", "--limit", "1", "--json"))
            assert paused["status_filter"] == "paused" and paused["has_more"] is False
            assert [(row["id"], row["status"]) for row in paused["workflows"]] == [("orchard", "paused")]
            shared = "/workflows/orchard/runs"
            browser_history = web.get("/api/tasks/orchard/runs")
            assert browser_history.status_code == 200
            assert browser_history.headers["Cache-Control"] == "private, no-store"
            assert browser_history.json()["shared_history_url"] == shared
            assert web.get(shared).status_code == 200
            assert web.get("/workflows/missing/runs").status_code == 404
            assert web.get("/workflows/recipes/runs").status_code == 404
            assert web.get("/api/tasks/recipes/runs").status_code == 403
            with httpx.Client(base_url=endpoint, trust_env=False, timeout=5) as guest:
                assert guest.get(shared, follow_redirects=False).status_code in (302, 303, 401)
                delegated = guest.get(shared, headers={"Authorization": f"Bearer {token}"})
                assert delegated.status_code in (302, 303, 401, 403)
                delegated_history = guest.get(
                    "/api/tasks/orchard/runs", headers={"Authorization": f"Bearer {token}"},
                )
                if delegated_history.status_code == 200:
                    assert "shared_history_url" not in delegated_history.json()
                else:
                    assert delegated_history.status_code in (302, 303, 401, 403)
            url = json.loads(cli("workflows", "link", "orchard", "--json"))["url"]
            assert url == endpoint + shared
            assert token not in url
            exact = json.loads(cli("workflows", "runs", "orchard", "--json"))
            assert exact["schedule_state"] == {"status": "paused", "next_run": None}
            human = cli("workflows", "runs", "orchard")
            assert "Schedule: paused" in human
            assert "Started: 2090-12-03T21:06:00Z" in human
            assert "Finished: 2090-12-03T21:06:00Z" in human
            assert exact["runs"] == [{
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
            assert "Schedule: paused" in page.text
            assert not any(text in page.text for text in (
                token, "recipes-run", "Private fixture task text", "Private fixture result",
            ))
            empty = web.get("/workflows/seedlings/runs")
            assert empty.status_code == 200 and "No saved runs" in empty.text
            assert "Schedule: active" in empty.text and "2090-12-03T21:06:00Z" in empty.text
            assert json.loads(cli("workflows", "runs", "seedlings", "--json"))["schedule_state"] == {
                "status": "active", "next_run": "2090-12-03T21:06:00Z",
            }
            if browser_view:
                result = subprocess.run(
                    [node, "--input-type=module", "--eval", _BROWSER_CASE],
                    cwd=REPO, capture_output=True, text=True, timeout=45, env={
                        **os.environ, "MNERYS_WORKFLOW_HISTORY_FIXTURE": json.dumps({
                            "base": endpoint, "account": account, "url": url,
                            "emptyUrl": cli("workflows", "link", "seedlings").strip(),
                        }),
                    },
                )
                assert result.returncode == 0, result.stdout + result.stderr
            # A separate holder is deliberately paused: the real Web Gateway
            # must expose request acceptance, not invent confirmed cancellation.
            with factory.begin() as db:
                db.add(TaskRun(id="pending-run", task_id="orchard", started_at=instant + timedelta(seconds=1),
                               status="queued"))
                db.flush()
                task_run_leases.add_lease(db, "pending-run", "isolated-standby", None)
                task_run_leases.add_control(db, "pending-run", "isolated-standby")
            headers = {"Origin": endpoint, "Sec-Fetch-Site": "same-origin"}
            path = "/api/tasks/orchard/stop"
            args = {"run_id": "pending-run"}
            with httpx.Client(base_url=endpoint, trust_env=False, timeout=5) as paired:
                assert paired.post(path, params=args, headers=headers | {
                    "Authorization": f"Bearer {token}",
                }).status_code in (302, 303, 401, 403)
            requested = web.post(path, params=args, headers=headers)
            assert requested.status_code == 202
            assert requested.json() == {
                "ok": True, "task_id": "orchard", "run_id": "pending-run", "status": "stop_requested",
            }
            pending_page = web.get(url).text
            assert "Stop requested; waiting for the worker." in pending_page
            assert 'Queued <time datetime="2090-12-03T21:06:01Z">' in pending_page
            assert "Started not recorded" in pending_page
            pair = json.loads(cli("workflows", "runs", "orchard", "--json"))["runs"]
            assert [(row["id"], row["status"], row.get("stop_requested")) for row in pair] == [
                ("pending-run", "queued", True), ("orchard-run", "success", None),
            ]
            assert pair[0]["started_at"] is None and pair[0]["queued_at"] == "2090-12-03T21:06:01Z"
            terminal = cli("workflows", "runs", "orchard")
            assert "Stop requested; waiting for the worker." in terminal
            assert "Queued: 2090-12-03T21:06:01Z  Started: not recorded" in terminal
            # Expiry is a DB-clock fact, not evidence a stop happened.
            with factory.begin() as db:
                db.query(TaskRunLease).filter_by(run_id="pending-run").update({
                    TaskRunLease.expires_epoch: task_run_leases.db_epoch(db),
                }, synchronize_session=False)
            expired = json.loads(cli("workflows", "runs", "orchard", "--json"))["runs"][0]
            assert expired["status"] == "queued" and expired["worker_lease_expired"] is True
            assert expired["finished_at"] is None and "stop_requested" not in expired
            for rendered in (web.get(url).text, cli("workflows", "runs", "orchard")):
                assert "Worker lease expired; final outcome not confirmed." in rendered
                assert "Stop requested; waiting for the worker." not in rendered
            with factory() as db:
                fixture_ids = ("orchard", "seedlings", "recipes")
                assert db.query(TaskRun).filter(TaskRun.task_id.in_(fixture_ids)).count() == 3
                states = dict(db.query(ScheduledTask.id, ScheduledTask.status).filter(
                    ScheduledTask.id.in_(fixture_ids),
                ).all())
                assert states == {"orchard": "paused", "seedlings": "active", "recipes": "paused"}
        finally:
            engine.dispose()


def test_installed_cli_workflow_link_preserves_recent_run_limit(live_env, tmp_path):
    owner = {"username": "fixture-workflow-limit", "password": new_fixture_password()}
    with _native_app(live_env["entry"], tmp_path) as (web, cli, endpoint):
        assert web.post("/api/auth/setup", json=owner).status_code == 200
        assert web.post("/api/auth/login", json=owner).status_code == 200
        issued = web.post("/api/tokens", data={"name": "History fixture", "profile": "chat"})
        assert issued.status_code == 200
        token = issued.json()["token"]
        cli("connect", "--endpoint", endpoint, "--token-stdin", "--verify", secret=token)

        engine = create_engine(f"sqlite:///{tmp_path / 'native' / 'app.db'}")
        factory = sessionmaker(bind=engine)
        instant = datetime(2090, 12, 3, 21, 6)
        try:
            with factory.begin() as db:
                db.add(ScheduledTask(
                    id="orchard", owner=owner["username"], name="Orchard", schedule="once",
                    created_at=instant, status="paused", prompt="Private fixture task text",
                ))
                db.flush()
                for offset, run_id in enumerate(("older-receipt", "latest-receipt")):
                    timestamp = instant + timedelta(seconds=offset)
                    db.add(TaskRun(
                        id=run_id, task_id="orchard", started_at=timestamp, finished_at=timestamp,
                        status="success", result="Private fixture result",
                    ))
            recent = json.loads(cli("workflows", "runs", "orchard", "--limit", "1", "--json"))
            assert recent["has_more"] is True
            assert [row["id"] for row in recent["runs"]] == ["latest-receipt"]

            url = json.loads(cli("workflows", "link", "orchard", "--limit", "1", "--json"))["url"]
            assert url == endpoint + "/workflows/orchard/runs?limit=1"
            assert token not in url
            page = web.get(url)
            assert page.status_code == 200
            assert page.headers["Cache-Control"] == "private, no-store"
            assert "latest-receipt" in page.text and "older-receipt" not in page.text
            assert "mnerys workflows runs orchard --limit 1" in page.text
            assert "Showing only the latest 1 saved runs." in page.text
            assert "Private fixture result" not in page.text

            full_url = cli("workflows", "link", "orchard").strip()
            assert full_url == endpoint + "/workflows/orchard/runs"
            assert "older-receipt" in web.get(full_url).text
            with factory() as db:
                assert db.query(TaskRun).count() == 2
                assert db.get(ScheduledTask, "orchard").status == "paused"
        finally:
            engine.dispose()
