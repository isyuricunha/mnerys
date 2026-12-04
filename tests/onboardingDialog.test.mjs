import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import test from 'node:test';
import { chromium } from 'playwright';

const base = process.env.MNERYS_ONBOARDING_BROWSER_FIXTURE;
const python = process.env.MNERYS_ONBOARDING_TEST_PYTHON;
const endpoint = '/api/v1/onboarding';

function cli(...args) {
  return JSON.parse(execFileSync(python, ['-m', 'mnerys_cli', 'onboarding', ...args, '--json'], {encoding: 'utf8'}));
}

test('keyboard, mobile layout, and progress shared with the CLI', async () => {
  assert.ok(base && python, 'fixture origin and interpreter are required');
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage();
    await page.context().addCookies([{name: 'fixture-owner', value: 'alice', url: base}]);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(base);
    assert.equal(await page.getByRole('dialog').count(), 0, 'the checklist never blocks the welcome screen');
    await page.getByRole('button', {name: 'Setup checklist'}).focus();
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('dialog', {name: 'Setup checklist'});
    const status = dialog.getByRole('status');
    await status.getByText(/Not started/).waitFor();
    await dialog.getByRole('button', {name: 'Start checklist', exact: true}).click();
    await status.getByText(/In progress/).waitFor();
    const choice = dialog.getByLabel('Step to review');
    assert.equal(await choice.inputValue(), 'identity');
    await choice.selectOption('provider');
    await dialog.getByText(/Use \/setup to add a private provider/).waitFor();
    await dialog.getByRole('button', {name: 'Mark step reviewed'}).click();
    await dialog.getByText('Provider and model: reviewed').waitFor();
    const fromTerminal = cli('status');
    assert.deepEqual(fromTerminal.reviewed, ['provider']);
    assert.equal(await choice.inputValue(), 'identity');
    await dialog.getByRole('button', {name: 'Mark step reviewed'}).click();
    await dialog.getByText('Identity: reviewed').waitFor();
    const guarded = spawnSync(python, [
      '-m', 'mnerys_cli', 'onboarding', 'restart', '--expected-revision', String(fromTerminal.revision),
    ], {encoding: 'utf8', timeout: 5000});
    assert.equal(guarded.status, 1, guarded.stderr);
    assert.match(guarded.stderr, /Gateway error 409/);
    assert.deepEqual(cli('status').reviewed, ['identity', 'provider']);

    const posted = [];
    page.on('request', request => {
      if (request.url().endsWith(endpoint) && request.method() === 'PATCH') posted.push(request.postDataJSON());
    });
    const restart = dialog.getByRole('button', {name: 'Restart checklist'});
    const keep = dialog.getByRole('button', {name: 'Keep progress'});
    const clear = dialog.getByRole('button', {name: 'Clear marks and restart'});
    await restart.click();
    await page.waitForFunction(() => document.activeElement?.id === 'onboarding-restart-keep');
    await page.keyboard.press('Escape');
    await clear.waitFor({state: 'hidden'});
    await page.waitForFunction(() => document.activeElement?.id === 'onboarding-restart');
    await restart.click();
    await keep.click();
    assert.deepEqual(posted, [], 'opening and declining confirmation does not write');
    assert.deepEqual(cli('status').reviewed, ['identity', 'provider']);
    assert.equal(cli('skip').status, 'skipped');
    const update = page.waitForResponse(r => r.url().endsWith(endpoint) && r.request().method() === 'PATCH');
    await dialog.getByRole('button', {name: 'Mark step reviewed'}).click();
    assert.equal((await update).status(), 409, 'a stale browser cannot overwrite CLI progress');
    await status.getByText(/Updated from the server. Skipped for now/).waitFor();

    await page.keyboard.press('Escape');
    await dialog.waitFor({state: 'hidden'});
    await page.waitForFunction(() => document.activeElement?.id === 'welcome-onboarding-btn');
    await page.setViewportSize({width: 360, height: 700});
    await page.reload();
    await page.getByRole('button', {name: 'Setup checklist'}).click();
    await status.getByText(/Skipped for now/).waitFor();
    const box = await dialog.boundingBox();
    assert.ok(box && box.x >= 0 && box.x + box.width <= 360 && box.height <= 700);
    await dialog.getByRole('button', {name: 'Resume checklist'}).click();
    await status.getByText(/In progress/).waitFor();

    for (let i = 0; i < 4; i++) {
      const response = page.waitForResponse(r => r.url().endsWith(endpoint) && r.request().method() === 'PATCH');
      await dialog.getByRole('button', {name: 'Mark step reviewed'}).click();
      assert.equal((await response).status(), 200);
      await status.getByText(new RegExp(String(i + 3) + ' of 6 reviewed')).waitFor();
    }
    await dialog.getByRole('button', {name: 'Finish checklist'}).click();
    await status.getByText(/Review complete/).waitFor();
    assert.equal(cli().status, 'completed');
    const from = cli().revision;
    await restart.click();
    assert.equal(cli('restart').revision, from + 1);
    assert.deepEqual(cli('review', 'memory').reviewed, ['memory']);
    const staleRestart = page.waitForResponse(r => r.url().endsWith(endpoint) && r.request().method() === 'PATCH');
    await clear.click();
    assert.equal((await staleRestart).status(), 409);
    assert.deepEqual(posted.at(-1), {action: 'restart', revision: from});
    await status.getByText(/Updated from the server. In progress.*1 of 6 reviewed/).waitFor();
    assert.deepEqual(cli().reviewed, ['memory'], 'stale reset preserved the new CLI review');
    await restart.click();
    await clear.click();
    await status.getByText(/In progress.*0 of 6 reviewed/).waitFor();
    assert.deepEqual(cli().reviewed, []);

    // A saved write can succeed even if the browser loses its response.
    const reload = dialog.getByRole('button', {name: 'Reload progress'});
    const reads = [];
    const writesBeforeFailure = posted.length;
    let committed = false;
    let readsUnavailable = false;
    await page.route(base + endpoint, async route => {
      if (route.request().method() === 'GET') {
        reads.push(route.request().method());
        if (readsUnavailable) return route.fulfill({status: 503});
      }
      if (route.request().method() === 'PATCH' && !committed) {
        const saved = await route.fetch();
        assert.equal(saved.status(), 200, 'the real Gateway commits before its acknowledgement is lost');
        committed = true;
        return route.abort();
      }
      return route.continue();
    });
    await dialog.getByRole('button', {name: 'Mark step reviewed'}).click();
    await status.getByText('The change was not confirmed. Reload progress before retrying.').waitFor();
    await reload.waitFor({timeout: 1500});
    await page.waitForFunction(() => document.activeElement?.id === 'onboarding-reload');
    assert.deepEqual(cli().reviewed, ['identity']);
    await page.keyboard.press('Enter');
    await status.getByText(/In progress.*1 of 6 reviewed/).waitFor();
    await page.waitForFunction(() => document.activeElement?.id === 'onboarding-review', null, {timeout: 1500});
    assert.equal(posted.length, writesBeforeFailure + 1, 'reconciliation does not retry the write');
    assert.equal(reads.length, 1, 'reconciliation is one explicit read');

    await page.keyboard.press('Escape');
    await dialog.waitFor({state: 'hidden'});
    readsUnavailable = true;
    await page.getByRole('button', {name: 'Setup checklist'}).click();
    await status.getByText('The checklist could not be loaded.').waitFor();
    await reload.waitFor();
    const unavailableAgain = page.waitForResponse(response => response.url() === base + endpoint
      && response.request().method() === 'GET' && response.status() === 503);
    await reload.click();
    await unavailableAgain;
    await reload.waitFor();
    await page.waitForFunction(() => document.activeElement?.id === 'onboarding-reload', null, {timeout: 1500});
    readsUnavailable = false;
    await reload.click();
    await status.getByText(/In progress.*1 of 6 reviewed/).waitFor();
    assert.equal(posted.length, writesBeforeFailure + 1, 'read recovery never changes progress');
    assert.equal(reads.length, 4, 'failed load stays idle until the user retries');
    assert.deepEqual(errors, []);

    // An accepted write may still be waiting for a response while the user
    // navigates the dialog. Do not move focus away from a different control.
    await page.unroute(base + endpoint);
    let acknowledge, reached;
    const release = new Promise(resolve => { acknowledge = resolve; });
    const awaitingResponse = new Promise(resolve => { reached = resolve; });
    await page.route(base + endpoint, async route => {
      if (route.request().method() !== 'PATCH') return route.continue();
      const result = await route.fetch();
      reached(result.status());
      await release;
      await route.fulfill({response: result});
    });
    try {
      const review = dialog.getByRole('button', {name: 'Mark step reviewed'});
      await review.focus();
      await page.keyboard.press('Enter');
      assert.equal(await awaitingResponse, 200);
      assert.deepEqual(cli().reviewed, ['identity', 'language']);
      await dialog.getByRole('button', {name: 'Close', exact: true}).focus();
    } finally {
      acknowledge();
    }
    await status.getByText(/In progress.*2 of 6 reviewed/).waitFor();
    assert.equal(await dialog.getByRole('button', {name: 'Mark step reviewed'}).isEnabled(), true);
    assert.equal(await page.evaluate(() => document.activeElement?.id), 'onboarding-close');
    assert.equal(posted.length, writesBeforeFailure + 2, 'only the explicit review writes again');
    await page.keyboard.press('Enter');
    await dialog.waitFor({state: 'hidden'});

    // An HTTP 200 with a well-formed but contradictory receipt is not proof
    // of the requested transition, even when its revision has advanced.
    await page.unroute(base + endpoint);
    await page.getByRole('button', {name: 'Setup checklist'}).click();
    await status.getByText(/In progress.*2 of 6 reviewed/).waitFor();
    const beforeSkip = cli();
    const priorWrites = posted.length;
    await page.route(base + endpoint, async route => {
      if (route.request().method() !== 'PATCH') return route.continue();
      const saved = await route.fetch();
      assert.equal(saved.status(), 200);
      const body = await saved.json();
      assert.equal(body.status, 'skipped');
      assert.equal(body.revision, beforeSkip.revision + 1);
      await route.fulfill({response: saved, json: {...body, status: 'in_progress'}});
    });
    await dialog.getByRole('button', {name: 'Skip for now'}).click();
    await status.getByText('The change was not confirmed. Reload progress before retrying.').waitFor({timeout: 1500});
    assert.equal(await dialog.getByRole('button', {name: 'Mark step reviewed'}).count(), 0);
    assert.equal(cli().status, 'skipped');
    await reload.click();
    await status.getByText(/Skipped for now.*2 of 6 reviewed/).waitFor();
    assert.equal(posted.length, priorWrites + 1, 'reconciliation reads without resending skip');

    const guest = await browser.newPage({viewport: {width: 360, height: 700}});
    await guest.goto(base);
    await guest.getByRole('button', {name: 'Setup checklist'}).click();
    await guest.getByText('Sign in to keep checklist progress across clients.').waitFor();
    assert.equal(await guest.getByRole('button', {name: 'Start checklist', exact: true}).isEnabled(), false);
  } finally {
    await browser.close();
  }
});
