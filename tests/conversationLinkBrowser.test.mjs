import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import test from 'node:test';
import { chromium } from 'playwright';

test('installed CLI link selects exactly one Web conversation and a stale handoff cannot send', async () => {
  const link = new URL(process.env.MNERYS_CONVERSATION_LINK_FIXTURE);
  assert.equal(link.protocol, 'http:');
  assert.equal(link.hostname, '127.0.0.1');
  const sessionId = new URLSearchParams(link.hash.slice(1)).get('conversation');
  assert.match(sessionId, /^[a-z0-9-]+$/);
  assert.equal(link.search, '');
  assert.ok(process.env.MNERYS_CONVERSATION_LINK_COOKIE);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const context = await browser.newContext({ viewport: { width: 390, height: 720 }, serviceWorkers: 'block' });
    await context.addCookies([{
      url: link.origin, name: 'odysseus_session', value: process.env.MNERYS_CONVERSATION_LINK_COOKIE,
    }]);
    const writes = [];
    await context.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.origin !== link.origin) return await route.abort();
      if (route.request().method() === 'POST' && ['/api/chat_stream', '/api/session'].includes(url.pathname)) {
        writes.push(url.pathname);
        return await route.abort();
      }
      return await route.continue();
    });

    const matching = await context.newPage();
    const diagnostics = [];
    matching.on('pageerror', error => diagnostics.push(String(error.stack || error.message).split('\n').slice(0, 4).join(' ')));
    matching.on('response', response => {
      const url = new URL(response.url());
      if (url.origin === link.origin && response.status() >= 400) diagnostics.push(url.pathname + ': ' + response.status());
    });
    assert.equal((await matching.goto(link.href))?.status(), 200);
    try {
      await matching.waitForFunction(id =>
        window.sessionModule?.getCurrentSessionId() === id &&
        window.__odysseusSessionReadyId === id &&
        window.sessionModule.savedConversationSubmitBlocked() === false, sessionId, { timeout: 12000 });
    } catch (error) {
      const metadata = await matching.evaluate(() => ({
        path: location.pathname, title: document.title, header: document.getElementById('current-meta')?.textContent,
        active: window.sessionModule?.getCurrentSessionId(), ready: window.__odysseusSessionReadyId,
      }));
      throw new Error(JSON.stringify({ metadata, diagnostics: diagnostics.slice(-12) }), { cause: error });
    }
    assert.equal(await matching.locator('#current-meta').textContent(), 'Created in installed CLI');
    assert.equal(new URL(matching.url()).hash, link.hash);

    async function openCliHandoff(page) {
      await page.getByRole('button', {name: 'More tools', exact: true}).click();
      const launcher = page.getByRole('button', {name: 'Continue in CLI', exact: true});
      assert.equal(await launcher.count(), 1);
      await launcher.click();
      return page.getByRole('dialog', {name: 'Continue in CLI'});
    }
    const prompt = await openCliHandoff(matching);
    const exactCli = 'mnerys sessions show ' + sessionId;
    await prompt.getByText(exactCli, {exact: true}).waitFor();
    await prompt.getByText('mnerys chat --session ' + sessionId, {exact: true}).waitFor();
    assert.ok(!(await prompt.textContent()).includes(link.origin), 'no Gateway credential or URL in the command');
    await context.grantPermissions(['clipboard-read', 'clipboard-write'], {origin: link.origin});
    await prompt.getByRole('button', {name: 'Copy history command'}).click();
    await prompt.getByText('History command copied.').waitFor();
    const copied = await matching.evaluate(() => navigator.clipboard.readText());
    assert.equal(copied, exactCli);
    console.log('Verified history command: ' + copied);
    await matching.keyboard.press('Escape');
    await prompt.waitFor({state: 'hidden'});
    await matching.waitForFunction(() => document.activeElement?.id === 'overflow-plus-btn');

    // The source conversation may disappear after the normal page loaded.
    const staleSettings = url => url.pathname === '/api/v1/sessions/' + sessionId + '/settings';
    await matching.route(staleSettings, route => route.fulfill({status: 404, json: {detail: 'missing'}}));
    const stalePrompt = await openCliHandoff(matching);
    await stalePrompt.getByText('Could not verify this saved conversation.').waitFor();
    assert.equal(await stalePrompt.getByText(exactCli, {exact: true}).count(), 0);
    await matching.keyboard.press('Escape');
    await matching.unroute(staleSettings);
    await matching.route(staleSettings, route => route.fulfill({status: 200, json: {id: 'different-session'}}));
    const mismatchedPrompt = await openCliHandoff(matching);
    await mismatchedPrompt.getByText('Could not verify this saved conversation.').waitFor();
    assert.equal(await mismatchedPrompt.getByText(exactCli, {exact: true}).count(), 0);
    await matching.keyboard.press('Escape');
    await matching.unroute(staleSettings);

    // Another client can archive this exact conversation while the Web tab remains open.
    const settingsPath = link.origin + '/api/v1/sessions/' + sessionId + '/settings';
    const cli = process.env.MNERYS_CONVERSATION_LINK_CLI;
    assert.ok(cli);
    const fixtureProfileEnv = {...process.env};
    delete fixtureProfileEnv.MNERYS_ENDPOINT;
    delete fixtureProfileEnv.MNERYS_TOKEN;
    function changeArchive(verb, revision) {
      return JSON.parse(execFileSync(cli, [
        'sessions', verb, sessionId, '--expected-revision', String(revision), '--json',
      ], {env: fixtureProfileEnv, encoding: 'utf8', timeout: 10000}));
    }
    const beforeArchive = await (await context.request.get(settingsPath)).json();
    const archiveReceipt = changeArchive('archive', beforeArchive.revision);
    assert.equal(archiveReceipt.archived, true);
    assert.ok(archiveReceipt.revision > beforeArchive.revision);
    try {
      const archivedPrompt = await openCliHandoff(matching);
      await archivedPrompt.getByText(exactCli, {exact: true}).waitFor();
      assert.equal(await archivedPrompt.locator('#session-cli-chat').isVisible(), false);
      await archivedPrompt.getByText('This conversation is archived and read-only.').waitFor();
      await matching.keyboard.press('Escape');
    } finally {
      const restored = changeArchive('restore', archiveReceipt.revision);
      assert.equal(restored.archived, false);
    }

    await matching.route(staleSettings, route => route.fulfill({status: 200, json: {id: sessionId}}));
    const olderGateway = await openCliHandoff(matching);
    await olderGateway.getByText(exactCli, {exact: true}).waitFor();
    assert.equal(await olderGateway.locator('#session-cli-chat').isVisible(), false);
    await olderGateway.getByText('Could not verify that this conversation is still active.').waitFor();
    await matching.keyboard.press('Escape');
    await matching.unroute(staleSettings);

    const geometry = await matching.evaluate(async () => {
      const input = document.getElementById('message');
      const { autoResize } = await import('/static/js/ui.js?v=20260916largetoolscroll1');
      input.value = 'Single synthetic line';
      autoResize(input);
      const before = parseFloat(input.style.height);
      input.value = Array.from({length: 5}, () => 'Synthetic line').join('\n');
      autoResize(input);
      return {
        before, after: parseFloat(input.style.height), ids: document.querySelectorAll('#message').length,
        hidden: input._resizeClone.getAttribute('aria-hidden'),
        cloneDisabled: input._resizeClone.disabled,
      };
    });
    assert.equal(geometry.ids, 1);
    assert.equal(geometry.hidden, 'true');
    assert.equal(geometry.cloneDisabled, true);
    assert.ok(geometry.after > geometry.before, JSON.stringify(geometry));

    let missingHistory = [];
    const missing = await context.newPage();
    missing.on('request', request => {
      if (new URL(request.url()).pathname.startsWith('/api/history/')) missingHistory.push(request.url());
    });
    await missing.goto(link.origin + '/#conversation=unknown-fixture-id');
    await missing.waitForFunction(() =>
      document.getElementById('current-meta')?.textContent === 'Conversation unavailable' &&
      window.sessionModule?.getCurrentSessionId() === null &&
      window.sessionModule.savedConversationSubmitBlocked() === true);
    assert.deepEqual(missingHistory, []);
    assert.equal(await missing.locator('#message').isDisabled(), true);
    const missingPrompt = await openCliHandoff(missing);
    await missingPrompt.getByText('Open a saved conversation first.').waitFor();
    assert.equal(await missingPrompt.getByRole('button', {name: 'Copy history command'}).count(), 0);
    await missing.keyboard.press('Escape');
    await missing.evaluate(async () => {
      document.getElementById('message').value = 'Must not be sent';
      await window.chatModule.handleChatSubmit(new Event('submit', { cancelable: true }));
    });
    await missing.evaluate(() => document.getElementById('sidebar-new-chat-btn').click());
    await missing.waitForFunction(() =>
      location.hash === '' && !window.sessionModule.savedConversationSubmitBlocked()
      && !document.getElementById('message').disabled);
    assert.deepEqual(writes, [], 'choosing New Chat should only reset the composer');

    const disappeared = await context.newPage();
    await disappeared.route(url => url.pathname === '/api/history/' + sessionId,
      route => route.fulfill({ status: 404, json: { detail: 'missing' } }));
    await disappeared.goto(link.href);
    await disappeared.waitForFunction(id =>
      window.sessionModule?.getCurrentSessionId() === id &&
      window.__odysseusSessionRenderPendingId === '' &&
      window.__odysseusSessionReadyId !== id &&
      window.sessionModule.savedConversationSubmitBlocked() === true, sessionId);
    assert.equal(await disappeared.locator('#message').isDisabled(), true);
    assert.equal(new URL(disappeared.url()).hash, link.hash);
    await disappeared.evaluate(async () => {
      document.getElementById('message').value = 'Must not be sent after a 404';
      await window.chatModule.handleChatSubmit(new Event('submit', { cancelable: true }));
    });
    assert.deepEqual(writes, []);
  } finally {
    await browser.close();
  }
});
