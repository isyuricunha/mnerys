import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from 'playwright';

const origin = process.env.MNERYS_TELEGRAM_BROWSER_TEST_ORIGIN;
test('Browser links and unlinks Telegram without retaining codes', {skip: !origin, timeout: 40000}, async () => {
  const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH});
  try {
    for (const width of [1280, 360]) {
      const page = await browser.newPage({viewport: {width, height: 760}, isMobile: width === 360});
      const errors = [];
      page.on('pageerror', error => errors.push(error));
      await page.request.post(origin + '/fixture/ready?mark_ready=false');
      await page.goto(origin);
      const entrance = page.locator('#overflow-telegram-btn');
      await entrance.click();
      const modal = page.getByRole('dialog', {name: 'Link Telegram'});
      await modal.getByText('The Telegram connector is not enabled or ready.').waitFor();
      assert.equal(await modal.getByRole('button', {name: 'Create pairing link'}).isEnabled(), false);
      await modal.getByRole('button', {name: 'Close'}).click();
      await page.request.post(origin + '/fixture/ready');
      await entrance.click();
      await modal.getByText('No Telegram chats linked.').waitFor();
      const bounds = await modal.boundingBox();
      assert.ok(bounds.x >= 0 && bounds.width <= width && bounds.height <= 760);
      await modal.getByRole('button', {name: 'Create pairing link'}).click();
      await modal.getByText('Pairing link ready. Do not share it.').waitFor();
      const open = modal.getByRole('link', {name: 'Open Telegram'});
      assert.equal(await open.getAttribute('referrerpolicy'), 'no-referrer');
      const external = new URL(await open.getAttribute('href'));
      assert.equal(external.origin, 'https://t.me');
      const start = external.searchParams.get('start');
      assert.match(start, /^[A-Za-z0-9_-]{43}$/);
      const claimed = await page.request.post(origin + '/fixture/claim', {data: {actor: width + 2000, code: start}});
      assert.equal(claimed.status(), 200);
      const verifier = (await claimed.json()).verification_code;
      const field = modal.getByLabel('Verification code');
      await field.fill('xxxxxxxxxxxx');
      await modal.getByRole('button', {name: 'Confirm pairing'}).click();
      await modal.getByText('The request could not be applied.', {exact: false}).waitFor();
      assert.equal(await field.inputValue(), '');
      await field.fill(verifier);
      await modal.getByRole('button', {name: 'Confirm pairing'}).click();
      await modal.getByText('Telegram linked to this conversation.').waitFor();
      assert.equal(await open.count(), 0);
      assert.equal(await page.locator('#telegram-link-deep-link').getAttribute('href'), null);
      const persistedSecrets = await page.evaluate(() => JSON.stringify({local: {...localStorage}, session: {...sessionStorage}}));
      assert.ok(!persistedSecrets.includes(start) && !persistedSecrets.includes(verifier));
      page.once('dialog', prompt => prompt.accept());
      await modal.getByRole('button', {name: 'Unlink chat ' + (width + 2000)}).click();
      await modal.getByText('Telegram chat unlinked.').waitFor();
      await modal.getByText('No Telegram chats linked.').waitFor();
      await page.keyboard.press('Escape');
      assert.equal(await modal.isVisible(), false);
      assert.equal(await page.evaluate(() => document.activeElement.id), 'overflow-plus-btn');
      assert.deepEqual(errors, []);
      await page.close();
    }
  } finally {
    await browser.close();
  }
});
