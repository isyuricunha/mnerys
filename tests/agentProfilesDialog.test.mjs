import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { chromium } from 'playwright';

const origin = process.env.MNERYS_PRIVATE_PROFILE_BROWSER_ORIGIN;
for (const width of [1280, 360]) {
  test('Manage profiles and change the submitted chat context at ' + width + 'px', { skip: !origin, timeout: 30000 }, async () => {
    const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
    try {
      const page = await browser.newPage({ viewport: { width, height: 760 }, isMobile: width < 400 });
      const profileId = 'fixture-' + width;
      const errors = [];
      page.on('pageerror', error => errors.push(error));
      await page.goto(origin);
      await page.getByRole('button', { name: 'Private profiles' }).click();
      const modal = page.getByRole('dialog', { name: 'Private profiles' });
      await modal.getByText('Profile selection applies', { exact: false }).waitFor();
      const bounds = await modal.boundingBox();
      assert.ok(bounds.width <= width && bounds.x >= 0 && bounds.height <= 760);
      await modal.getByRole('button', { name: 'New profile' }).click();
      await modal.getByLabel('Name', { exact: true }).fill('Fixture ' + width);
      await modal.getByLabel('Profile ID', { exact: true }).fill(profileId);
      await modal.getByLabel('Document text').fill('Private <strong>literal</strong> text.');
      await modal.getByLabel('Context document').selectOption('MEMORY.md');
      await modal.getByLabel('Document text').fill('A second context document.');
      await modal.getByRole('button', { name: 'Save profile' }).click();
      await modal.getByText('Profile saved.', { exact: true }).waitFor();
      const saved = await page.request.get(origin + '/api/v1/agent-profiles/' + profileId);
      assert.equal(saved.headers()['cache-control'], 'no-store');
      assert.deepEqual((await saved.json()).documents, { 'SOUL.md': 'Private <strong>literal</strong> text.', 'MEMORY.md': 'A second context document.' });
      // The Gateway can commit a write even when the browser receives a
      // contradictory receipt. Do not switch to that receipt's profile or
      // overwrite the draft; recovering must remain an explicit read.
      const saveUrl = origin + '/api/v1/agent-profiles/' + profileId;
      let saveAttempts = 0;
      const draft = modal.getByLabel('Document text');
      const edit = modal.getByLabel('Edit a saved profile');
      await draft.fill('Exact draft retained without a confirmed receipt.');
      await page.route(saveUrl, async route => {
        if (route.request().method() !== 'PUT') return route.continue();
        saveAttempts++;
        const saved = await route.fetch();
        assert.equal(saved.status(), 200);
        await route.fulfill({response: saved, json: {...await saved.json(), id: 'unrelated-profile', documents: {}}});
      });
      await modal.getByRole('button', {name: 'Save profile'}).click();
      await modal.getByText('Profile save was not confirmed. Copy your draft before reloading.', {exact: true})
        .waitFor({timeout: 1500});
      assert.equal(await edit.inputValue(), profileId);
      assert.equal(await modal.getByLabel('Profile ID', {exact: true}).inputValue(), profileId);
      assert.equal(await draft.inputValue(), 'Exact draft retained without a confirmed receipt.');
      assert.equal(saveAttempts, 1);
      assert.equal((await (await page.request.get(saveUrl)).json()).documents['SOUL.md'],
        'Exact draft retained without a confirmed receipt.', 'the real Gateway did commit despite the contradictory receipt');
      await page.unroute(saveUrl);
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', {name: 'Reload profiles'}).click();
      await modal.getByText('Profile selection applies', {exact: false}).waitFor();
      await edit.selectOption(profileId);

      await modal.getByRole('button', { name: 'Make default' }).click();
      await modal.getByText('Account default updated.').waitFor();
      assert.deepEqual(await page.evaluate(() => window.makeTurn('chat-one')), {use_default_profile: 'true'});
      assert.deepEqual(await page.evaluate(() => window.makeTurn('chat-one', {incognito: true})), {});
      assert.deepEqual(await page.evaluate(() => window.makeTurn('chat-one', {restricted: true})), {});
      await modal.getByLabel('Profile for this chat').selectOption(profileId);
      assert.deepEqual(await page.evaluate(() => window.makeTurn('chat-one')), {profile_id: profileId});
      assert.deepEqual(await page.evaluate(() => window.makeTurn('chat-two')), {use_default_profile: 'true'});
      await modal.getByLabel('Profile for this chat').selectOption(':none');
      assert.deepEqual(await page.evaluate(() => window.makeTurn('chat-one')), {});
      await page.request.post(origin + '/fixture/edit/' + profileId);
      await modal.getByLabel('Document text').fill('Unsaved draft retained.');
      await modal.getByRole('button', { name: 'Save profile' }).click();
      await modal.getByText('Changed in another window.', { exact: false }).waitFor();
      assert.equal(await modal.getByLabel('Document text').inputValue(), 'Unsaved draft retained.');
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Reload profiles' }).click();
      await modal.getByText('Profile selection applies', { exact: false }).waitFor();
      await modal.getByLabel('Edit a saved profile').selectOption(profileId);
      await modal.getByText('Local memory', { exact: true }).click();
      await modal.getByText('Off. Future turns', { exact: false }).waitFor();
      assert.equal(await modal.getByRole('button', { name: 'Restore backup' }).isEnabled(), false);
      const bankUrl = saveUrl + '/memories';
      const bankStatus = modal.locator('#agent-profile-memory-status');
      const refreshBank = modal.getByRole('button', {name: 'Refresh memories'});
      await page.route(bankUrl, async route => {
        const response = await route.fetch();
        assert.equal(response.status(), 200);
        await route.fulfill({response, json: {...await response.json(), profile_id: 'different-profile',
          memories: [{id: 'foreign-fixture', category: 'fact', text: 'Different bank fixture text.', timestamp: 1}]}});
      }, {times: 1});
      await refreshBank.click();
      await bankStatus.getByText('Could not confirm the selected profile’s memory bank. Refresh before trying again.',
        {exact: true}).waitFor({timeout: 1500});
      assert.equal(await modal.getByText('Different bank fixture text.', {exact: true}).count(), 0);
      assert.equal(await modal.getByRole('button', {name: 'Download backup'}).isEnabled(), false);
      await refreshBank.click();
      await modal.getByText('Off. Future turns', {exact: false}).waitFor();
      // A genuine settings write can succeed even when its response does not
      // confirm the desired value. Do not update the draft's reviewed revision.
      const consentUrl = saveUrl + '/memory-consent';
      let consentWrites = 0;
      let bankReadsAfterWrite = 0;
      const countRequest = request => {
        if (request.url() === consentUrl && request.method() === 'PUT') consentWrites++;
        if (request.url() === bankUrl && request.method() === 'GET') bankReadsAfterWrite++;
      };
      page.on('request', countRequest);
      await page.route(consentUrl, async route => {
        const response = await route.fetch();
        assert.equal(response.status(), 200);
        const receipt = await response.json();
        assert.equal(receipt.enabled, true);
        await route.fulfill({response, json: {...receipt, enabled: false}});
      }, {times: 1});
      await draft.fill('Draft survives an unconfirmed consent change.');
      await modal.getByRole('button', {name: 'Enable local memory'}).click();
      await bankStatus.getByText('Memory settings were not confirmed. Copy your draft before reloading profiles.',
        {exact: true}).waitFor({timeout: 1500});
      assert.equal(await draft.inputValue(), 'Draft survives an unconfirmed consent change.');
      assert.equal(await modal.getByLabel('Profile ID', {exact: true}).inputValue(), profileId);
      assert.equal(await modal.getByRole('button', {name: 'Download backup'}).isEnabled(), false);
      assert.equal(await refreshBank.isEnabled(), false);
      assert.equal((await (await page.request.get(saveUrl)).json()).memory_enabled, true);
      assert.equal(consentWrites, 1);
      assert.equal(bankReadsAfterWrite, 0, 'an unconfirmed write does not silently reconcile');
      page.off('request', countRequest);
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', {name: 'Reload profiles'}).click();
      await modal.getByText('Profile selection applies', {exact: false}).waitFor();
      await edit.selectOption(profileId);
      await modal.getByText('Local memory', {exact: true}).click();
      await modal.getByText('On. Future turns', {exact: false}).waitFor();
      await modal.getByRole('button', {name: 'Disable local memory'}).click();
      await modal.getByText('Local memory disabled.').waitFor();
      await modal.getByLabel('Document text').fill('Draft survives a consent change.');
      await modal.getByRole('button', { name: 'Enable local memory' }).click();
      await modal.getByText('Local memory enabled.').waitFor();
      assert.equal(await modal.getByLabel('Document text').inputValue(), 'Draft survives a consent change.');
      const maxAge = modal.getByLabel('Memory retention (days)');
      assert.equal(await maxAge.inputValue(), '');
      await maxAge.fill('30');
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Save retention' }).click();
      await modal.getByText('Memory retention saved.').waitFor();
      const configured = await page.request.get(origin + '/api/v1/agent-profiles/' + profileId);
      assert.equal((await configured.json()).memory_max_age_days, 30);
      assert.equal(await modal.getByLabel('Document text').inputValue(), 'Draft survives a consent change.');
      const entry = 'An example <img src=x onerror=alert(1)> with literal markup.';
      await modal.getByLabel('New memory').fill(entry);
      await modal.getByLabel('Memory category').selectOption('project');
      await modal.getByRole('button', { name: 'Save memory' }).click();
      await modal.getByText('Memory saved.', { exact: true }).waitFor();
      await modal.getByText(entry, { exact: true }).waitFor();
      assert.equal(await modal.getByRole('list', { name: 'Saved memories' }).locator('img').count(), 0);
      const downloadPromise = page.waitForEvent('download');
      await modal.getByRole('button', { name: 'Download backup' }).click();
      const download = await downloadPromise;
      const exported = JSON.parse(await readFile(await download.path(), 'utf8'));
      assert.equal(download.suggestedFilename(), profileId + '-memory.json');
      assert.equal(exported.profile_id, profileId);
      assert.equal(exported.memories[0].text, entry);
      assert.equal(exported.memories[0].category, 'project');
      await modal.getByRole('button', { name: 'Disable local memory' }).click();
      await modal.getByText('Local memory disabled.').waitFor();
      await modal.getByText(entry, { exact: true }).waitFor();
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Delete profile' }).click();
      await modal.getByText("Forget this profile's saved memories before deleting it").waitFor();
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Forget memory' }).click();
      await modal.getByText('Memory forgotten.').waitFor();
      assert.equal(await modal.getByText(entry, { exact: true }).count(), 0);
      await modal.getByRole('button', { name: 'Enable local memory' }).click();
      await modal.getByText('Local memory enabled.').waitFor();
      const restore = async data => {
        const prompt = page.waitForEvent('dialog').then(async dialog => {
          const message = dialog.message();
          await dialog.accept();
          assert.ok(message.includes(profileId));
        });
        const chooser = page.waitForEvent('filechooser');
        await modal.getByRole('button', { name: 'Restore backup' }).click();
        await (await chooser).setFiles({name: 'memory.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(data))});
        await prompt;
      };
      await restore(exported);
      await modal.getByText('Backup restored. Added: 1. Unchanged: 0.').waitFor();
      await modal.getByText(entry, { exact: true }).waitFor();
      await restore({...exported, memories: [{...exported.memories[0], text: 'Conflicting text'}]});
      await modal.getByText('A memory ID has different contents; nothing was restored').waitFor();
      await modal.getByText(entry, { exact: true }).waitFor();
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Forget memory' }).click();
      await modal.getByText('Memory forgotten.').waitFor();
      await page.request.post(origin + '/fixture/edit/' + profileId);
      await modal.getByLabel('New memory').fill('Unsaved memory retained.');
      await modal.getByRole('button', { name: 'Save memory' }).click();
      await modal.locator('#agent-profile-memory-status').getByText('Changed in another window.', { exact: false }).waitFor();
      assert.equal(await modal.getByLabel('New memory').inputValue(), 'Unsaved memory retained.');
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Reload profiles' }).click();
      await modal.getByText('Profile selection applies', { exact: false }).waitFor();
      await modal.getByLabel('Edit a saved profile').selectOption(profileId);
      await modal.getByRole('button', { name: 'Clear default' }).click();
      await modal.getByText('Account default cleared.').waitFor();
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Delete profile' }).click();
      await modal.getByText('Profile deleted.').waitFor();
      assert.equal((await page.request.get(origin + '/api/v1/agent-profiles/' + profileId)).status(), 404);
      // Native close cleanup is queued. A fresh opening must not inherit a
      // draft that the user already agreed to discard on the previous close.
      await modal.getByRole('button', {name: 'New profile'}).click();
      await modal.getByLabel('Name', {exact: true}).fill('Discard this temporary draft');
      let confirmations = 0;
      const discard = async dialog => { confirmations++; await dialog.accept(); };
      page.on('dialog', discard);
      let resumeRead;
      const waiting = new Promise(resolve => { resumeRead = resolve; });
      const listUrl = origin + '/api/v1/agent-profiles';
      await page.route(listUrl, async route => {
        await waiting;
        await route.continue();
      });
      try {
        await page.evaluate(() => new Promise(resolve => {
          document.getElementById('agent-profiles-dialog').addEventListener('close', () => resolve(), {once: true});
          document.getElementById('agent-profiles-close').click();
          document.getElementById('overflow-agent-profiles-btn').click();
        }));
        assert.equal(confirmations, 1);
        await modal.getByText('Loading profiles…', {exact: true}).waitFor({timeout: 1000});
        assert.equal(await modal.locator('#agent-profiles-form').isVisible(), false);
        assert.equal(await modal.getByRole('button', {name: 'New profile'}).isEnabled(), false);
      } finally {
        resumeRead();
        page.off('dialog', discard);
      }
      await modal.getByText('Profile selection applies', {exact: false}).waitFor();
      assert.equal(await modal.getByRole('button', {name: 'New profile'}).isEnabled(), true);
      await page.unroute(listUrl);
      await page.keyboard.press('Escape');
      await modal.waitFor({ state: 'hidden' });
      // The native dialog queues its close event after hiding and restoring
      // browser focus. Wait for the application's exact launcher focus.
      await page.waitForFunction(() => document.activeElement.id === 'overflow-plus-btn');
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
    }
  });
}
