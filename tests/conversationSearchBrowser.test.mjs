import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from 'playwright';

const base = process.env.MNERYS_SEARCH_TEST_ORIGIN;
test('a stale Web search never replaces the current result or its exact session', { skip: !base }, async () => {
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext({ viewport: { width: 1150, height: 800 } });
    await context.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.abort());
    const login = await context.request.post(base + '/api/auth/login', {
      headers: { Origin: base, 'Sec-Fetch-Site': 'same-origin' },
      data: JSON.parse(process.env.MNERYS_SEARCH_TEST_ACCOUNT),
    });
    assert.equal(login.status(), 200);
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    await page.goto(base, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => document.getElementById('search-input')?.maxLength === 160);
    await page.evaluate(async () => {
      const search = await import('/static/js/search-chat.js');
      search.openSearch();
    });
    await page.locator('#search-input').fill('&');
    await page.locator('#search-results mark').getByText('&', { exact: true }).waitFor();
    assert.equal(await page.locator('#search-results .search-result-snippet').textContent(),
      'Water the 50% lavender in the garden & log it.');
    let releaseOld;
    let observedOld;
    const seen = new Promise(resolve => { observedOld = resolve; });
    const hold = new Promise(resolve => { releaseOld = resolve; });
    const isOldSearch = request => request.url() === base + '/api/search'
      && request.method() === 'POST' && request.postDataJSON()?.q === 'terracotta';
    await page.route(base + '/api/search', async route => {
      if (isOldSearch(route.request())) {
        observedOld();
        await hold;
      }
      await route.continue();
    });
    try {
      const pendingOld = page.waitForRequest(isOldSearch);
      await page.locator('#search-input').fill('terracotta');
      await pendingOld;
      await seen;
      await page.locator('#search-input').fill('50% lavender');
      const snippets = page.locator('#search-results .search-result-snippet');
      await snippets.getByText('50% lavender', { exact: true }).waitFor();
      const old = page.waitForResponse(response => isOldSearch(response.request()));
      releaseOld();
      const oldResponse = await old;
      assert.equal(oldResponse.status(), 200);
      await oldResponse.finished();
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await snippets.getByText('50% lavender', { exact: true }).waitFor();
      assert.equal(await snippets.getByText('terracotta', { exact: true }).count(), 0);
      const result = page.locator('#search-results .search-result-item');
      assert.equal(await result.getAttribute('data-session'), process.env.MNERYS_SEARCH_TEST_SESSION);
      await page.locator('#search-input').press('ArrowDown');
      await page.locator('#search-input').press('Enter');
      await page.locator('#search-overlay').waitFor({ state: 'hidden' });
      await page.waitForFunction(id => window.sessionModule?.getCurrentSessionId() === id,
        process.env.MNERYS_SEARCH_TEST_SESSION);

      await page.setViewportSize({width: 375, height: 760});
      await page.evaluate(async () => {
        (await import('/static/js/search-chat.js')).openSearch();
      });
      const search = page.locator('#search-input');
      await search.fill('lavender');
      const searchResults = page.locator('#search-results');
      await searchResults.getByText('Fresh garden', {exact: true}).waitFor();
      await page.getByRole('checkbox', {name: 'Archived conversations only'}).check();
      await searchResults.getByText('Archived garden', {exact: true}).waitFor();
      assert.equal(await searchResults.getByText('Fresh garden', {exact: true}).count(), 0);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      assert.equal(await page.locator('#search-results .search-result-item').getAttribute('data-session'),
        process.env.MNERYS_SEARCH_TEST_ARCHIVE);
      await search.press('ArrowDown');
      await search.press('Enter');
      await page.locator('#search-overlay').waitFor({ state: 'hidden' });
      await page.locator('#chat-history').getByText('Lavender was in the previous garden.').waitFor();
      assert.equal(await page.locator('#message').isDisabled(), true);
    } finally {
      releaseOld();
    }
  } finally {
    await browser.close();
  }
});
