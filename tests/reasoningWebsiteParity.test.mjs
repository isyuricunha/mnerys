import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync, existsSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(fileURLToPath(new URL('../', import.meta.url)));
const read = (path) => readFileSync(resolve(root, path), 'utf8');

test('website has a real Jekyll page for account-wide reasoning', () => {
  const guide = read('website/reasoning.md');
  assert.match(guide, /^---\nlayout: default\n---/);
  for (const item of ['mnerys reasoning max', 'Utility', 'Research', 'TUI', 'Rename']) {
    assert.ok(guide.includes(item), item);
  }
  const home = read('website/index.html');
  assert.match(home, /href="reasoning\.html"/);
  assert.ok(existsSync(resolve(root, 'website/reasoning.md')));
});

test('composer has responsive reasoning button on narrow/mobile bars', () => {
  const css = read('static/css/01-agent-chat.css');
  const page = read('static/index.html');
  assert.match(css, /@container chatbar \(max-width: 520px\)/);
  assert.match(css, /\.chat-input-right \.reasoning-effort-prefix \{ display: none; \}/);
  assert.ok(page.includes('id="reasoning-effort-current"'));
  assert.ok(!page.includes('id="reasoning-effort-home"'));
});

test('roadmap and architecture document one shared Gateway preference', () => {
  const roadmap = read('docs/ROADMAP.md');
  const architecture = read('docs/architecture/NATIVE_TOOL_CATALOG.md');
  assert.ok(roadmap.includes('account-global reasoning preference'));
  assert.ok(architecture.includes('/api/v1/reasoning'));
  assert.ok(architecture.includes('Web') && architecture.includes('CLI') && architecture.includes('TUI'));
});

test('site content does not contain internal hosts or user credentials', () => {
  for (const path of ['website/reasoning.md', 'website/index.html']) {
    const source = read(path);
    assert.doesNotMatch(source, /\b100\.\d+\.\d+\.\d+\b/);
    const privateKeyMarker = ['BEGIN', 'PRIVATE', 'KEY'].join(' ');
    assert.ok(!source.includes(privateKeyMarker));
    assert.doesNotMatch(source, /sk-(?:proj|svcacct)-[A-Za-z0-9_-]+/);
  }
});
