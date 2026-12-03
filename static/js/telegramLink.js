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
  let sessionId = null, offer = null, busy = false, loaded = false;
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
    list.replaceChildren();
    for (const row of data.links) {
      const item = document.createElement('li');
      const label = document.createElement('span');
      label.textContent = 'Chat ' + row.chat_id + (row.active
        ? row.session_id === sessionId ? ' · This conversation' : ' · Another conversation'
        : ' · Inactive');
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
    catch { say(message + ' Reopen this panel to refresh your links.'); }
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
      say('');
    });
  });

  close.addEventListener('click', () => { if (!busy) dialog.close(); });
  dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
  dialog.addEventListener('close', () => {
    clearOffer();
    list.replaceChildren();
    empty.hidden = true;
    fields.disabled = true;
    loaded = false;
    sessionId = null;
    say('');
    returnFocus?.focus();
  });

  start.addEventListener('click', () => run(async () => {
    clearOffer();
    const data = await request('/pairing/start', {session_id: sessionId});
    link.href = safeLink(data.start_url);
    offer = data.pairing_id;
    form.hidden = false;
    say('Pairing link ready. Do not share it.');
  }));

  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!offer) return;
    const verifier = code.value;
    code.value = '';
    run(async () => {
      await request('/pairing/confirm', {session_id: sessionId, pairing_id: offer, verification_code: verifier});
      clearOffer();
      await refreshAfterWrite('Telegram linked to this conversation.');
    });
  });
}
