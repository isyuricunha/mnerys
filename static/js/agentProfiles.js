// Account-default profiles are server-confirmed; overrides are per open chat
// in this page. Never keep profile document text in browser storage.
const selections = new Map();
const DEFAULT = ':default';
const NONE = ':none';

export function appendAgentProfileSelection(form, sessionId, { incognito = false, restricted = false } = {}) {
  if (incognito || restricted) return;
  const selected = selections.get(sessionId) ?? DEFAULT;
  if (selected === DEFAULT) form.set('use_default_profile', 'true');
  else if (selected !== NONE) form.set('profile_id', selected);
}

export function initAgentProfiles(apiBase, getSessionId, returnFocus) {
  const by = id => document.getElementById(id);
  const dialog = by('agent-profiles-dialog');
  const trigger = by('overflow-agent-profiles-btn');
  if (!dialog || !trigger || trigger.dataset.profileBound) return;
  trigger.dataset.profileBound = 'true';
  const fields = by('agent-profiles-fields'), close = by('agent-profiles-close');
  const reload = by('agent-profiles-reload'), status = by('agent-profiles-status');
  const use = by('agent-profiles-use'), edit = by('agent-profiles-edit');
  const create = by('agent-profiles-new'), form = by('agent-profiles-form');
  const name = by('agent-profile-name'), id = by('agent-profile-id');
  const doc = by('agent-profile-document'), text = by('agent-profile-text');
  const primary = by('agent-profile-default'), remove = by('agent-profile-delete');
  const base = apiBase + '/api/v1';
  let defaultId = null, current = null, activeDoc = '', sessionId = null;
  let loaded = false, busy = false, dirty = false;
  const say = message => { status.textContent = message; };
  const option = (label, value) => new Option(label, value);
  const profilePath = value => '/agent-profiles/' + encodeURIComponent(value);
  const json = (method, payload) => ({
    method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });

  async function request(path, options) {
    const reply = await fetch(base + path, { ...options, cache: 'no-store', credentials: 'same-origin' });
    if (!reply.ok) {
      const error = new Error(String(reply.status));
      error.status = reply.status;
      throw error;
    }
    return reply.status === 204 ? null : reply.json();
  }

  function showDraft(draft) {
    current = draft;
    dirty = false;
    form.hidden = !draft;
    name.value = draft?.name || '';
    id.value = draft?.id || '';
    id.readOnly = Boolean(draft?.revision);
    doc.selectedIndex = 0;
    activeDoc = doc.value;
    text.value = draft?.documents?.[activeDoc] || '';
    remove.disabled = primary.disabled = !draft?.revision;
    primary.textContent = draft?.id === defaultId ? 'Clear default' : 'Make default';
    if (!draft?.id) primary.textContent = 'Make default';
  }

  async function loadList() {
    const data = await request('/agent-profiles');
    defaultId = data.default_profile_id;
    const defaultName = data.profiles.find(row => row.id === defaultId)?.name;
    const labels = data.profiles.map(({name, id}) => ({
      label: data.profiles.filter(row => row.name === name).length > 1 ? name + ' (' + id + ')' : name,
      id,
    }));
    edit.replaceChildren(option('Choose a profile to edit', ''), ...labels.map(row => option(row.label, row.id)));
    use.replaceChildren(
      option(defaultName ? 'Account default: ' + defaultName : 'Account default (none)', DEFAULT),
      option('No profile', NONE), ...labels.map(row => option(row.label, row.id)),
    );
    for (const [key, value] of selections) {
      if (value !== NONE && value !== DEFAULT && !data.profiles.some(row => row.id === value)) selections.delete(key);
    }
    use.value = selections.get(sessionId) ?? DEFAULT;
    use.disabled = !sessionId;
    loaded = true;
  }

  function okayToDiscard() {
    return !dirty || window.confirm('Discard unsaved profile edits?');
  }

  async function run(action) {
    if (busy) return;
    close.disabled = reload.disabled = fields.disabled = busy = true;
    try {
      await action();
    } catch (error) {
      if (error.status === 409) say('Changed in another window. Your edits were not saved. Copy your changes before reloading.');
      else if (error.status === 401 || error.status === 403) {
        showDraft(null);
        loaded = false;
        use.replaceChildren();
        edit.replaceChildren();
        say('Sign in as the account owner to manage profiles.');
      }
      else if (error.status === 404) say('This profile no longer exists. Reload the list.');
      else say('The profile request failed. Try again.');
    } finally {
      busy = close.disabled = reload.disabled = false;
      fields.disabled = !loaded;
    }
  }

  async function refreshAfterWrite(message, selected = '') {
    try {
      await loadList();
      edit.value = selected;
      say(message);
    } catch {
      loaded = false;
      say(message + ' Reload profiles to see the latest list.');
    }
  }

  trigger.addEventListener('click', () => {
    if (dialog.open) return;
    sessionId = getSessionId();
    dialog.showModal();
    reload.click();
  });
  close.addEventListener('click', () => { if (!busy && okayToDiscard()) dialog.close(); });
  dialog.addEventListener('cancel', event => {
    if (busy || !okayToDiscard()) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    showDraft(null);
    status.textContent = '';
    use.replaceChildren();
    edit.replaceChildren();
    loaded = false;
    fields.disabled = true;
    returnFocus?.focus();
  });
  reload.addEventListener('click', () => {
    if (!okayToDiscard()) return;
    run(async () => {
      say('Loading profiles…');
      await loadList();
      showDraft(null);
      say(sessionId ? 'Profile selection applies only to this chat in this tab.' : 'Open a chat to override the account default.');
    });
  });

  use.addEventListener('change', () => {
    if (!sessionId) return;
    if (use.value === DEFAULT) selections.delete(sessionId);
    else selections.set(sessionId, use.value);
    say('Profile selection updated for this chat. Only future messages are affected.');
  });
  edit.addEventListener('change', () => {
    const selected = edit.value;
    if (!okayToDiscard()) { edit.value = current?.id || ''; return; }
    run(async () => {
      showDraft(selected ? await request(profilePath(selected)) : null);
      say('');
    });
  });
  create.addEventListener('click', () => {
    if (!okayToDiscard()) return;
    edit.value = '';
    showDraft({ id: '', name: '', documents: {} });
    say('');
    name.focus();
  });
  form.addEventListener('input', event => {
    if (current && [name, id, text].includes(event.target)) dirty = true;
  });
  function storeDocument() {
    if (text.value) current.documents[activeDoc] = text.value;
    else delete current.documents[activeDoc];
  }
  doc.addEventListener('change', () => {
    storeDocument();
    activeDoc = doc.value;
    text.value = current.documents[activeDoc] || '';
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!current) return;
    const profileId = id.value.trim();
    const label = name.value.trim();
    if (!label) { say('Enter a name for this profile.'); name.focus(); return; }
    storeDocument();
    run(async () => {
      const saved = await request(profilePath(profileId), json('PUT', {
        name: label, documents: current.documents, expected_revision: current.revision ?? null,
      }));
      showDraft(saved);
      await refreshAfterWrite('Profile saved.', saved.id);
    });
  });
  primary.addEventListener('click', () => {
    if (!current?.revision) return;
    run(async () => {
      const selected = current.id;
      const result = await request('/agent-profile-default', json('PUT', {
        profile_id: selected === defaultId ? null : selected,
        expected_profile_id: defaultId,
      }));
      defaultId = result.default_profile_id;
      primary.textContent = selected === defaultId ? 'Clear default' : 'Make default';
      await refreshAfterWrite(selected === defaultId ? 'Account default updated.' : 'Account default cleared.', selected);
    });
  });
  remove.addEventListener('click', () => {
    if (!current?.revision || !window.confirm('Delete this saved profile and its documents? Past replies are not deleted.')) return;
    run(async () => {
      await request(profilePath(current.id) + '?expected_revision=' + encodeURIComponent(current.revision), { method: 'DELETE' });
      showDraft(null);
      await refreshAfterWrite('Profile deleted.');
    });
  });
}
