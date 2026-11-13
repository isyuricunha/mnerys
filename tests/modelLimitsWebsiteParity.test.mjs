import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
const read = (path) => readFileSync(new URL('../' + path, import.meta.url), 'utf8');

test('website documents session-specific context and output limits', () => {
  const docs = read('website/reasoning.md');
  const home = read('website/index.html');
  const roadmap = read('docs/ROADMAP.md');
  assert.match(docs, /\/api\/v1\/sessions\/\{session_id\}\/limits/);
  assert.match(docs, /mnerys limits --session SESSION_ID/);
  assert.match(home, /href="reasoning\.html"/);
  assert.match(home, /context and output caps refresh when models change/);
  assert.match(roadmap, /dynamic context and output limits/);
  assert.ok(existsSync(new URL('../website/reasoning.md', import.meta.url)));
});

test('Web context header refreshes after model switching, not only after sending', () => {
  const modelPicker = read('static/js/modelPicker.js');
  const sessions = read('static/js/sessions.js');
  const chat = read('static/js/chat.js');
  assert.match(modelPicker, /refreshChatContextHeader\('model-pick'\)/);
  assert.match(sessions, /refreshChatContextHeader\(/);
  assert.match(chat, /_contextHeaderSeq/);
  assert.match(chat, /if \(seq !== _contextHeaderSeq\) return/);
  assert.match(chat, /outputSliderSpec\(d\.max_output_tokens, d\.max_tokens_override\)/);
});

test('Chat Context remains scrollable in narrow mobile viewports', () => {
  const css = read('static/css/01-agent-chat.css');
  assert.match(css, /\.chat-context-popup \{[^}]*max-height: calc\(100vh - 20px\)/s);
  assert.match(css, /\.chat-context-popup \{[^}]*overflow-y: auto/s);
});

test('TUI model switch invalidates previously displayed limit', () => {
  const tui = read('packages/mnerys-cli/mnerys_cli/tui/chat.py');
  assert.match(tui, /on_model_changed/);
  assert.match(tui, /self\.model_limits = None/);
  assert.match(tui, /self\._refresh_model_limits\(\)/);
  assert.match(tui, /max_output_source/);
});

test('new public documentation contains no personal infrastructure details', () => {
  for (const name of ['website/reasoning.md', 'docs/architecture/NATIVE_REASONING.md']) {
    const doc = read(name);
    assert.doesNotMatch(doc, /\/home\/ubuntu\/|100\.\d+\.\d+\.\d+/);
    assert.doesNotMatch(doc, /@proton\.me|TAILSCALE_HOST/);
  }
});
