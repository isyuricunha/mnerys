import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from 'playwright';

test('private scheduled receipt renders only inside Mnerys without logging twice', async () => {
  const base = process.env.MNERYS_WEB_NOTICE_BROWSER_FIXTURE;
  assert.ok(base);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage();
    await page.addInitScript(() => {
      window.osNotices = 0;
      window.Notification = class {
        static permission = 'granted';
        constructor() { window.osNotices++; }
      };
    });
    const posted = [];
    page.on('request', request => {
      if (request.method() === 'POST' && request.url().includes('/notification-logs')) posted.push(request.url());
    });
    const checked = page.waitForResponse(r => r.url().includes('/api/tasks/notifications?in_app_receipts=1'));
    await page.goto(base);
    assert.equal((await checked).status(), 200);
    await page.locator('#toast .toast-message').getByText('Fixture reminder: A private note <for this workspace>.').waitFor();
    assert.equal(await page.evaluate(() => window.osNotices), 0);
    assert.equal(await page.locator('#toast .toast-message > *').count(), 0);
    assert.deepEqual(posted, []);
    const persisted = await page.request.get(base + '/api/tasks/notification-logs');
    const { notifications } = await persisted.json();
    assert.equal(notifications.length, 1);
    assert.equal(notifications[0].body, 'A private note <for this workspace>.');
  } finally {
    await browser.close();
  }
});

test('mobile Web form preserves the exact idempotency key after a lost response', async () => {
  const base = process.env.MNERYS_WEB_NOTICE_BROWSER_FIXTURE;
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage({viewport: {width: 360, height: 700}, timezoneId: 'America/Sao_Paulo'});
    const creates = [];
    await page.route('**/api/v1/workflows/reminders', async route => {
      if (route.request().method() !== 'POST') return route.continue();
      creates.push(route.request().postDataJSON());
      const server = await route.fetch();
      if (creates.length === 1) {
        assert.equal(server.status(), 201);
        return route.abort();
      }
      assert.equal(server.status(), 200);
      return route.fulfill({response: server});
    });

    await page.goto(base + '/reminders');
    await page.getByRole('button', {name: 'Private reminders'}).click();
    const dialog = page.getByRole('dialog', {name: 'Private reminders'});
    await dialog.getByRole('status').getByText('Reminders loaded.').waitFor();
    const box = await dialog.boundingBox();
    assert.ok(box && box.x >= 0 && box.x + box.width <= 360);
    await dialog.getByLabel('Title').fill('CLI and Web fixture');
    await dialog.getByLabel('Reminder text').fill('Same exact request.');
    const plan = await page.evaluate(() => {
      const raw = new Date(Date.now() + 2 * 3600_000);
      const pad = value => String(value).padStart(2, '0');
      const local = [raw.getFullYear(), pad(raw.getMonth() + 1), pad(raw.getDate())].join('-') +
        'T' + pad(raw.getHours()) + ':' + pad(raw.getMinutes());
      return {local, utc: new Date(local).toISOString()};
    });
    await dialog.getByLabel('Date and time on this device').fill(plan.local);
    const preview = await dialog.locator('#web-reminder-preview').textContent();
    assert.ok(preview.includes(plan.utc));
    await dialog.getByRole('button', {name: 'Schedule reminder'}).click();
    await dialog.getByText('Schedule not confirmed. Retry the exact request to avoid a duplicate.').waitFor();
    assert.equal(await dialog.getByLabel('Reminder text').isEnabled(), false);
    await dialog.getByRole('button', {name: 'Retry same request'}).click();
    await dialog.getByText(/Reminder scheduled for/).waitFor();
    assert.equal(creates.length, 2);
    assert.deepEqual(creates[0], creates[1]);
    assert.equal(creates[0].scheduled_at, plan.utc);
    await dialog.getByRole('button', {name: 'Cancel reminder: CLI and Web fixture'}).click();
    await dialog.getByText('Reminder cancelled.').waitFor();
    await dialog.getByText(/Cancelled ·/).waitFor();
    await page.keyboard.press('Escape');
    await dialog.waitFor({state: 'hidden'});
    await page.waitForFunction(() => document.activeElement?.id === 'overflow-plus-btn');
  } finally {
    await browser.close();
  }
});
