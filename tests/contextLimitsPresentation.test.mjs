import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { tokenCount, sourceLabel, outputSliderSpec } from '../static/js/contextLimitsPresentation.mjs';

test('unknown is not an unlimited context or output limit', () => {
  assert.equal(tokenCount(null), 'Unknown');
  assert.equal(tokenCount(undefined), 'Unknown');
  assert.equal(tokenCount(0), 'Unknown');
  assert.equal(outputSliderSpec(null, null).enabled, true);
  assert.equal(outputSliderSpec(null, null).providerMax, null);
  assert.equal(outputSliderSpec(null, null).max, 32768);
  assert.equal(outputSliderSpec(null, null).label, 'Provider default · max unknown');
});
test('provider 16K and 128K output limits have different slider caps', () => {
  const a = outputSliderSpec(16384, null);
  const b = outputSliderSpec(131072, null);
  assert.equal(a.max, 16384);
  assert.equal(b.max, 131072);
  assert.equal(a.label, 'Provider default');
  assert.equal(b.label, 'Provider default');
  assert.equal(a.min, 0);
  assert.equal(b.min, 0);
});
test('stored override exceeding new model cap is visibly distinguished', () => {
  const spec = outputSliderSpec(4096, 32000);
  assert.equal(spec.value, 4096);
  assert.match(spec.label, /capped at 4,096/);
  assert.equal(outputSliderSpec(8192, 2048).label,'2,048');
});
test('provenance is transparent and not mislabelled provider', () => {
  assert.equal(sourceLabel('provider'), 'Provider');
  assert.equal(sourceLabel('models_dev'), 'models.dev');
  assert.equal(sourceLabel('built_in'), 'Built-in estimate');
  assert.equal(sourceLabel('unknown'), 'Unknown');
});
test('chat context uses model limits without fixed 8448 sentinel', () => {
  const js = readFileSync(new URL('../static/js/chat.js', import.meta.url), 'utf8');
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
  assert.match(js, /outputSliderSpec\(d\.max_output_tokens, d\.max_tokens_override\)/);
  assert.match(js, /tokenCount\(d\.context_length\)/);
  assert.match(js, /sourceLabel\(d\.context_source\)/);
  assert.doesNotMatch(js, /No limit.*max_tokens_override/);
  assert.match(html, /id="chat-context-pill"/);
});
test('TUI and CLI consume the same owner scoped limits resource', () => {
  const a = readFileSync(new URL('../packages/mnerys-cli/mnerys_cli/async_client.py', import.meta.url), 'utf8');
  const b = readFileSync(new URL('../packages/mnerys-cli/mnerys_cli/client.py', import.meta.url), 'utf8');
  const t = readFileSync(new URL('../packages/mnerys-cli/mnerys_cli/tui/chat.py', import.meta.url), 'utf8');
  assert.match(a, /await self\._request\("GET", GatewayClient\._model_limits_path\(session_id\)\)/);
  assert.match(a, /return GatewayClient\._require_model_limits\(response, session_id\)/);
  assert.match(b, /self\._request\("GET", self\._model_limits_path\(session_id\)\)/);
  assert.match(b, /return self\._require_model_limits\(response, session_id\)/);
  assert.match(b, /\/api\/v1\/sessions\/\{session_id\}\/limits/);
  assert.match(t, /max_output_tokens/);
  assert.match(t, /on_model_changed/);
});
