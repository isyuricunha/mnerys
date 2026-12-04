import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import test from 'node:test';
import { promisify } from 'node:util';
import { chromium } from 'playwright';

const runCli = promisify(execFile);

test('mobile Web and the installed CLI watch the same saved turn without sending writes', async () => {
  const base = process.env.MNERYS_WATCH_BROWSER_FIXTURE;
  const cli = process.env.MNERYS_WATCH_CLI_FIXTURE;
  assert.ok(base && cli);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext({viewport: {width: 340, height: 680}});
    await context.addCookies([{name:'odysseus_session', value:'owner-cookie', url:base}]);
    const start = await context.request.post(base + '/api/v1/turns', {
      headers: {Authorization:'Bearer test-token'},
      data: {session_id:'session-1', message:'watch-visible-preview'},
    });
    assert.equal(start.status(), 201);
    const {turn_id: turnId} = await start.json();
    const page = await context.newPage();
    const calls = [];
    page.on('request', req => {
      if (req.url().includes('/api/')) calls.push({method:req.method(), url:req.url()});
    });
    assert.equal((await page.goto(base + '/turns/' + turnId)).status(), 200);
    await page.getByText('Still running', {exact:true}).waitFor();
    assert.equal(calls.length, 0, 'opening a saved view must not start a live watcher');
    const watch = page.getByRole('button', {name:'Watch status'});
    await watch.click();
    await page.getByRole('button', {name:'Stop watching'}).waitFor();
    const [{ stdout, stderr }] = await Promise.all([
      runCli(cli, ['turns', 'watch', turnId, '--wait', '10', '--live'], {
        env: {...process.env, MNERYS_ENDPOINT: base, MNERYS_TOKEN: 'test-token'},
        timeout: 12000,
      }),
      (async () => {
        const live = page.locator('#saved-turn-preview pre');
        await page.getByText('First <i>preview</i>', {exact:true}).waitFor({timeout:8000});
        assert.equal(await live.locator('i').count(), 0);
        await page.getByText('First <i>preview</i> and second.', {exact:true}).waitFor({timeout:8000});
        assert.equal(await page.getByText('Still running', {exact:true}).count(), 1);
        await page.getByText('Completed', {exact:true}).waitFor({timeout:10000});
      })(),
    ]);
    const text = await page.locator('#saved-turn-answer pre').textContent();
    assert.equal(text, 'Canonical final <em>literal</em>.');
    assert.equal(stdout.trim(), 'Status: completed\n' + text);
    assert.match(stderr, /First <i>preview<\/i> and second\./);
    assert.doesNotMatch(stdout + stderr, /private tool-shaped metadata/);
    assert.equal(await page.locator('#saved-turn-preview').isVisible(), false);
    assert.equal(await page.locator('#saved-turn-answer em').count(), 0);
    assert.ok(calls.length >= 2);
    assert.ok(calls.every(call => call.method === 'GET'
      && new URL(call.url).pathname === '/api/v1/turns/' + turnId + '/saved-view'));
    assert.ok(calls.some(call => Number(new URL(call.url).searchParams.get('after_text')) > 0));
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  } finally {
    await browser.close();
  }
});

for (const [finalState, finalLabel] of [['approval_decided', 'Review recorded'], ['interrupted', 'Interrupted']]) {
  test(`mobile saved-turn view can confirm a pending review became ${finalState} without deciding it`, async () => {
    const base = process.env.MNERYS_WATCH_BROWSER_FIXTURE;
    assert.ok(base);
    const browser = await chromium.launch({
      headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
    });
    try {
      const context = await browser.newContext({viewport: {width: 320, height: 680}});
      await context.addCookies([{name:'odysseus_session', value:'owner-cookie', url:base}]);
      const created = await context.request.post(base + '/api/v1/turns', {
        headers: {Authorization:'Bearer test-token'},
        data: {session_id:'session-1', message:'wait-for-saved-view'},
      });
      assert.equal(created.status(), 201);
      const {turn_id: turnId} = await created.json();
      const page = await context.newPage();
      const requests = [];
      let savedStatus = 'awaiting_approval';
      let unavailable = false;
      let releaseFinal;
      const holdFinal = new Promise(resolve => { releaseFinal = resolve; });
      await page.route(base + '/api/**', async route => {
        const request = route.request();
        requests.push([request.method(), new URL(request.url()).pathname]);
        if (unavailable) return route.fulfill({status:503});
        if (savedStatus === finalState) await holdFinal;
        return route.fulfill({json: {
          turn_id: turnId, status: savedStatus, text: null, preview: '', next_after_text: 0,
        }});
      });
      assert.equal((await page.goto(base + '/turns/' + turnId)).status(), 200);
      await page.getByRole('button', {name:'Watch status'}).click();
      await page.getByText('Awaiting review', {exact:true}).waitFor();
      const refresh = page.getByRole('button', {name:'Check review status'});
      await refresh.waitFor({timeout:1500});
      assert.equal(await refresh.isEnabled(), true);
      await refresh.click();
      await refresh.waitFor();
      assert.equal(requests.length, 2, 'one GET per explicit check');
      unavailable = true;
      await refresh.click();
      await page.getByText('Could not confirm the review status. Check again or reload.').waitFor();
      assert.equal(await page.getByText('Awaiting review', {exact:true}).count(), 1);
      await refresh.waitFor();
      unavailable = false;
      savedStatus = finalState;
      await refresh.focus();
      await page.keyboard.press('Enter');
      if (finalState === 'approval_decided') {
        await page.keyboard.press('Shift+Tab');
        assert.equal(await page.getByRole('link', {name:'Approval history'}).evaluate(
          node => document.activeElement === node), true);
      }
      releaseFinal();
      await page.getByText(finalLabel, {exact:true}).waitFor();
      const expectedFocus = finalState === 'approval_decided'
        ? page.getByRole('link', {name:'Approval history'})
        : page.locator('#saved-turn-status');
      assert.equal(await expectedFocus.evaluate(node => document.activeElement === node), true);
      assert.equal(await page.getByRole('button', {name:'Finished watching'}).isEnabled(), false);
      assert.deepEqual(requests, Array.from({length:4}, () => [
        'GET', '/api/v1/turns/' + turnId + '/saved-view',
      ]));
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    } finally {
      await browser.close();
    }
  });
}

test('Web and installed CLI read the same interrupted review after durable reconciliation', async () => {
  const base = process.env.MNERYS_WATCH_BROWSER_FIXTURE;
  const cli = process.env.MNERYS_WATCH_CLI_FIXTURE;
  assert.ok(base && cli);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  async function cliRead(token, verb, turnId) {
    const {stdout} = await runCli(cli, ['turns', verb, turnId, '--json'], {
      env: {...process.env, MNERYS_ENDPOINT: base, MNERYS_TOKEN: token},
      timeout: 8000,
    });
    return JSON.parse(stdout);
  }
  try {
    const owner = await browser.newContext({viewport: {width: 340, height: 680}});
    owner.setDefaultTimeout(4500);
    await owner.addCookies([{name:'odysseus_session', value:'owner-cookie', url:base}]);
    const bob = await browser.newContext({viewport: {width: 340, height: 680}});
    await bob.addCookies([{name:'odysseus_session', value:'other-cookie', url:base}]);
    const seeded = await owner.request.post(base + '/__fixture__/saved-review');
    assert.equal(seeded.status(), 200);
    const {turn_id: turnId} = await seeded.json();
    const viewPath = '/turns/' + turnId;
    const apiPath = '/api/v1' + viewPath + '/saved-view';
    const page = await owner.newPage();
    const requests = [];
    page.on('request', req => {
      if (new URL(req.url()).pathname.startsWith('/api/')) {
        requests.push([req.method(), new URL(req.url()).pathname]);
      }
    });
    assert.equal((await page.goto(base + viewPath)).status(), 200);
    await page.getByText('Awaiting review', {exact:true}).waitFor();
    const check = page.getByRole('button', {name:'Check review status'});
    await check.waitFor();
    const warning = page.getByText('Effects could not be confirmed. Verify what happened before trying again.');
    assert.equal(await warning.isVisible(), false);
    assert.deepEqual(requests, []);

    const pending = await cliRead('test-token', 'status', turnId);
    assert.equal(pending.turn_id, turnId);
    assert.equal(pending.session_id, 'session-1');
    assert.equal(pending.status, 'awaiting_approval');
    const pendingReplay = await cliRead('test-token', 'replay', turnId);
    assert.deepEqual(pendingReplay.events.map(event => event.kind), ['approval.requested', 'turn.awaiting_approval']);
    const approvals = await owner.newPage();
    assert.equal((await approvals.goto(base + viewPath + '/approvals')).status(), 200);
    const approval = approvals.locator('li').filter({hasText:'fixture_review'});
    assert.match(await approval.textContent(), /Recorded as pending/);

    assert.equal((await bob.request.get(base + viewPath)).status(), 404);
    assert.equal((await bob.request.get(base + apiPath)).status(), 404);
    await assert.rejects(cliRead('other-test-token', 'status', turnId), {code:1, stderr:/Turn not found/});
    assert.deepEqual(await cliRead('test-token', 'replay', turnId), pendingReplay);

    // Model startup reconciliation without executing any tool or live provider.
    const reconciled = await owner.request.post(base + '/__fixture__/reconcile-saved-review');
    assert.deepEqual(await reconciled.json(), {interrupted:1});
    await page.bringToFront();
    await check.focus();
    await page.keyboard.press('Enter');
    await page.getByText('Interrupted', {exact:true}).waitFor();
    await warning.waitFor();
    assert.deepEqual(requests, [['GET', apiPath]]);
    await page.reload();
    await warning.waitFor();
    assert.deepEqual(requests, [['GET', apiPath]], 'initial render does not replay the turn');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.equal(await page.locator('#saved-turn-preview').isVisible(), false);
    assert.equal(await page.locator('#saved-turn-answer').isVisible(), false);
    const interrupted = await cliRead('test-token', 'status', turnId);
    assert.equal(interrupted.turn_id, turnId);
    assert.equal(interrupted.session_id, 'session-1');
    assert.equal(interrupted.status, 'interrupted');
    const replay = await cliRead('test-token', 'replay', turnId);
    assert.deepEqual(replay.events.slice(0, -1), pendingReplay.events);
    assert.equal(replay.events.at(-1).kind, 'turn.failed');
    assert.deepEqual(replay.events.at(-1).payload, {
      code:'interrupted', effects:'unknown', retryable:false,
    });
    await approvals.reload();
    assert.match(await approval.textContent(), /Superseded/);
    assert.equal((await bob.request.get(base + apiPath)).status(), 404);
    assert.deepEqual(await cliRead('test-token', 'replay', turnId), replay);
    const retry = await owner.request.post(base + '/__fixture__/reconcile-saved-review');
    assert.deepEqual(await retry.json(), {interrupted:0});
  } finally {
    await browser.close();
  }
});
