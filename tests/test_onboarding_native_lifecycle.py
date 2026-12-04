"""Signed-in browsers and the installed CLI share checklist revisions after restart."""
import json
import os
import shutil
import subprocess

import pytest

from tests.helpers.accounts import new_fixture_password
from tests.test_mcp_native_live import _native_app
from tests.test_mnerys_cli_live_gateway import REPO, live_env


_BROWSER = r"""
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const {base, account, compact, expected, actions} = JSON.parse(process.env.MNERYS_CHECKLIST_FIXTURE);
const endpoint = base + '/api/v1/onboarding';
const browser = await chromium.launch({
  headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
});
try {
  const context = await browser.newContext({
    viewport: compact ? {width: 360, height: 700} : {width: 1200, height: 780},
    reducedMotion: 'reduce', serviceWorkers: 'block',
  });
  await context.route('**/*', route => {
    const request = route.request();
    return new URL(request.url()).origin === base ? route.continue() : route.abort();
  });
  const signed = await context.request.post(base + '/api/auth/login', {
    headers: {Origin: base, 'Sec-Fetch-Site': 'same-origin'}, data: account,
  });
  assert.equal(signed.status(), 200);
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const patches = [];
  page.on('request', request => {
    if (request.url() === endpoint && request.method() === 'PATCH') patches.push(request.postDataJSON());
  });
  await page.goto(base, {waitUntil: 'domcontentloaded'});
  const open = async () => {
    if (compact) {
      await page.getByRole('button', {name: 'More tools', exact: true}).focus();
      await page.keyboard.press('Enter');
      await page.locator('#overflow-onboarding-btn').focus();
      await page.keyboard.press('Enter');
    } else {
      await page.locator('#welcome-onboarding-btn').click();
    }
  };
  const dialog = page.getByRole('dialog', {name: 'Setup checklist'});
  assert.equal(await dialog.count(), 0, 'onboarding is not mandatory at login');
  await open();
  const status = dialog.locator('#onboarding-status');
  await status.getByText(expected, {exact: true}).waitFor();
  assert.deepEqual(patches, []);
  for (const {name, receipt, payload, step} of actions) {
    if (step) await dialog.getByLabel('Step to review').selectOption(step);
    await dialog.getByRole('button', {name, exact: true}).click();
    await status.getByText(receipt, {exact: true}).waitFor();
    assert.deepEqual(patches.at(-1), payload);
  }
  const observed = await status.textContent();
  await page.keyboard.press('Escape');
  await dialog.waitFor({state: 'hidden'});
  await open();
  await status.getByText(observed, {exact: true}).waitFor();
  assert.deepEqual(patches, actions.map(x => x.payload), 'opening and reopening makes no write');
} finally {
  await browser.close();
}
"""


def test_native_checklist_handoff_isolates_accounts_and_survives_restart(live_env, tmp_path):
    node = shutil.which("node")
    if not node or not (REPO / "node_modules/playwright").is_dir():
        pytest.skip("Chromium harness is not installed")
    owner = {"username": "checklist-owner", "password": new_fixture_password()}
    other = {"username": "checklist-other", "password": new_fixture_password()}
    data = tmp_path / "data"
    data.mkdir()
    entry = live_env["entry"]
    route = "/api/v1/onboarding"

    def observe(base, account, *, compact, expected, actions=()):
        result = subprocess.run(
            [node, "--input-type=module", "--eval", _BROWSER], cwd=REPO, timeout=40,
            text=True, capture_output=True, env={
                **os.environ,
                "MNERYS_CHECKLIST_FIXTURE": json.dumps({
                    "base": base, "account": account, "compact": compact,
                    "expected": expected, "actions": actions,
                }),
            },
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def command(cli, *args):
        return json.loads(cli("onboarding", *args, "--json"))

    def connect(cli, base, token):
        assert "verified" in cli("connect", "--endpoint", base, "--token-stdin", "--verify", secret=token)

    with _native_app(entry, tmp_path / "first", data_dir=data) as (web, cli, base):
        assert web.post("/api/auth/setup", json=owner).status_code == 200
        assert web.post("/api/auth/login", json=owner).status_code == 200
        assert web.post("/api/auth/users", json=other).status_code == 200
        grant = web.post("/api/tokens", data={"name": "Checklist fixture", "profile": "chat"})
        assert grant.status_code == 200
        token = grant.json()["token"]
        connect(cli, base, token)
        first = command(cli, "resume", "--expected-revision", "0")
        marked = command(cli, "review", "identity", "--expected-revision", str(first["revision"]))
        skipped = command(cli, "skip", "--expected-revision", str(marked["revision"]))
        assert skipped["status"] == "skipped"
        assert skipped["reviewed"] == ["identity"]
        n = skipped["revision"]
        observe(base, owner, compact=False, expected="Skipped for now · 1 of 6 reviewed", actions=[
            {"name": "Resume checklist", "payload": {"action": "resume", "revision": n},
             "receipt": "In progress · 1 of 6 reviewed"},
            {"name": "Mark step reviewed", "step": "memory",
             "payload": {"action": "review", "revision": n + 1, "step": "memory"},
             "receipt": "In progress · 2 of 6 reviewed"},
        ])
        midway = command(cli, "status")
        assert (midway["revision"], midway["reviewed"]) == (n + 2, ["identity", "memory"])
        assert web.get(route).json() == midway

    with _native_app(entry, tmp_path / "second", data_dir=data) as (web, cli, base):
        assert web.post("/api/auth/login", json=owner).status_code == 200
        connect(cli, base, token)
        assert command(cli, "status") == midway == web.get(route).json()
        observe(base, other, compact=True, expected="Not started · 0 of 6 reviewed")
        assert command(cli, "status") == midway
        observe(base, owner, compact=True, expected="In progress · 2 of 6 reviewed")
        assert command(cli, "status") == midway
        for step in midway["steps"]:
            if step not in midway["reviewed"]:
                midway = command(cli, "review", step, "--expected-revision", str(midway["revision"]))
        assert (midway["revision"], len(midway["reviewed"])) == (n + 6, 6)
        observe(base, owner, compact=True, expected="In progress · 6 of 6 reviewed", actions=[
            {"name": "Finish checklist", "payload": {"action": "finish", "revision": n + 6},
             "receipt": "Review complete · 6 of 6 reviewed"},
        ])
        completed = command(cli, "status")
        assert (completed["status"], completed["revision"]) == ("completed", n + 7)
        assert web.get(route).json() == completed
        assert web.get("/api/v1/models").json() == {"models": []}
