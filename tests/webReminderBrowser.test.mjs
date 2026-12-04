import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { chromium } from 'playwright';

test('private scheduled receipt renders only inside Mnerys without logging twice', async () => {
  const base = process.env.MNERYS_WEB_NOTICE_BROWSER_FIXTURE;
  assert.ok(base);
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage();
    await page.addInitScript(() => {
      window.osNotices = 0;
      window.Notification = class {
        static permission = 'granted';
        constructor() { window.osNotices++; }
      };
    });
    const posted = [];
    page.on('request', request => {
      if (request.method() === 'POST' && request.url().includes('/notification-logs')) posted.push(request.url());
    });
    const checked = page.waitForResponse(r => r.url().includes('/api/tasks/notifications?in_app_receipts=1'));
    await page.goto(base);
    assert.equal((await checked).status(), 200);
    await page.locator('#toast .toast-message').getByText('Fixture reminder: A private note <for this workspace>.').waitFor();
    assert.equal(await page.evaluate(() => window.osNotices), 0);
    assert.equal(await page.locator('#toast .toast-message > *').count(), 0);
    assert.deepEqual(posted, []);
    const persisted = await page.request.get(base + '/api/tasks/notification-logs');
    const { notifications } = await persisted.json();
    assert.equal(notifications.length, 1);
    assert.equal(notifications[0].body, 'A private note <for this workspace>.');
    const expectedReceipt = process.env.MNERYS_FIXTURE_RECEIPT_TIME;
    const cli = spawnSync(process.env.MNERYS_FIXTURE_CLI, ['reminders', 'list', '--json'], {
      encoding: 'utf8', timeout: 5000,
    });
    assert.equal(cli.status, 0, cli.stderr);
    const saved = JSON.parse(cli.stdout).reminders.find(row => row.name === 'Fixture reminder');
    assert.equal(saved.receipt_recorded_at, expectedReceipt);
    assert.notEqual(saved.scheduled_at, expectedReceipt);
    await page.goto(base + '/reminders');
    await page.getByRole('button', {name: 'Private reminders'}).click();
    const row = page.getByRole('listitem').filter({hasText: 'Fixture reminder'});
    await row.getByText(/In-app receipt recorded/).waitFor();
    assert.equal(await row.locator('time').getAttribute('datetime'), expectedReceipt);

  } finally {
    await browser.close();
  }
});

test('mobile Web form preserves the exact idempotency key after a lost response', async () => {
  const base = process.env.MNERYS_WEB_NOTICE_BROWSER_FIXTURE;
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage({viewport: {width: 360, height: 700}, timezoneId: 'America/Sao_Paulo'});
    const creates = [];
    await page.route('**/api/v1/workflows/reminders', async route => {
      if (route.request().method() !== 'POST') return route.continue();
      creates.push(route.request().postDataJSON());
      const server = await route.fetch();
      if (creates.length === 1) {
        assert.equal(server.status(), 201);
        return route.abort();
      }
      assert.equal(server.status(), 200);
      return route.fulfill({response: server});
    });

    await page.goto(base + '/reminders');
    await page.getByRole('button', {name: 'Private reminders'}).click();
    const dialog = page.getByRole('dialog', {name: 'Private reminders'});
    await dialog.getByRole('status').getByText('Reminders loaded.').waitFor();
    const box = await dialog.boundingBox();
    assert.ok(box && box.x >= 0 && box.x + box.width <= 360);
    await dialog.getByLabel('Title').fill('CLI and Web fixture');
    await dialog.getByLabel('Reminder text').fill('Same exact request.');
    const plan = await page.evaluate(() => {
      const raw = new Date(Date.now() + 2 * 3600_000);
      const pad = value => String(value).padStart(2, '0');
      const local = [raw.getFullYear(), pad(raw.getMonth() + 1), pad(raw.getDate())].join('-') +
        'T' + pad(raw.getHours()) + ':' + pad(raw.getMinutes());
      return {local, utc: new Date(local).toISOString()};
    });
    await dialog.getByLabel('Date and time on this device').fill(plan.local);
    const preview = await dialog.locator('#web-reminder-preview').textContent();
    assert.ok(preview.includes(plan.utc));
    await dialog.getByRole('button', {name: 'Schedule reminder'}).click();
    await dialog.getByText('Schedule not confirmed. Retry the exact request to avoid a duplicate.').waitFor();
    assert.equal(await dialog.getByLabel('Reminder text').isEnabled(), false);
    await dialog.getByRole('button', {name: 'Retry same request'}).click();
    await dialog.getByText(/Reminder scheduled for/).waitFor();
    assert.equal(creates.length, 2);
    assert.deepEqual(creates[0], creates[1]);
    assert.equal(creates[0].scheduled_at, plan.utc);
    const changes = [];
    await page.route('**/api/v1/workflows/reminders/gwr-*', async route => {
      if (route.request().method() !== 'PATCH') return route.continue();
      changes.push(route.request().postDataJSON());
      const server = await route.fetch();
      assert.equal(server.status(), 200);
      if (changes.length === 1) return route.abort();
      return route.fulfill({response: server});
    });
    await dialog.getByLabel('Change reminder time: CLI and Web fixture').click();
    const later = await page.evaluate(original => {
      const value = new Date(Date.parse(original) + 60 * 60_000);
      const pad = n => String(n).padStart(2, '0');
      return [value.getFullYear(), pad(value.getMonth() + 1), pad(value.getDate())].join('-') +
        'T' + pad(value.getHours()) + ':' + pad(value.getMinutes());
    }, plan.utc);
    await dialog.getByLabel('New date and time on this device').fill(later);
    await dialog.getByRole('button', {name: 'Save new time'}).click();
    await dialog.getByText('New time not confirmed. Retry the same time or reload to check.').waitFor();
    await dialog.getByRole('button', {name: 'Save new time'}).click();
    await dialog.getByText(/Reminder moved to/).waitFor();
    assert.deepEqual(changes, [changes[0], changes[0]]);
    assert.equal(changes[0].expected_revision, 0);
    assert.equal(Date.parse(changes[0].scheduled_at) - Date.parse(plan.utc), 60 * 60_000);
    const persisted = await page.request.get(base + '/api/v1/workflows/reminders');
    const entries = (await persisted.json()).reminders.filter(row => row.name === 'CLI and Web fixture');
    assert.equal(entries.length, 1);
    assert.equal(entries[0].revision, 1);
    const cli = (...args) => spawnSync(process.env.MNERYS_FIXTURE_CLI, ['reminders', ...args], {
      encoding: 'utf8', timeout: 5000,
    });
    const id = entries[0].id;
    const movedAt = new Date(Date.parse(entries[0].scheduled_at) + 60 * 60_000).toISOString();
    const movedWithCli = cli('reschedule', id, '--at', movedAt, '--expected-revision', '1', '--json');
    assert.equal(movedWithCli.status, 0, movedWithCli.stderr);
    assert.equal(JSON.parse(movedWithCli.stdout).revision, 2);
    const staleCli = cli('cancel', id, '--expected-revision', '1');
    assert.equal(staleCli.status, 1, staleCli.stderr);
    assert.match(staleCli.stderr, /Gateway error 409/);
    await dialog.getByRole('button', {name: 'Cancel reminder: CLI and Web fixture'}).click();
    await dialog.getByText('The reminder changed or is no longer pending. Reload the list.').waitFor();
    await dialog.getByRole('button', {name: 'Reload reminders'}).click();
    await dialog.getByText('Reminders loaded.').waitFor();
    const held = cli('pause', id, '--expected-revision', '2', '--json');
    assert.equal(held.status, 0, held.stderr);
    assert.equal(JSON.parse(held.stdout).revision, 3);
    await dialog.getByRole('button', {name: 'Pause reminder: CLI and Web fixture'}).click();
    await dialog.getByText('Reminder paused.').waitFor();
    await dialog.getByText(/Paused · Previous time/).waitFor();

    await dialog.getByLabel('Resume reminder: CLI and Web fixture').click();
    await dialog.getByLabel('New date and time on this device').fill(later);
    await dialog.getByRole('button', {name: 'Resume reminder', exact: true}).click();
    await dialog.getByText(/Reminder resumed for/).waitFor();
    const listed = cli('list', '--json');
    assert.equal(listed.status, 0, listed.stderr);
    const armed = JSON.parse(listed.stdout).reminders.find(row => row.id === id);
    assert.equal(armed.status, 'active');
    assert.equal(armed.revision, 4);

    await dialog.getByRole('button', {name: 'Pause reminder: CLI and Web fixture'}).click();
    await dialog.getByText('Reminder paused.').waitFor();
    const resumed = cli('resume', id, '--at', movedAt, '--expected-revision', '5', '--json');
    assert.equal(resumed.status, 0, resumed.stderr);
    assert.equal(JSON.parse(resumed.stdout).revision, 6);
    await dialog.getByRole('button', {name: 'Reload reminders'}).click();
    await dialog.getByText('Reminders loaded.').waitFor();
    await dialog.getByRole('button', {name: 'Cancel reminder: CLI and Web fixture'}).click();
    await dialog.getByText('Reminder cancelled.').waitFor();
    const repeated = cli('cancel', id, '--expected-revision', '6', '--json');
    assert.equal(repeated.status, 0, repeated.stderr);
    assert.equal(JSON.parse(repeated.stdout).status, 'cancelled');
    await dialog.getByText(/Cancelled ·/).waitFor();
    await page.keyboard.press('Escape');
    await dialog.waitFor({state: 'hidden'});
    await page.waitForFunction(() => document.activeElement?.id === 'overflow-plus-btn');
  } finally {
    await browser.close();
  }
});

test('notification polling cancels stopped or stalled reads without rendering stale receipts', async () => {
  const browser = await chromium.launch({
    headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  });
  try {
    const page = await browser.newPage();
    await page.clock.install();
    await page.goto(process.env.MNERYS_WEB_NOTICE_BROWSER_FIXTURE + '/reminders');
    await page.evaluate(async () => {
      const {default: tasks} = await import('/static/js/tasks.js');
      const originalFetch = window.fetch.bind(window);
      window.noticePoll = {tasks, reads: [], shown: []};
      const toast = document.createElement('div');
      toast.id = 'toast';
      document.body.append(toast);
      new MutationObserver(changes => {
        for (const {addedNodes} of changes) {
          for (const node of addedNodes) {
            if (node.matches?.('.toast-message')) window.noticePoll.shown.push(node.textContent);
          }
        }
      }).observe(toast, {childList: true});
      window.fetch = (url, options) => {
        if (!String(url).includes('/api/tasks/notifications')) return originalFetch(url, options);
        return new Promise(resolve => window.noticePoll.reads.push({signal: options.signal, resolve}));
      };
      tasks.startNotificationPolling();
      tasks.stopNotificationPolling();
    });
    await page.clock.runFor(1500);
    const state = await page.evaluate(() => window.noticePoll.reads.length);
    assert.equal(state, 0, 'stopping before the first tick must not drain the inbox');

    await page.evaluate(() => window.noticePoll.tasks.startNotificationPolling());
    await page.clock.runFor(1500);
    assert.equal(await page.evaluate(() => window.noticePoll.reads.length), 1);

    await page.evaluate(() => window.noticePoll.tasks.stopNotificationPolling());
    assert.equal(await page.evaluate(() => window.noticePoll.reads[0].signal?.aborted), true);
    await page.evaluate(() => {
      const {reads, tasks} = window.noticePoll;
      reads[0].resolve(Response.json({notifications: [{
        status: 'success', delivery: 'in_app_only', task_name: 'Old', body: 'stale receipt',
      }]}));
      tasks.startNotificationPolling();
    });
    await page.clock.runFor(1500);
    assert.deepEqual(await page.evaluate(() => window.noticePoll.shown), []);
    assert.equal(await page.evaluate(() => window.noticePoll.reads.length), 2);

    // A stalled read has a deadline before the next scheduled read. Its late
    // response must not render or interfere with the newer generation.
    await page.clock.runFor(28500);
    assert.equal(await page.evaluate(() => window.noticePoll.reads[1].signal?.aborted), true);
    assert.equal(await page.evaluate(() => window.noticePoll.reads.length), 3);
    await page.evaluate(() => {
      const {reads} = window.noticePoll;
      for (const [index, task_name] of [[1, 'Expired'], [2, 'Current']]) {
        reads[index].resolve(Response.json({notifications: [{
          status: 'success', delivery: 'in_app_only', task_name, body: 'receipt',
        }]}));
      }
    });
    await page.waitForFunction(() => window.noticePoll.shown.length > 0);
    assert.deepEqual(await page.evaluate(() => window.noticePoll.shown), ['Current: receipt']);
    await page.evaluate(() => window.noticePoll.tasks.stopNotificationPolling());
  } finally {
    await browser.close();
  }
});
