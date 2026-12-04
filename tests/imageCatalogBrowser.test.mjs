import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from 'playwright';

test('Web marks only the exact image-to-text route that the CLI can discover', async () => {
  const base = process.env.MNERYS_WATCH_BROWSER_FIXTURE;
  assert.ok(base);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage({viewport: {width: 360, height: 680}});
    const url = base + '/image-catalog-fixture';
    await page.route(url, route => route.fulfill({contentType: 'text/html', body: '<!doctype html>'}));
    await page.goto(url);
    const response = await page.request.get(base + '/api/v1/models', {
      headers: {Authorization: 'Bearer test-token'},
    });
    assert.equal(response.status(), 200);
    const rows = (await response.json()).models.filter(row => row.endpoint_id);
    await page.evaluate(async (rows) => {
      const picker = document.createElement('main');
      picker.id = 'model-picker-wrap';
      picker.innerHTML = '<button id="model-picker-btn">Select model</button><div class="hidden" id="model-picker-menu"><input id="model-picker-search"><div id="model-picker-list"></div></div>';
      document.body.appendChild(picker);
      window.modelsModule = {getCachedItems: () => rows.map(row => ({
        models: [row.id], models_metadata: {[row.id]: row},
        endpoint_id: row.endpoint_id, endpoint_name: row.endpoint_id, category: 'api',
      }))};
      const { initModelPicker } = await import('/static/js/modelPicker.js');
      initModelPicker({});
    }, rows);
    await page.getByRole('button', {name: 'Select model'}).click();
    const models = page.locator('.model-switch-item').filter({hasText: 'fixture-vision'});
    assert.equal(await models.count(), 2);
    const signal = models.getByText('Image input', {exact: true});
    assert.equal(await signal.count(), 1);
    assert.match(await signal.getAttribute('title'), /provider not tested/);
  } finally {
    await browser.close();
  }
});

test('narrow model picker returns keyboard focus without summoning touch input', async () => {
  const base = process.env.MNERYS_WATCH_BROWSER_FIXTURE;
  assert.ok(base);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage({ viewport: { width: 320, height: 680 }, hasTouch: true, isMobile: true });
    const url = base + '/model-picker-keyboard-fixture';
    await page.route(url, route => route.fulfill({ contentType: 'text/html', body: `
      <!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
      <style>.hidden{display:none}</style>
      <main id="model-picker-wrap">
        <button id="model-picker-btn">Select model</button>
        <div class="hidden" id="model-picker-menu">
          <input id="model-picker-search" aria-label="Search models">
          <button id="model-picker-refresh-btn">Refresh models</button>
          <div id="model-picker-list"></div>
        </div>
      </main>` }));
    await page.goto(url);
    await page.evaluate(async () => {
      const { initModelPicker } = await import('/static/js/modelPicker.js');
      initModelPicker({});
    });
    const trigger = page.getByRole('button', { name: 'Select model' });
    const search = page.getByRole('textbox', { name: 'Search models' });
    const refresh = page.getByRole('button', { name: 'Refresh models' });
    assert.equal(await page.evaluate(() => innerWidth), 320);
    await page.keyboard.press('Tab');
    assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
    assert.equal(await trigger.getAttribute('aria-expanded'), 'false');
    await page.keyboard.press('Enter');
    assert.equal(await trigger.getAttribute('aria-expanded'), 'true');
    assert.equal(await search.evaluate(el => document.activeElement === el), true);
    await page.keyboard.press('Tab');
    assert.equal(await refresh.evaluate(el => document.activeElement === el), true);
    await page.keyboard.press('Escape');
    await search.waitFor({ state: 'hidden' });
    assert.equal(await trigger.getAttribute('aria-expanded'), 'false');
    assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
    await trigger.tap();
    await search.waitFor({ state: 'visible' });
    assert.equal(await search.evaluate(el => document.activeElement === el), false);
  } finally {
    await browser.close();
  }
});
