// Read-only diagnostics for the authenticated account, never routing administration.
const STATES = new Map([
  ['healthy', 'Healthy'],
  ['degraded', 'Degraded'],
  ['cooling_down', 'Cooling down'],
  ['unavailable', 'Unavailable'],
  ['disabled', 'Disabled'],
  ['unknown', 'Unknown'],
]);

function validObservation(row) {
  return row && typeof row.account_fingerprint === 'string'
    && /^[0-9a-f]{8}$/.test(row.account_fingerprint)
    && STATES.has(row.state)
    && Number.isInteger(row.cooldown_seconds_remaining)
    && row.cooldown_seconds_remaining >= 0
    && row.cooldown_seconds_remaining <= 86400;
}

export function bindProviderHealth(panel) {
  const refresh = panel.querySelector('#set-providerHealthRefresh');
  const status = panel.querySelector('#set-providerHealthStatus');
  const list = panel.querySelector('#set-providerHealthList');
  if (!refresh || !status || !list) return () => {};

  let pending;
  function reset(message = 'No observations loaded.') {
    pending?.abort();
    pending = undefined;
    list.replaceChildren();
    list.hidden = true;
    refresh.removeAttribute('aria-disabled');
    status.textContent = message;
  }

  refresh.addEventListener('click', async () => {
    if (pending) return;
    reset('Loading observations…');
    const controller = new AbortController();
    pending = controller;
    // Preserve focus while the request runs; the handler rejects duplicate clicks.
    refresh.setAttribute('aria-disabled', 'true');
    try {
      const response = await fetch('/api/v1/provider-accounts', {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (!response.ok) throw new Error();
      const body = await response.json();
      if (pending !== controller) return;
      const rows = body?.accounts;
      if (body?.scope !== 'account_observations' || !Array.isArray(rows)
          || rows.length > 2048 || !rows.every(validObservation)) throw new Error();

      const items = document.createDocumentFragment();
      for (const row of rows) {
        const item = document.createElement('li');
        const identifier = document.createElement('code');
        identifier.textContent = row.account_fingerprint;
        item.append(identifier, `: ${STATES.get(row.state)} (cooldown: ${row.cooldown_seconds_remaining} s)`);
        items.append(item);
      }
      list.replaceChildren(items);
      list.hidden = rows.length === 0;
      status.textContent = rows.length === 0 ? 'No recent observations for this account.'
        : `${rows.length} recent ${rows.length === 1 ? 'observation' : 'observations'}.`;
    } catch (_) {
      if (pending === controller) status.textContent = 'Could not load private provider observations.';
    } finally {
      if (pending === controller) {
        pending = undefined;
        refresh.removeAttribute('aria-disabled');
      }
    }
  });

  window.addEventListener('pagehide', () => reset());
  return () => reset();
}
