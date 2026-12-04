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
    const archivedGrid = page.locator('#doclib-arc-grid');
    const restoredName = 'Fallback archive fixture';
    const restoredRow = archivedGrid.getByText(restoredName, { exact: true });
    const otherRow = archivedGrid.getByText('Unconfirmed archive fixture', { exact: true });
    const archivedList = url => url.pathname === '/api/sessions/archived';
    const setArchived = async archived => {
      const receipt = await context.request.post(base + '/api/session/' + ids[restoredName]
        + (archived ? '/archive' : '/unarchive'), {
        headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' },
      });
      assert.equal(receipt.status(), 200);
      assert.equal((await receipt.json()).status, archived ? 'archived' : 'unarchived');
    };
    let releaseOld;
    let sawSnapshot;
    const oldHeld = new Promise(resolve => { releaseOld = resolve; });
    const snapshotReceived = new Promise(resolve => { sawSnapshot = resolve; });
    await page.route(archivedList, async route => {
      const response = await route.fetch();
      sawSnapshot(response);
      await oldHeld;
      await route.fulfill({ response });
    }, { times: 1 });
    const closeLibrary = async () => {
      await page.evaluate(() => window.documentModule.closeLibrary());
      // On touch viewports the closing animation can outlast the action.
      await page.locator('#doclib-modal').waitFor({ state: 'detached' });
    };
    const openLibrary = () => page.evaluate(() => window.documentModule.openLibrary({ tab: 'archive' }));
    try {
      await closeLibrary();
      await openLibrary();
      const snapshot = await snapshotReceived;
      assert.ok((await snapshot.json()).sessions.some(s => s.id === ids[restoredName]));
      await closeLibrary();
      await setArchived(false);
      await openLibrary();
      await otherRow.waitFor();
      assert.equal(await restoredRow.count(), 0);
      const oldResponse = page.waitForResponse(res => archivedList(new URL(res.url())));
      releaseOld();
      assert.equal(await (await oldResponse).finished(), null);
      await page.evaluate(() => new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(resolve))));
      assert.equal(await restoredRow.count(), 0, 'an old Archive response must not resurrect a restored row');
      await otherRow.waitFor();
    } finally {
      releaseOld();
    }
    await closeLibrary();
    await setArchived(true);
    await openLibrary();
    await restoredRow.waitFor();
    const libraryCount = await page.evaluate(() => {
      window.documentModule.closeLibrary();
      window.documentModule.openLibrary({ tab: 'archive' });
      return document.querySelectorAll('#doclib-modal').length;
    });
    assert.equal(libraryCount, 1, 'rapid reopen must not duplicate the closing modal IDs');
    await restoredRow.waitFor();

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

    await closeLibrary();
    await page.evaluate(() => import('/static/js/sessions.js').then(({openArchive}) => openArchive()));
    const standalone = page.locator('#archive-grid');
    const filter = page.locator('#archive-search');
    await standalone.getByText('Unconfirmed archive fixture', { exact: true }).waitFor();
    let releaseStale;
    let sawStale;
    const staleHeld = new Promise(resolve => { releaseStale = resolve; });
    const staleReceived = new Promise(resolve => { sawStale = resolve; });
    const staleQuery = url => archivedList(url) && url.searchParams.get('search') === 'Unconfirmed';
    await page.route(staleQuery, async route => {
      const response = await route.fetch();
      sawStale(response);
      await staleHeld;
      await route.fulfill({ response });
    }, { times: 1 });
    try {
      await filter.fill('Unconfirmed');
      assert.ok((await (await staleReceived).json()).sessions.some(s => s.id === ids['Unconfirmed archive fixture']));
      await filter.fill('Fallback');
      await standalone.getByText('Fallback archive fixture', { exact: true }).waitFor();
      await standalone.getByText('Unconfirmed archive fixture', { exact: true }).waitFor({ state: 'detached' });
      const oldResponse = page.waitForResponse(res => staleQuery(new URL(res.url())));
      releaseStale();
      assert.equal(await (await oldResponse).finished(), null);
      await page.evaluate(() => new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(resolve))));
      assert.equal(await standalone.getByText('Unconfirmed archive fixture', { exact: true }).count(), 0,
        'a superseded fallback Archive response must not replace the latest search');
      await standalone.getByText('Fallback archive fixture', { exact: true }).waitFor();
    } finally {
      releaseStale();
    }
    if (mobile) return;

    await page.locator('#archive-close').click();
    await page.locator('#archive-modal').waitFor({ state: 'detached' });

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
