import assert from 'node:assert/strict';
import test from 'node:test';
import { fetchModelCatalog } from '../static/js/modelCatalogRequest.mjs';

test('model catalog request returns cached-first item list with same-origin auth', async () => {
  let captured;
  const models = [{ endpoint_id: 'test', models: ['model-a'] }];
  const result = await fetchModelCatalog('/api/models?background=false', {
    fetchImpl: async (url, options) => {
      captured = { url, options };
      return { ok: true, json: async () => ({ hosts: [], items: models }) };
    },
  });
  assert.equal(captured.url, '/api/models?background=false');
  assert.equal(captured.options.credentials, 'same-origin');
  assert.equal(captured.options.signal.aborted, false);
  assert.deepEqual(result.items, models);
});

test('an unresponsive provider request is aborted instead of spinning forever', async () => {
  let requestSignal;
  const slowFetch = (_url, { signal }) => new Promise((_resolve, reject) => {
    requestSignal = signal;
    signal.addEventListener('abort', () => {
      const error = new Error('The operation was aborted.');
      error.name = 'AbortError';
      reject(error);
    }, { once: true });
  });
  await assert.rejects(
    fetchModelCatalog('/api/models', { fetchImpl: slowFetch, timeoutMs: 20 }),
    { name: 'AbortError' },
  );
  assert.equal(requestSignal.aborted, true);
});

test('a failed endpoint returns a real error, not an empty successful model catalog', async () => {
  await assert.rejects(
    fetchModelCatalog('/api/models', {
      fetchImpl: async () => ({ ok: false, status: 500 }),
    }),
    /HTTP 500/,
  );
});

test('a malformed model catalog fails closed without inventing models', async () => {
  await assert.rejects(
    fetchModelCatalog('/api/models', {
      fetchImpl: async () => ({ ok: true, json: async () => ({ models: [] }) }),
    }),
    /Unexpected model catalog response/,
  );
});
