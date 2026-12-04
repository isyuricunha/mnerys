import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from 'playwright';
import { savedTurnHref } from '../static/js/savedTurnLink.mjs';

function headers(runId, savedId) {
  const result = new Headers({'X-Odysseus-Run-Id': runId});
  if (savedId !== undefined) result.set('X-Mnerys-Saved-Turn', savedId);
  return result;
}

test('saved link requires an exact durable run and preserves the same origin', () => {
  const page = 'https://fixture.invalid/mnerys/';
  assert.equal(savedTurnHref(headers('owned-turn', 'owned-turn'), '/mnerys', page),
    'https://fixture.invalid/mnerys/turns/owned-turn');
  assert.equal(savedTurnHref(headers('ephemeral'), '/mnerys', page), null);
  assert.equal(savedTurnHref(headers('mismatch', 'saved'), '', page), null);
  assert.equal(savedTurnHref(headers('../different', '../different'), '', page), null);
  assert.equal(savedTurnHref(headers('owned', 'owned'), '//other.invalid', page), null);
  assert.equal(savedTurnHref(headers('owned', 'owned'), 'https://user@fixture.invalid', page), null);
  assert.equal(new URL(savedTurnHref(headers('owned', 'owned'), 'https://fixture.invalid//other.invalid', page)).origin,
    'https://fixture.invalid');
});

test('mobile browser link opens the owned saved turn and its exact CLI command', async () => {
  const base = process.env.MNERYS_WATCH_BROWSER_FIXTURE;
  assert.ok(base);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext({viewport: {width: 320, height: 680}});
    await context.addCookies([{name: 'odysseus_session', value: 'owner-cookie', url: base}]);
    const created = await context.request.post(base + '/api/v1/turns', {
      headers: {Authorization: 'Bearer test-token'},
      data: {session_id: 'session-1', message: 'wait-for-saved-view'},
    });
    assert.equal(created.status(), 201);
    const {turn_id: run} = await created.json();
    const page = await context.newPage();
    await page.route(base + '/saved-link-fixture', route => route.fulfill({
      contentType: 'text/html', body: '<!doctype html><main id="reply"></main>',
    }));
    await page.goto(base + '/saved-link-fixture');
    await page.evaluate(async run => {
      const {makeSavedTurnLink} = await import('/static/js/savedTurnLink.mjs');
      const headers = new Headers({'X-Odysseus-Run-Id': run, 'X-Mnerys-Saved-Turn': run});
      document.getElementById('reply').appendChild(makeSavedTurnLink(headers, ''));
    }, run);
    const link = page.getByRole('link', {name: 'Open saved turn in a new tab'});
    const [opened] = await Promise.all([page.waitForEvent('popup'), link.click()]);
    await opened.getByText('mnerys turns watch ' + run + ' --live', {exact: true}).waitFor();
    assert.equal(opened.url(), base + '/turns/' + run);
    assert.equal(page.url(), base + '/saved-link-fixture');
    await opened.waitForFunction(async id => {
      const saved = await fetch('/api/v1/turns/' + id + '/saved-view');
      return saved.ok && (await saved.json()).status === 'completed';
    }, run, {polling: 100, timeout: 8000});
    const newer = await context.request.post(base + '/api/v1/turns', {
      headers: {Authorization: 'Bearer test-token'},
      data: {session_id: 'session-1', message: 'wait-for-saved-view'},
    });
    assert.equal(newer.status(), 201);
    const {turn_id: other} = await newer.json();
    assert.notEqual(other, run);
    const recent = opened.getByRole('link', {name: 'Recent turns in this conversation'});
    await recent.focus();
    await opened.keyboard.press('Enter');
    await opened.getByRole('heading', {name: 'Recent turns', exact:true}).waitFor();
    const exact = opened.getByRole('link', {name: run, exact:true});
    await exact.waitFor();
    assert.equal(await exact.getAttribute('aria-current'), 'true');
    assert.equal(await opened.locator('[aria-current=true]').count(), 1);
    assert.equal(await opened.getByRole('link', {name: other, exact:true}).getAttribute('aria-current'), null);
    assert.ok(await exact.locator('..').getByText('Current turn', {exact:true}).isVisible());
    await opened.getByText('mnerys turns list --session session-1', {exact:true}).waitFor();
    assert.equal(opened.url(), base + '/turns/' + run + '/conversation');
    assert.equal(await opened.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await exact.focus();
    await opened.keyboard.press('Enter');
    await opened.waitForURL(base + '/turns/' + run);
  } finally {
    await browser.close();
  }
});
