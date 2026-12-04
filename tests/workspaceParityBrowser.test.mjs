import assert from 'node:assert/strict';
import test from 'node:test';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { chromium } from 'playwright';

const base = process.env.MNERYS_WORKSPACE_TEST_ORIGIN;
const mobile = process.env.MNERYS_WORKSPACE_TEST_MOBILE === '1';
test('the Web workspace picker reads and edits only the selected saved conversation', { skip: !base }, async () => {
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext(mobile
      ? { viewport: { width: 393, height: 852 }, isMobile: true, hasTouch: true }
      : { viewport: { width: 1200, height: 850 } });
    await context.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.abort());
    const authHeaders = { Origin: base, 'Sec-Fetch-Site': 'same-origin' };
    const login = await context.request.post(base + '/api/auth/login', {
      headers: authHeaders, data: JSON.parse(process.env.MNERYS_WORKSPACE_TEST_ACCOUNT),
    });
    assert.equal(login.status(), 200);
    const page = await context.newPage();
    page.setDefaultTimeout(7000);
    const { first, second, firstPath, secondPath, replacement } =
      JSON.parse(process.env.MNERYS_WORKSPACE_TEST_SETTINGS);
    await context.addInitScript(path => localStorage.setItem('odysseus-workspace', path), secondPath);
    await page.goto(base, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof window.sessionModule?.selectSession === 'function');

    async function select(id) {
      await page.evaluate(id => window.sessionModule.selectSession(id), id);
      await page.waitForFunction(id => window.sessionModule?.getCurrentSessionId() === id, id);
    }
    async function waitForWorkspace(path) {
      const expectedName = path.split('/').pop();
      await page.waitForFunction(name =>
        document.getElementById('workspace-indicator-name')?.textContent === name, expectedName);
    }
    async function run(command) {
      await page.evaluate(async command => {
        const slash = await import('/static/js/slashCommands.js');
        await slash.handleSlashCommand(command);
      }, command);
    }
    await select(first);
    await waitForWorkspace(firstPath);
    const firstEdit = page.waitForResponse(response =>
      response.url() === base + '/api/session/' + first && response.request().method() === 'PATCH');
    await run('/workspace set ' + replacement);
    assert.equal((await firstEdit).status(), 200);
    await waitForWorkspace(replacement);
    await select(second);
    await waitForWorkspace(secondPath);
    const secondEdit = page.waitForResponse(response =>
      response.url() === base + '/api/session/' + second && response.request().method() === 'PATCH');
    await run('/workspace clear');
    assert.equal((await secondEdit).status(), 200);
    await waitForWorkspace('');
    await select(first);
    await waitForWorkspace(replacement);

    const cli = promisify(execFile);
    const entry = process.env.MNERYS_WORKSPACE_TEST_CLI;
    const reviewed = JSON.parse((await cli(entry, ['sessions', 'settings', first, '--json'])).stdout);
    const changed = JSON.parse((await cli(entry, [
      'sessions', 'edit', first, '--cwd', firstPath,
      '--expected-revision', String(reviewed.revision), '--json',
    ])).stdout);
    assert.equal(changed.cwd, firstPath);
    const nextEdit = () => page.waitForResponse(response =>
      response.url() === base + '/api/session/' + first && response.request().method() === 'PATCH');
    let receipt = nextEdit();
    await run('/workspace set ' + replacement);
    assert.equal((await receipt).status(), 409);
    await waitForWorkspace(firstPath);
    // Retry from the real visual directory picker after reviewing the new value.
    await run('/workspace pick');
    const picker = page.locator('#workspace-modal');
    const field = picker.locator('#workspace-cur-path');
    await field.waitFor();
    await page.waitForFunction(path => document.getElementById('workspace-cur-path')?.value === path,
      firstPath);
    // Editing the path text is not the same as browsing/confirming it.
    // Never save the previously browsed folder while the input shows another.
    const use = picker.locator('#workspace-use');
    await field.fill(replacement);
    assert.equal(await use.isDisabled(), true, 'an unreviewed typed path must disable saving');
    await field.fill(firstPath);
    assert.equal(await use.isEnabled(), true, 'returning to the reviewed value permits saving');
    // If a typed browse is pending, a newer text edit stays visible, stays
    // unsaved, and must be browsed explicitly before it can be selected.
    const browseIs = path => url => url.pathname === '/api/workspace/browse'
      && url.searchParams.get('path') === path;
    let release;
    const held = new Promise(resolve => { release = resolve; });
    await page.route(browseIs(secondPath), async route => {
      await held;
      await route.continue();
    }, { times: 1 });
    try {
      const started = page.waitForRequest(req => browseIs(secondPath)(new URL(req.url())));
      await field.fill(secondPath);
      await field.press('Enter');
      await started;
      await field.fill(replacement);
      const response = page.waitForResponse(res => browseIs(secondPath)(new URL(res.url())));
      release();
      assert.equal(await (await response).finished(), null);
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      assert.equal(await field.inputValue(), replacement);
      assert.equal(await use.isDisabled(), true);
      assert.equal(JSON.parse((await cli(entry, ['sessions', 'settings', first, '--json'])).stdout).cwd,
        firstPath, 'unreviewed input must not save a different folder');
    } finally {
      release();
    }
    const browsed = page.waitForResponse(response =>
      new URL(response.url()).pathname === '/api/workspace/browse'
        && new URL(response.url()).searchParams.get('path') === replacement);
    await field.press('Enter');
    assert.equal((await browsed).status(), 200);
    await page.waitForFunction(path => document.getElementById('workspace-cur-path')?.title === path,
      replacement);
    receipt = nextEdit();
    if (mobile) {
      await use.scrollIntoViewIfNeeded();
      const box = await use.boundingBox();
      assert.ok(box, 'The mobile picker action has a rendered box');
      const size = await page.evaluate(() => ({
        width: window.innerWidth,
        visibleWidth: window.visualViewport?.width || window.innerWidth,
        documentWidth: document.documentElement.scrollWidth,
      }));
      assert.ok(size.visibleWidth >= 390 && size.visibleWidth <= 395, JSON.stringify(size));
      assert.ok(size.documentWidth <= size.width && box.x >= 0 && box.x + box.width <= size.width,
        JSON.stringify({ size, box }));
      await use.tap();
    } else {
      await use.click();
    }
    const retried = await receipt;
    assert.equal(retried.status(), 200, JSON.stringify({
      response: await retried.text(), revisionSent: retried.request().postData(),
      reviewed: reviewed.revision, changed: changed.revision,
    }));
    await waitForWorkspace(replacement);

    // The browser may refresh its indicator after an edit in another
    // client, but the already-open picker reviewed an older revision.
    await run('/workspace pick');
    await page.waitForFunction(path => document.getElementById('workspace-cur-path')?.value === path,
      replacement);
    const previewed = JSON.parse((await cli(entry, ['sessions', 'settings', first, '--json'])).stdout);
    const concurrent = JSON.parse((await cli(entry, [
      'sessions', 'edit', first, '--cwd', firstPath,
      '--expected-revision', String(previewed.revision), '--json',
    ])).stdout);
    assert.equal(concurrent.cwd, firstPath);
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await waitForWorkspace(firstPath);
    const stale = nextEdit();
    if (mobile) await use.tap(); else await use.click();
    const rejected = await stale;
    assert.equal(rejected.status(), 409, JSON.stringify({
      posted: rejected.request().postData(), reviewed: previewed.revision, latest: concurrent.revision,
    }));
    assert.equal(JSON.parse((await cli(entry, ['sessions', 'settings', first, '--json'])).stdout).cwd,
      firstPath);
    await picker.waitFor({ state: 'hidden' });
    await run('/workspace pick');
    await page.waitForFunction(path => document.getElementById('workspace-cur-path')?.value === path,
      firstPath);
    const browsePath = request => new URL(request.url()).searchParams.get('path');
    const folderRequest = url => new URL(url).pathname === '/api/workspace/browse';
    let finishOlder;
    const holdOlder = new Promise(resolve => { finishOlder = resolve; });
    await page.route('**/api/workspace/browse?*', async route => {
      if (browsePath(route.request()) === secondPath) await holdOlder;
      await route.continue();
    });
    try {
      const olderStarted = page.waitForRequest(req => folderRequest(req.url()) && browsePath(req) === secondPath);
      await field.fill(secondPath);
      await field.press('Enter');
      await olderStarted;
      assert.equal(await use.isDisabled(), true);
      await field.fill(replacement);
      await field.press('Enter');
      await page.waitForFunction(path => document.getElementById('workspace-cur-path')?.title === path,
        replacement);
      const olderResponse = page.waitForResponse(res => folderRequest(res.url()) && browsePath(res) === secondPath);
      finishOlder();
      assert.equal(await (await olderResponse).finished(), null);
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      assert.equal(await field.getAttribute('title'), replacement);
    } finally {
      finishOlder();
      await page.unroute('**/api/workspace/browse?*');
    }
    receipt = nextEdit();
    if (mobile) await use.tap(); else await use.click();
    assert.equal((await receipt).status(), 200);
    await waitForWorkspace(replacement);
  } finally {
    await browser.close();
  }
});
