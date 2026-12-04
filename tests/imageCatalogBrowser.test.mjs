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
