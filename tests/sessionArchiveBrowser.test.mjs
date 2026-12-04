import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from 'playwright';

const base = process.env.MNERYS_ARCHIVE_TEST_ORIGIN;
const mobile = process.env.MNERYS_ARCHIVE_TEST_MOBILE === '1';
test('restoring archived chats reports rejected items and uses the actual route in both libraries', {
  skip: !base,
}, async () => {
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext(mobile
      ? { viewport: { width: 393, height: 852 }, isMobile: true, hasTouch: true }
      : { viewport: { width: 1260, height: 860 } });
    await context.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.abort());
    const login = await context.request.post(base + '/api/auth/login', {
      headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' },
      data: JSON.parse(process.env.MNERYS_ARCHIVE_TEST_ACCOUNT),
    });
    assert.equal(login.status(), 200);
    const page = await context.newPage();
    page.setDefaultTimeout(7000);
    await page.goto(base, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof window.documentModule?.openLibrary === 'function');
    const ids = JSON.parse(process.env.MNERYS_ARCHIVE_TEST_SESSIONS);
    await page.route(base + '/api/session/' + ids['Unconfirmed archive fixture'] + '/unarchive', route =>
      route.fulfill({ status: 409, json: { detail: 'Synthetic rejected archive transition' } }));
    await page.evaluate(() => window.documentModule.openLibrary({ tab: 'archive' }));
    for (const name of Object.keys(ids)) {
      await page.locator('#doclib-arc-grid').getByText(name, { exact: true }).waitFor();
    }
    const select = page.locator('#doclib-arc-select-btn');
    if (mobile) await select.tap(); else await select.click();
    for (const name of ['Confirmed archive fixture', 'Unconfirmed archive fixture']) {
      await page.locator('[data-arckey="chats:' + ids[name] + '"]').locator('input').first().check();
    }
    const restoreAction = page.locator('#doclib-arc-bulk-restore');
    if (mobile) {
      await restoreAction.scrollIntoViewIfNeeded();
      const box = await restoreAction.boundingBox();
      const width = await page.evaluate(() => window.visualViewport.width);
      assert.ok(width >= 390 && width <= 395);
      assert.ok(box && box.x >= 0 && box.x + box.width <= width, JSON.stringify({ width, box }));
      await restoreAction.tap();
    } else {
      await restoreAction.click();
    }
    await page.locator('#toast').getByText('1 restored; 1 not confirmed', { exact: false }).waitFor();
    await page.locator('#doclib-arc-grid').getByText('Confirmed archive fixture', { exact: true }).waitFor({ state: 'detached' });
    await page.locator('#doclib-arc-grid').getByText('Unconfirmed archive fixture', { exact: true }).waitFor();

    if (mobile) return;

    await page.evaluate(() => window.documentModule.closeLibrary());
    await page.locator('#doclib-modal').waitFor({ state: 'detached' });
    await page.evaluate(async () => {
      // Exercise the built-in fallback that is used when the document library
      // module is unavailable; the native cookie and server remain unchanged.
      window.documentModule = undefined;
      const {openLibrary} = await import('/static/js/sessions.js');
      openLibrary('archive');
    });
    const card = page.locator('#lib-grid .memory-item').filter({
      hasText: 'Fallback archive fixture',
    });
    const menu = page.getByRole('group', { name: 'Conversation actions' });
    const open = menu.getByRole('button', { name: 'Open' });
    const restore = menu.getByRole('button', { name: 'Restore' });
    const actions = card.getByRole('button', { name: 'Actions' });
    const fallbackPath = base + '/api/session/' + ids['Fallback archive fixture'] + '/unarchive';
    const focusRestore = async () => {
      await actions.press('Enter');
      await open.waitFor();
      assert.equal(await open.evaluate(el => el === document.activeElement), true);
      await page.keyboard.press('Tab');
      assert.equal(await restore.evaluate(el => el === document.activeElement), true);
    };
    await page.route(fallbackPath, route => route.fulfill({ json: { status: 'archived' } }), { times: 1 });
    await focusRestore();
    await page.keyboard.press('Escape');
    await menu.waitFor({ state: 'detached' });
    assert.equal(await actions.evaluate(el => el === document.activeElement), true);
    await focusRestore();
    await page.keyboard.press('Enter');
    await page.locator('#toast').getByText('0 restored; 1 not confirmed', { exact: false }).waitFor();
    await card.waitFor();
    const [receipt] = await Promise.all([
      page.waitForResponse(response => response.url() === fallbackPath
        && response.request().method() === 'POST'),
      (async () => {
        await focusRestore();
        await page.keyboard.press('Enter');
      })(),
    ]);
    assert.equal((await receipt.json()).status, 'unarchived');
    await card.waitFor({ state: 'detached' });
  } finally {
    await browser.close();
  }
});
