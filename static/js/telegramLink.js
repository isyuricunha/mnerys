// Pairing credentials are held only in this dialog, never browser storage.
export function initTelegramLink(apiBase, getSessionId, returnFocus) {
  const byId = id => document.getElementById('telegram-link-' + id);
  const dialog = byId('dialog'), trigger = document.getElementById('overflow-telegram-btn');
  if (!dialog || !trigger || trigger.dataset.telegramBound) return;
  trigger.dataset.telegramBound = 'true';
  const close = byId('close'), fields = byId('fields'), status = byId('status');
  const list = byId('list'), empty = byId('empty'), start = byId('start');
  const form = byId('confirm'), code = byId('code'), link = byId('deep-link');
  const base = apiBase + '/api/v1/telegram';
  let sessionId = null, offer = null, busy = false, loaded = false, pairingAllowed = false;
  const say = message => { status.textContent = message; };

  async function request(path, data) {
    const options = { credentials: 'same-origin', cache: 'no-store' };
    if (data) {
      options.method = 'POST';
      options.headers = { 'Content-Type': 'application/json' };
      options.body = JSON.stringify(data);
    }
    const response = await fetch(base + path, options);
    if (!response.ok) {
      const error = new Error(String(response.status));
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  function clearOffer() {
    offer = null;
    link.removeAttribute('href');
    code.value = '';
    form.hidden = true;
  }

  function safeLink(value) {
    const url = new URL(value);
    const startCode = url.searchParams.get('start');
    if (
      url.origin !== 'https://t.me' || url.username || url.password || url.hash
      || !/^\/[A-Za-z0-9_]{5,32}$/.test(url.pathname)
      || Array.from(url.searchParams.keys()).length !== 1
      || !/^[A-Za-z0-9_-]{43}$/.test(startCode || '')
    ) throw new Error('Unexpected pairing link');
    return url.href;
  }

  async function loadLinks() {
    const data = await request('/links?session_id=' + encodeURIComponent(sessionId));
    if (!Array.isArray(data.links) || typeof data.pairing_allowed !== 'boolean') {
      throw new Error('Invalid Telegram link overview');
    }
    pairingAllowed = data.pairing_allowed;
    list.replaceChildren();
    for (const row of data.links) {
      const item = document.createElement('li');
      const label = document.createElement('span');
      label.textContent = 'Chat ' + row.chat_id + (row.active
        ? row.session_id === sessionId ? ' · This conversation' : ' · Another conversation'
        : row.state === 'archived' ? ' · Paused: linked conversation is archived.' : ' · Inactive');
      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.textContent = 'Unlink';
      revoke.setAttribute('aria-label', 'Unlink chat ' + row.chat_id);
      revoke.addEventListener('click', () => {
        if (!window.confirm('Unlink this Telegram chat? Messages already sent will stay in Telegram.')) return;
        run(async () => {
          const result = await request('/link/revoke', {
            session_id: sessionId, linked_session_id: row.session_id, chat_id: row.chat_id,
            incarnation_id: row.incarnation_id, link_id: row.link_id,
          });
          await refreshAfterWrite(result.revoked ? 'Telegram chat unlinked.' : 'This link already changed.');
        });
      });
      item.append(label, revoke);
      list.append(item);
    }
    empty.hidden = data.links.length !== 0;
    loaded = true;
  }

  async function refreshAfterWrite(message) {
    try { await loadLinks(); say(message); }
    catch {
      loaded = pairingAllowed = false;
      say(message + ' Reopen this panel to refresh your links.');
    }
  }

  async function run(action) {
    if (busy) return;
    busy = close.disabled = fields.disabled = true;
    try {
      await action();
    } catch (error) {
      if (error.status === 503) {
        clearOffer();
        loaded = false;
        say('The Telegram connector is not enabled or ready.');
      } else if (error.status === 401 || error.status === 403) {
        clearOffer();
        loaded = false;
        say('Sign in as the browser owner to manage Telegram links.');
      } else if (error.status === 409) {
        say('The request could not be applied. Check the verification code or create a new pairing link.');
      } else {
        say('Could not reach Telegram settings. Try again.');
      }
    } finally {
      busy = close.disabled = false;
      fields.disabled = !loaded;
      start.disabled = !loaded || !pairingAllowed;
    }
  }

  trigger.addEventListener('click', () => {
    if (dialog.open) return;
    sessionId = getSessionId();
    dialog.showModal();
    if (!sessionId) { say('Open a saved conversation to link it to Telegram.'); return; }
    run(async () => {
      say('Loading Telegram links…');
      await loadLinks();
      say(pairingAllowed ? '' : 'Restore this conversation before pairing. You can still unlink chats.');
    });
  });

  close.addEventListener('click', () => { if (!busy) dialog.close(); });
  dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
  dialog.addEventListener('close', () => {
    clearOffer();
    list.replaceChildren();
    empty.hidden = true;
    fields.disabled = true;
    loaded = pairingAllowed = false;
    sessionId = null;
    say('');
    returnFocus?.focus();
  });

  start.addEventListener('click', () => run(async () => {
    if (!loaded || !pairingAllowed) return;
    clearOffer();
    const data = await request('/pairing/start', {session_id: sessionId});
    link.href = safeLink(data.start_url);
    offer = data.pairing_id;
    form.hidden = false;
    say('Pairing link ready. Do not share it.');
  }));

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!loaded || !pairingAllowed || !offer) return;
    const verifier = code.value;
    code.value = '';
    await run(async () => {
      await request('/pairing/confirm', {session_id: sessionId, pairing_id: offer, verification_code: verifier});
      clearOffer();
      await refreshAfterWrite('Telegram linked to this conversation.');
    });
    // Disabling the fieldset during confirmation blurs its controls. If
    // the form still accepts a retry, let the user enter a new code directly.
    if (dialog.open && offer && !fields.disabled) code.focus();
  });
}

// The review stays in Mnerys. Only the opaque one-use controls go to Telegram.
export function appendTelegramNotesReview(card, { apiBase, sessionId, approvalId, getSessionId }) {
  if (!card || typeof sessionId !== 'string' || !sessionId
      || !/^[A-Za-z0-9_-]{43}$/.test(approvalId ?? '')) return;
  const region = document.createElement('details');
  region.className = 'telegram-notes-review';
  const summary = document.createElement('summary');
  summary.textContent = 'Review on Telegram';
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  const destinations = document.createElement('select');
  destinations.setAttribute('aria-label', 'Private Telegram chat');
  const send = document.createElement('button');
  send.type = 'button';
  send.textContent = 'Send this exact review';
  const controls = document.createElement('div');
  controls.className = 'telegram-notes-review-controls';
  controls.hidden = true;
  controls.append(destinations, send);
  region.append(summary, status, controls);
  card.append(region);
  const base = apiBase + '/api/v1/telegram';
  const current = () => card.isConnected && getSessionId() === sessionId;
  let rows = [], busy = false, sentOrUncertain = false;

  region.addEventListener('toggle', async () => {
    if (!region.open || busy || sentOrUncertain) return;
    controls.hidden = true;
    if (!current()) { status.textContent = 'Open this conversation to use its Telegram links.'; return; }
    busy = true;
    try {
      status.textContent = 'Checking private Telegram links…';
      const response = await fetch(base + '/links?session_id=' + encodeURIComponent(sessionId), {
        cache: 'no-store', credentials: 'same-origin',
      });
      const data = response.ok ? await response.json() : {};
      if (!current()) return;
      if (!data.notes_reviews_enabled) { status.textContent = 'Telegram reviews are not enabled.'; return; }
      rows = (Array.isArray(data.links) ? data.links : []).filter(row =>
        row.active === true && row.session_id === sessionId && Number.isSafeInteger(row.chat_id)
        && row.chat_id > 0 && /^[a-f0-9]{32}$/.test(row.link_id ?? '')
      );
      if (rows.length === 0) {
        status.textContent = 'Link a private Telegram chat to this conversation first.';
        return;
      }
      destinations.replaceChildren(new Option('Choose a Telegram chat', ''), ...rows.map(
        row => new Option('Chat ' + String(row.chat_id), row.link_id)
      ));
      send.disabled = true;
      status.textContent = 'Review the full Notes action above. Telegram will receive buttons only; the result stays in Mnerys.';
      controls.hidden = false;
    } catch {
      status.textContent = 'Could not load Telegram destinations.';
    } finally {
      busy = false;
    }
  });

  destinations.addEventListener('change', () => { send.disabled = busy || !destinations.value || sentOrUncertain; });
  send.addEventListener('click', async () => {
    const row = rows.find(item => item.link_id === destinations.value);
    if (!row || !current() || busy || sentOrUncertain) return;
    busy = send.disabled = destinations.disabled = true;
    try {
      const response = await fetch(base + '/notes-review', {
        method: 'POST', cache: 'no-store', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: sessionId, approval_id: approvalId,
          chat_id: row.chat_id, link_id: row.link_id,
        }),
      });
      if (response.ok && (await response.json()).sent === true) {
        sentOrUncertain = true;
        status.textContent = 'Review sent. Choose Allow once or Deny in the selected private Telegram chat.';
      } else if (response.status === 502) {
        sentOrUncertain = true;
        status.textContent = 'Telegram delivery was not confirmed. This card will not be sent again.';
      } else {
        status.textContent = 'This review could not be sent. Check that it is still pending.';
      }
    } catch {
      sentOrUncertain = true;
      status.textContent = 'Delivery could not be confirmed. This card will not be sent again.';
    } finally {
      busy = false;
      send.disabled = destinations.disabled = sentOrUncertain;
    }
  });
}
