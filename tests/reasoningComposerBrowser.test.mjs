import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import test from 'node:test';
import { chromium } from 'playwright';

const base = process.env.MNERYS_REASONING_BROWSER_FIXTURE;
const run = promisify(execFile);
async function cli(level) {
  const command = ['-m', 'mnerys_cli', 'reasoning'];
  if (level) command.push(level);
  command.push('--json');
  const { stdout } = await run(process.env.MNERYS_REASONING_TEST_PYTHON, command);
  return JSON.parse(stdout).effort;
}

test('an already open composer re-reads the current CLI reasoning preference', { skip: !base }, async () => {
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
    await context.addCookies([{ name: 'fixture-owner', value: 'alice', url: base }]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    assert.equal(await cli('low'), 'low');
    await page.goto(base);
    await page.locator('#reasoning-effort-current').getByText('Low', { exact: true }).waitFor();
    assert.equal(await cli('max'), 'max');
    await page.locator('#reasoning-effort-btn').click();
    await page.getByRole('option', { name: 'Max', selected: true }).waitFor({ timeout: 3000 });
    const write = page.waitForResponse(response =>
      response.url().endsWith('/api/v1/reasoning') && response.request().method() === 'PUT');
    await page.getByRole('option', { name: 'Low', exact: true }).click();
    assert.equal((await write).status(), 200);
    assert.equal(await cli(), 'low');
    await page.locator('#reasoning-effort-current').getByText('Low', { exact: true }).waitFor();
    const gatewayReasoning = '**/api/v1/reasoning';
    await page.route(gatewayReasoning, route => route.abort(), { times: 1 });
    await page.locator('#reasoning-effort-btn').click();
    await page.getByRole('status').filter({ hasText: 'Reasoning preference unavailable' }).waitFor();
    assert.equal(await page.getByRole('option').count(), 0);
    await page.locator('#reasoning-effort-btn').click();

    assert.equal(await cli('medium'), 'medium');
    await page.locator('#reasoning-effort-btn').click();
    await page.getByRole('option', { name: 'Medium', selected: true }).waitFor();
    await page.route(gatewayReasoning, async route => {
      assert.equal(route.request().method(), 'PUT');
      await route.fulfill({ json: { effort: 'high' } });
    }, { times: 1 });
    await page.getByRole('option', { name: 'Max', exact: true }).click();
    await page.locator('#reasoning-effort-current').getByText('Unavailable', { exact: true }).waitFor();
    assert.equal(await cli(), 'medium');
    await page.locator('#toast').getByText('Gateway did not confirm', { exact: false }).waitFor();
    await page.locator('#reasoning-effort-btn').click();
    await page.getByRole('option', { name: 'Medium', selected: true }).waitFor();
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
