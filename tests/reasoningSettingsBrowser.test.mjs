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

async function expectSetting(page, state) {
  await page.waitForFunction(expected => {
    const select = document.getElementById('set-defaultReasoningEffortSelect');
    return select.value === expected && (expected ? !select.disabled : select.disabled);
  }, state, { timeout: 3000 });
}

test('reopening AI settings reflects CLI reasoning and ambiguous writes are not displayed as saved', { skip: !base }, async () => {
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.addCookies([{ name: 'fixture-owner', value: 'alice', url: base }]);
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    assert.equal(await cli('low'), 'low');
    await page.goto(base + '/settings-fixture');
    await page.evaluate(() => window.settingsModule.open('ai'));
    await expectSetting(page, 'low');
    await page.evaluate(() => window.settingsModule.close());
    await page.locator('#settings-modal').waitFor({ state: 'hidden' });

    assert.equal(await cli('high'), 'high');
    await page.evaluate(() => window.settingsModule.open('ai'));
    await expectSetting(page, 'high');

    const select = page.locator('#set-defaultReasoningEffortSelect');
    await select.waitFor({state: 'visible'});
    const [write] = await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/api/v1/reasoning')
        && response.request().method() === 'PUT', { timeout: 7000 }),
      select.selectOption('max'),
    ]);
    assert.equal(write.status(), 200);
    await expectSetting(page, 'max');
    assert.equal(await cli(), 'max');
    await page.evaluate(() => window.settingsModule.close());
    await page.locator('#settings-modal').waitFor({ state: 'hidden' });
    await page.route('**/api/v1/reasoning', route => route.abort(), { times: 1 });
    await page.evaluate(() => window.settingsModule.open('ai'));
    await expectSetting(page, '');
    await page.locator('#set-defaultReasoningEffortHelp').getByText('Preference unavailable', {exact: false}).waitFor();

    await page.evaluate(() => window.settingsModule.close());
    await page.locator('#settings-modal').waitFor({ state: 'hidden' });
    await page.evaluate(() => window.settingsModule.open('ai'));
    await expectSetting(page, 'max');
    await page.route('**/api/v1/reasoning', async route => {
      assert.equal(route.request().method(), 'PUT');
      await route.fulfill({ json: { effort: 'medium' } });
    }, { times: 1 });
    await select.selectOption('off');
    await expectSetting(page, '');
    await page.locator('#toast').getByText('Gateway did not confirm', { exact: false }).waitFor();
    assert.equal(await cli(), 'max');

    // Simulate a close that finishes via animationend, then reopen before the
    // old fallback deadline. It must not close the newly opened Settings.
    await page.clock.install();
    await page.evaluate(() => {
      const modal = document.getElementById('settings-modal');
      const content = modal.querySelector('.modal-content, .settings-modal-content');
      window.settingsModule.close();
      content.dispatchEvent(new AnimationEvent('animationend', { bubbles: true, animationName: 'modal-exit' }));
      window.settingsModule.open('ai');
    });
    await page.clock.runFor(300);
    assert.equal(await page.locator('#settings-modal').isVisible(), true);
    await page.evaluate(() => {
      window.settingsModule.close();
      window.settingsModule.open('ai');
    });
    await page.clock.runFor(300);
    assert.equal(await page.locator('#settings-modal').isVisible(), true);
  } finally {
    await browser.close();
  }
});
