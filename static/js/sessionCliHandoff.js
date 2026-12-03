const SESSION_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;

export function initSessionCliHandoff(apiBase, getSessionId, toolsButton) {
  const byId = suffix => document.getElementById('session-cli-' + suffix);
  const dialog = byId('dialog');
  const launcher = document.getElementById('overflow-session-cli-btn');
  if (!dialog || !launcher || dialog.dataset.bound) return;
  dialog.dataset.bound = 'true';
  const status = byId('status'), commands = byId('commands');
  const history = byId('history'), chat = byId('chat'), copy = byId('copy');

  let generation = 0, verified = '';
  function reset(note = '') {
    verified = '';
    commands.hidden = true;
    copy.hidden = true;
    history.textContent = chat.textContent = '';
    status.textContent = note;
  }

  launcher.addEventListener('click', async () => {
    if (dialog.open) return;
    const request = ++generation;
    const id = getSessionId();
    reset();
    dialog.showModal();
    if (!SESSION_ID.test(id || '')) {
      status.textContent = 'Open a saved conversation first.';
      return;
    }
    status.textContent = 'Checking this conversation…';
    try {
      const url = apiBase + '/api/v1/sessions/' + encodeURIComponent(id) + '/settings';
      const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store'});
      if (!response.ok) throw new Error('Unverified conversation');
      const data = await response.json();
      if (data?.id !== id || getSessionId() !== id) throw new Error('Conversation changed');
      if (generation !== request || !dialog.open) return;
      verified = id;
      history.textContent = 'mnerys sessions show ' + id;
      chat.textContent = 'mnerys chat --session ' + id;
      commands.hidden = false;
      copy.hidden = !navigator.clipboard?.writeText;
      status.textContent = '';
    } catch {
      if (generation === request && dialog.open) reset('Could not verify this saved conversation.');
    }
  });

  copy.addEventListener('click', async () => {
    if (!dialog.open || !verified || getSessionId() !== verified) {
      reset('Could not verify this saved conversation.');
      return;
    }
    const request = generation;
    try {
      await navigator.clipboard.writeText(history.textContent);
      if (generation === request && dialog.open) status.textContent = 'History command copied.';
    } catch {
      if (generation === request && dialog.open) status.textContent = 'Select and copy the history command.';
    }
  });

  byId('close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    ++generation;
    reset();
    toolsButton?.focus();
  });
}
