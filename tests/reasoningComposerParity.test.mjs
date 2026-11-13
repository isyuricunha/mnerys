import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const root = new URL('../', import.meta.url);
const read = (path) => readFileSync(new URL(path, root), 'utf8');

test('one global reasoning picker is located in the chat composer, not the context popup', () => {
  const page = read('static/index.html');
  assert.equal((page.match(/id="reasoning-effort-wrap"/g) || []).length, 1);
  const composerStart = page.indexOf('<div class="chat-input-bottom"');
  const composerEnd = page.indexOf('<!-- Hidden checkboxes for state -->', composerStart);
  const widget = page.indexOf('id="reasoning-effort-wrap"');
  assert.ok(composerStart >= 0 && widget > composerStart && widget < composerEnd);
  const chat = read('static/js/chat.js');
  assert.ok(!chat.includes("popup.appendChild(effort)"));
  assert.ok(!chat.includes("effortHome.appendChild(effort)"));
});

test('the browser, CLI and TUI all use the same authenticated Gateway reasoning URL', () => {
  const picker = read('static/js/modelPicker.js');
  const settings = read('static/js/settings.js');
  const cli = read('packages/mnerys-cli/mnerys_cli/client.py');
  const tui = read('packages/mnerys-cli/mnerys_cli/async_client.py');
  for (const source of [picker, settings, cli, tui]) {
    assert.ok(source.includes('/api/v1/reasoning'));
  }
  assert.ok(picker.includes("method: 'PUT'"));
  assert.ok(settings.includes("method: 'PUT'"));
  assert.ok(cli.includes('"PUT", "/api/v1/reasoning"'));
  assert.ok(tui.includes('"PUT", "/api/v1/reasoning"'));
});

test('provider rename preserves endpoint ID and credentials by patching only name', () => {
  const admin = read('static/js/admin.js');
  const route = read('routes/model_routes.py');
  assert.ok(admin.includes('data-adm-rename-ep='));
  assert.ok(admin.includes('body: JSON.stringify({ name })'));
  assert.ok(route.includes('ep.name = label'));
  assert.ok(!admin.includes('body: JSON.stringify({ name, api_key'));
});

test('per-model reasoning state does not get rewritten by global control', () => {
  const picker = read('static/js/modelPicker.js');
  assert.ok(picker.includes('getSelectedReasoningEffort()'));
  assert.ok(picker.includes('return null;'));
  assert.ok(!picker.includes('/generation-settings'));
  assert.ok(picker.includes("['auto', 'Auto']"));
  assert.ok(picker.includes("['max', 'Max']"));
});
