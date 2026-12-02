import assert from 'node:assert/strict';
import test from 'node:test';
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
      await modal.getByRole('button', { name: 'Clear default' }).click();
      await modal.getByText('Account default cleared.').waitFor();
      page.once('dialog', dialog => dialog.accept());
      await modal.getByRole('button', { name: 'Delete profile' }).click();
      await modal.getByText('Profile deleted.').waitFor();
      assert.equal((await page.request.get(origin + '/api/v1/agent-profiles/' + profileId)).status(), 404);
      await page.keyboard.press('Escape');
      assert.equal(await modal.isVisible(), false);
      assert.equal(await page.evaluate(() => document.activeElement.id), 'overflow-plus-btn');
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
    }
  });
}
