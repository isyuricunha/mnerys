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
      data: {session_id:'session-1', message:'wait-for-saved-view'},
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
    const watch = page.getByRole('button', {name:'Watch status'});
    await watch.click();
    await page.getByRole('button', {name:'Stop watching'}).waitFor();
    const [{ stdout }] = await Promise.all([
      runCli(cli, ['turns', 'watch', turnId, '--wait', '10', '--json'], {
        env: {...process.env, MNERYS_ENDPOINT: base, MNERYS_TOKEN: 'test-token'},
        timeout: 12000,
      }),
      page.getByText('Completed', {exact:true}).waitFor({timeout:10000}),
    ]);
    const text = await page.locator('#saved-turn-answer pre').textContent();
    assert.equal(text, 'Olá, CLI! <em>literal</em>');
    assert.deepEqual(JSON.parse(stdout), {
      turn_id: turnId, status: 'completed', text, timed_out: false,
    });
    assert.equal(await page.locator('#saved-turn-answer em').count(), 0);
    assert.ok(calls.length >= 2);
    assert.ok(calls.every(call => call.method === 'GET' && call.url === base + '/api/v1/turns/' + turnId + '/saved-view'));
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  } finally {
    await browser.close();
  }
});
