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
