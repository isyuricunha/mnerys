// Account-default profiles are server-confirmed; overrides are per open chat
// in this page. Never keep profile document text in browser storage.
const selections = new Map();
const DEFAULT = ':default';
const NONE = ':none';
const MEMORY_FORMAT = 'mnerys-profile-memory-v1';
const MAX_BACKUP_BYTES = 20 * 1024 * 1024;
const BANK_UNCONFIRMED = 'Could not confirm the selected profile’s memory bank. Refresh before trying again.';
const SETTINGS_UNCONFIRMED = 'Memory settings were not confirmed. Copy your draft before reloading profiles.';
const MEMORY_CONFLICTS = new Set([
  "Forget this profile's saved memories before deleting it",
  'Enable local memory for this profile before adding memories',
  'Enable local memory for this profile before restoring memories',
  'Profile memory limit reached',
  'A memory ID has different contents; nothing was restored',
  'Profile memory limit reached; nothing was restored',
  "Backup contains memories past this profile's retention; nothing was restored",
  'Backup contains future timestamps; nothing was restored',
]);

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
  const memory = suffix => by('agent-profile-memory' + (suffix ? '-' + suffix : ''));
  const memoryPanel = memory(), memoryForm = memory('form'), memoryText = memory('text');
  const memoryToggle = memory('toggle'), memoryFile = memory('file'), memoryList = memory('list');
  const memoryExport = memory('export'), memoryImport = memory('import'), memoryLoad = memory('load');
  const retention = memory('retention'), maxAge = memory('max-age');
  const savedMaxAge = () => current?.memory_max_age_days == null ? '' : String(current.memory_max_age_days);
  const base = apiBase + '/api/v1';
  let defaultId = null, current = null, activeDoc = '', sessionId = null;
  let loaded = false, busy = false, dirty = false, backup = null;
  let memorySettingsUnconfirmed = false;
  const memorySay = message => { memory('status').textContent = message; };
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
      if (reply.status === 409) {
        const detail = (await reply.json().catch(() => null))?.detail;
        if (MEMORY_CONFLICTS.has(detail)) error.conflict = detail;
      }
      throw error;
    }
    return reply.status === 204 ? null : reply.json();
  }

  function showDraft(draft, { keepMemory = false } = {}) {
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
    if (!keepMemory) resetMemory();
    memoryPanel.hidden = !draft?.revision;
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
    return (!dirty && !memoryText.value.trim() && maxAge.value === savedMaxAge())
      || window.confirm('Discard unsaved profile or memory edits?');
  }

  async function run(action, report = say) {
    if (busy) return;
    close.disabled = reload.disabled = fields.disabled = busy = true;
    try {
      await action();
    } catch (error) {
      if (error.status === 409) report(error.conflict || 'Changed in another window. Your edits were not saved. Copy your changes before reloading.');
      else if (error.status === 401 || error.status === 403) {
        showDraft(null);
        loaded = false;
        use.replaceChildren();
        edit.replaceChildren();
        say('Sign in as the account owner to manage profiles.');
      }
      else if (error.bankUnconfirmed) report(BANK_UNCONFIRMED);
      else if (error.status === 404) report('This item no longer exists. Refresh before trying again.');
      else if (error.status === 400 || error.status === 422) report(report === memorySay
        ? 'Invalid data. Check the entry or choose a valid Mnerys backup.' : 'Invalid profile details. Check the supplied fields.');
      else report('The request failed. Try again.');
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

  const memoryPath = () => profilePath(current.id) + '/memories';

  async function requestMemories() {
    const selectedId = current.id;
    const snapshot = await request(memoryPath());
    if (snapshot?.format !== MEMORY_FORMAT || snapshot.profile_id !== selectedId
        || typeof snapshot.enabled !== 'boolean'
        || !Array.isArray(snapshot.memories) || snapshot.memories.length > 512
        || snapshot.memories.some(row => !row || typeof row.id !== 'string' || !row.id
          || typeof row.category !== 'string' || typeof row.text !== 'string'
          || !Number.isSafeInteger(row.timestamp) || row.timestamp < 0)) {
      throw Object.assign(new Error('Memory bank read not confirmed'), {bankUnconfirmed: true});
    }
    // Only the public backup shape belongs in the UI or a local download.
    return {format: MEMORY_FORMAT, profile_id: selectedId, enabled: snapshot.enabled,
      memories: snapshot.memories.map(({id, category, text, timestamp}) => ({id, category, text, timestamp}))};
  }

  async function writeMemorySetting(path, key, expected) {
    const expectedRevision = current.revision;
    let receipt;
    try {
      receipt = await request(profilePath(current.id) + path, json('PUT', {
        [key]: expected, expected_revision: expectedRevision,
      }));
    } catch (error) {
      if (error.status && error.status < 500) throw error;
    }
    if (receipt?.[key] !== expected || typeof receipt.revision !== 'string'
        || !/^[a-f0-9]{64}$/.test(receipt.revision) || receipt.revision === expectedRevision) {
      // A bank GET has no revision and cannot reconcile the document draft.
      memorySettingsUnconfirmed = true;
      showMemories(null);
      memorySay(SETTINGS_UNCONFIRMED);
      return false;
    }
    current.revision = receipt.revision;
    return true;
  }

  function showMemories(snapshot) {
    backup = snapshot;
    memoryLoad.disabled = memorySettingsUnconfirmed;
    memoryToggle.disabled = memoryExport.disabled = !snapshot;
    memoryToggle.textContent = snapshot?.enabled ? 'Disable local memory' : 'Enable local memory';
    memoryForm.hidden = memoryImport.disabled = !snapshot?.enabled;
    retention.hidden = !snapshot;
    memory('state').textContent = !snapshot ? 'Load this profile’s memory settings.'
      : snapshot.enabled ? 'On. Future turns can recall relevant entries from this profile.'
      : 'Off. Future turns cannot recall these entries. You can still download or forget saved entries.';
    memoryList.replaceChildren();
    for (const row of snapshot?.memories || []) {
      const item = document.createElement('li');
      const category = document.createElement('strong');
      const detail = document.createElement('p');
      const forget = document.createElement('button');
      category.textContent = row.category;
      detail.textContent = row.text;
      forget.type = 'button';
      forget.textContent = 'Forget memory';
      forget.addEventListener('click', async () => {
        if (!window.confirm('Forget this entry from the selected profile? Backups and past replies are not affected.')) return;
        await run(async () => {
          await request(memoryPath() + '/' + encodeURIComponent(row.id)
            + '?expected_revision=' + encodeURIComponent(current.revision), { method: 'DELETE' });
          await reloadMemories('Memory forgotten.');
        }, memorySay);
        if (memoryPanel.open) memoryLoad.focus();
      });
      item.append(category, detail, forget);
      memoryList.append(item);
    }
  }

  function resetMemory() {
    memorySettingsUnconfirmed = false;
    memoryPanel.open = false;
    memoryForm.reset();
    maxAge.value = savedMaxAge();
    memoryFile.value = '';
    showMemories(null);
    memorySay('');
  }

  async function reloadMemories(success = '') {
    if (memorySettingsUnconfirmed) return;
    try {
      showMemories(await requestMemories());
      memorySay(success || (backup.memories.length ? '' : 'No saved memories.'));
    } catch (error) {
      showMemories(null);
      if (!success || error.status === 401 || error.status === 403) throw error;
      memorySay(success + ' Refresh memories to see the latest state.');
    }
  }

  memoryPanel.addEventListener('toggle', () => {
    if (memoryPanel.open && current?.revision && !backup && !memorySettingsUnconfirmed) run(reloadMemories, memorySay);
  });
  memoryLoad.addEventListener('click', () => {
    if (current?.revision && !memorySettingsUnconfirmed) run(reloadMemories, memorySay);
  });
  memoryToggle.addEventListener('click', () => {
    if (!current?.revision || !backup) return;
    run(async () => {
      const enabled = !backup.enabled;
      if (!await writeMemorySetting('/memory-consent', 'enabled', enabled)) return;
      await reloadMemories(enabled ? 'Local memory enabled.' : 'Local memory disabled.');
    }, memorySay);
  });
  retention.addEventListener('submit', event => {
    event.preventDefault();
    if (!current?.revision || !backup || !maxAge.validity.valid) return;
    const value = maxAge.value === '' ? null : maxAge.valueAsNumber;
    if (value === (current.memory_max_age_days ?? null)) { memorySay('Retention is unchanged.'); return; }
    if (value !== null && (current.memory_max_age_days == null || value < current.memory_max_age_days)
      && !window.confirm('Set a ' + value + '-day limit for this profile? Entries at or beyond that age will be removed from this bank.')) return;
    run(async () => {
      if (!await writeMemorySetting('/memory-retention', 'max_age_days', value)) return;
      current.memory_max_age_days = value;
      maxAge.value = savedMaxAge();
      await reloadMemories('Memory retention saved.');
    }, memorySay);
  });
  memoryForm.addEventListener('submit', event => {
    event.preventDefault();
    const entry = memoryText.value.trim();
    if (!current?.revision || !backup?.enabled) return;
    if (!entry) { memorySay('Enter a memory before saving.'); return; }
    run(async () => {
      await request(memoryPath(), json('POST', {
        text: entry, category: memory('category').value, expected_revision: current.revision,
      }));
      memoryForm.reset();
      await reloadMemories('Memory saved.');
    }, memorySay);
  });
  memoryExport.addEventListener('click', () => {
    if (!current?.revision || !backup) return;
    run(async () => {
      const data = await requestMemories();
      const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }));
      const link = document.createElement('a');
      link.href = url;
      link.download = current.id + '-memory.json';
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      memorySay('Backup prepared. Keep the downloaded file private.');
    }, memorySay);
  });
  memoryImport.addEventListener('click', () => memoryFile.click());
  memoryFile.addEventListener('change', () => {
    const file = memoryFile.files[0];
    memoryFile.value = '';
    if (!file || !current?.revision || !backup?.enabled) return;
    if (file.size > MAX_BACKUP_BYTES) { memorySay('The backup is too large (20 MiB maximum).'); return; }
    const selected = current;
    run(async () => {
      let imported;
      try { imported = JSON.parse(await file.text()); }
      catch { memorySay('Choose a valid Mnerys JSON backup.'); return; }
      if (imported?.format !== MEMORY_FORMAT || !Array.isArray(imported.memories) || imported.memories.length > 512) {
        memorySay('Choose a valid Mnerys JSON backup.');
        return;
      }
      if (!window.confirm('Restore ' + imported.memories.length + ' entr' + (imported.memories.length === 1 ? 'y' : 'ies')
        + ' into profile "' + selected.id + '"? Existing entries are not overwritten.')) return;
      const result = await request(memoryPath() + '/restore', json('POST', {
        backup: imported, expected_revision: selected.revision,
      }));
      await reloadMemories('Backup restored. Added: ' + result.added + '. Unchanged: ' + result.unchanged + '.');
    }, memorySay);
  });

  function resetDialog() {
    showDraft(null);
    say('');
    use.replaceChildren();
    edit.replaceChildren();
    loaded = false;
    fields.disabled = true;
  }

  trigger.addEventListener('click', () => {
    if (dialog.open) return;
    // A native close event is queued. Reset before opening so the next
    // dialog never carries over a draft the user already chose to discard.
    resetDialog();
    sessionId = getSessionId();
    dialog.showModal();
    reload.click();
  });
  close.addEventListener('click', () => { if (!busy && okayToDiscard()) dialog.close(); });
  dialog.addEventListener('cancel', event => {
    if (busy || !okayToDiscard()) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;  // Queued close from an earlier opening.
    resetDialog();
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
    // The picker describes the editable draft, not a requested profile.
    // Keep both on the same profile until the selected read succeeds.
    edit.value = current?.id || '';
    if (!okayToDiscard()) return;
    run(async () => {
      const draft = selected ? await request(profilePath(selected)) : null;
      if (selected && draft?.id !== selected) throw new Error('Profile read not confirmed');
      showDraft(draft);
      edit.value = selected;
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
      const documents = { ...current.documents };
      const expectedRevision = current.revision ?? null;
      const unconfirmed = () => say('Profile save was not confirmed. Copy your draft before reloading.');
      let saved;
      try {
        saved = await request(profilePath(profileId), json('PUT', {
          name: label, documents, expected_revision: expectedRevision,
        }));
      } catch (error) {
        if (error.status && error.status < 500) throw error;
        unconfirmed();
        return;
      }
      const stored = saved?.documents;
      // Do not install a different, stale or incomplete draft as proof of a write.
      if (saved?.id !== profileId || saved.name !== label
          || typeof saved.revision !== 'string' || !/^[a-f0-9]{64}$/.test(saved.revision)
          || saved.revision === expectedRevision
          || !stored || typeof stored !== 'object' || Array.isArray(stored)
          || Object.keys(stored).length !== Object.keys(documents).length
          || Object.entries(documents).some(([key, value]) => !Object.hasOwn(stored, key) || stored[key] !== value)) {
        unconfirmed();
        return;
      }
      showDraft(saved, { keepMemory: profileId === current.id && Boolean(expectedRevision) });
      await refreshAfterWrite('Profile saved.', profileId);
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
