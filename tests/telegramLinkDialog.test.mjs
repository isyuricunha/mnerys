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
      await field.press('Enter');
      await modal.getByText('The request could not be applied.', {exact: false}).waitFor();
      assert.equal(await field.inputValue(), '');
      await page.waitForFunction(() => document.activeElement?.id === 'telegram-link-code',
                                 undefined, {timeout: 1500});
      await page.keyboard.type(verifier);
      await page.keyboard.press('Enter');
      await modal.getByText('Telegram linked to this conversation.').waitFor();
      assert.equal(await open.count(), 0);
      assert.equal(await page.locator('#telegram-link-deep-link').getAttribute('href'), null);
      const persistedSecrets = await page.evaluate(() => JSON.stringify({local: {...localStorage}, session: {...sessionStorage}}));
      assert.ok(!persistedSecrets.includes(start) && !persistedSecrets.includes(verifier));
      await modal.getByRole('button', {name: 'Close'}).click();
      assert.equal((await page.request.post(origin + '/fixture/archive?value=true')).status(), 200);
      await entrance.click();
      await modal.getByText('Paused: linked conversation is archived.', {exact: false}).waitFor();
      assert.equal(await modal.getByRole('button', {name: 'Create pairing link'}).isEnabled(), false);
      assert.equal(await modal.getByRole('button', {name: 'Unlink chat ' + (width + 2000)}).isEnabled(), true);
      await modal.getByRole('button', {name: 'Close'}).click();
      assert.equal((await page.request.post(origin + '/fixture/archive?value=false')).status(), 200);
      await entrance.click();
      await modal.getByText('Chat ' + (width + 2000) + ' · This conversation', {exact: true}).waitFor();
      assert.equal(await modal.getByRole('button', {name: 'Create pairing link'}).isEnabled(), true);
      await modal.getByRole('button', {name: 'Close'}).click();
      const previousReviews = (await (await page.request.get(origin + '/fixture/reviews')).json()).length;
      await page.getByText('Review on Telegram', {exact: true}).click();
      const picker = page.getByLabel('Private Telegram chat');
      await picker.waitFor();
      assert.equal((await (await page.request.get(origin + '/fixture/reviews')).json()).length, previousReviews);
      const send = page.getByRole('button', {name: 'Send this exact review'});
      assert.equal(await send.isEnabled(), false);
      await picker.selectOption({label: 'Chat ' + (width + 2000)});
      await send.click();
      await page.getByText('Review sent.', {exact: false}).waitFor();
      assert.equal(await send.isEnabled(), false);
      const postedReviews = await (await page.request.get(origin + '/fixture/reviews')).json();
      assert.equal(postedReviews.length, previousReviews + 1);
      assert.equal(postedReviews.at(-1).chat_id, width + 2000);
      assert.equal(postedReviews.at(-1).approval_id, 'a'.repeat(43));
      assert.ok(!JSON.stringify(postedReviews).includes('Synthetic Notes input'));
      await entrance.click();
      page.once('dialog', prompt => prompt.accept());
      await modal.getByRole('button', {name: 'Unlink chat ' + (width + 2000)}).click();
      await modal.getByText('Telegram chat unlinked.').waitFor();
      await modal.getByText('No Telegram chats linked.').waitFor();
      await page.keyboard.press('Escape');
      await modal.waitFor({state: 'hidden'});
      // Native closure restores the opening button immediately; Mnerys
      // moves focus to More tools when the dialog's close event is delivered.
      await page.waitForFunction(() => document.activeElement?.id === 'overflow-plus-btn',
                                 undefined, {timeout: 5000});
      assert.equal(await page.evaluate(() => document.activeElement.id), 'overflow-plus-btn');
      assert.deepEqual(errors, []);
      await page.close();
    }
  } finally {
    await browser.close();
  }
});
