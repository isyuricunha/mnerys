import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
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
    await dialog.getByRole('button', {name: 'Start checklist'}).click();
    await status.getByText(/In progress/).waitFor();
    await dialog.getByRole('button', {name: 'Mark next step reviewed'}).click();
    await dialog.getByText('Identity: reviewed').waitFor();

    assert.deepEqual(cli('status').reviewed, ['identity']);
    assert.equal(cli('skip').status, 'skipped');
    const update = page.waitForResponse(r => r.url().endsWith(endpoint) && r.request().method() === 'PATCH');
    await dialog.getByRole('button', {name: 'Mark next step reviewed'}).click();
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

    for (let i = 0; i < 5; i++) {
      const response = page.waitForResponse(r => r.url().endsWith(endpoint) && r.request().method() === 'PATCH');
      await dialog.getByRole('button', {name: 'Mark next step reviewed'}).click();
      assert.equal((await response).status(), 200);
      await status.getByText(new RegExp(String(i + 2) + ' of 6 reviewed')).waitFor();
    }
    await dialog.getByRole('button', {name: 'Finish checklist'}).click();
    await status.getByText(/Review complete/).waitFor();
    assert.equal(cli().status, 'completed');
    assert.deepEqual(errors, []);

    const guest = await browser.newPage({viewport: {width: 360, height: 700}});
    await guest.goto(base);
    await guest.getByRole('button', {name: 'Setup checklist'}).click();
    await guest.getByText('Sign in to keep checklist progress across clients.').waitFor();
    assert.equal(await guest.getByRole('button', {name: 'Start checklist'}).isEnabled(), false);
  } finally {
    await browser.close();
  }
});
