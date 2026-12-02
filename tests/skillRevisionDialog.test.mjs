import assert from 'node:assert/strict';
import { test } from 'node:test';
import { chromium } from 'playwright';

const origin = process.env.MNERYS_SKILL_HISTORY_TEST_ORIGIN;
test('preview, restore conflict and valid draft restore on desktop and mobile', { skip: !origin }, async () => {
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
    args: ['--no-sandbox'],
  });
  try {
    const desktop = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await desktop.goto(origin);
    await desktop.getByRole('button', { name: 'Revision history' }).click();
    await desktop.getByText('Previewing saved Markdown.').waitFor();
    const preview = desktop.locator('[data-history-preview]');
    assert.match(await preview.textContent(), /Read <original> fixture/);
    assert.equal(await preview.locator('original').count(), 0);
    await desktop.keyboard.press('Escape');
    assert.equal(await desktop.locator('dialog[open]').count(), 0);
    assert.equal(await desktop.evaluate(() => document.activeElement.textContent), 'Revision history');
    await desktop.close();

    const mobile = await browser.newPage({ viewport: { width: 360, height: 640 }, isMobile: true });
    await mobile.goto(origin);
    await mobile.getByRole('button', { name: 'Revision history' }).click();
    await mobile.getByText('Previewing saved Markdown.').waitFor();
    assert.equal(await mobile.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    const bounds = await mobile.getByRole('dialog').boundingBox();
    assert.ok(bounds && bounds.x >= 0 && bounds.x + bounds.width <= 360);
    assert.equal((await mobile.request.post(`${origin}/fixture/edit`)).ok(), true);
    await mobile.getByRole('button', { name: 'Restore as draft' }).click();
    await mobile.getByText('This skill changed. Close and reopen history before restoring.').waitFor();
    assert.equal(await mobile.getByRole('button', { name: 'Restore as draft' }).isDisabled(), true);
    await mobile.getByRole('button', { name: 'Close', exact: true }).click();

    await mobile.getByRole('button', { name: 'Revision history' }).click();
    await mobile.getByText('Previewing saved Markdown.').waitFor();
    const select = mobile.getByLabel('Saved revision');
    await select.selectOption({ index: 1 });
    await mobile.getByText('Previewing saved Markdown.').waitFor();
    await mobile.getByRole('button', { name: 'Restore as draft' }).click();
    await mobile.getByText('Restored as draft').waitFor();
    const result = await mobile.request.get(`${origin}/api/skills/fixture`);
    const current = await result.json();
    assert.deepEqual(current.procedure, ['Read <original> fixture']);
    assert.equal(current.status, 'draft');
    assert.equal(current.audit_verdict, null);
    await mobile.close();
  } finally {
    await browser.close();
  }
});
