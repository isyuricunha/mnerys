/** Owner-scoped Markdown revision preview and explicit draft restore. */
export async function openSkillRevisions(base, name, { onRestored, returnFocus } = {}) {
  if (document.querySelector('.skill-revision-dialog')) return;
  const root = `${base}/api/skills/${encodeURIComponent(name)}/revisions`;
  const dialog = document.createElement('dialog');
  dialog.className = 'skill-revision-dialog';
  dialog.setAttribute('aria-labelledby', 'skill-history-title');
  dialog.innerHTML = `
    <header>
      <h3 id="skill-history-title">Revision history</h3>
      <button class="memory-toolbar-btn" data-history-close type="button">Close</button>
    </header>
    <p data-history-name></p>
    <label>Saved revision
      <select data-history-select disabled></select>
    </label>
    <pre data-history-preview aria-label="Saved Markdown" tabindex="0"></pre>
    <p data-history-status role="status" aria-live="polite">Loading revisions…</p>
    <footer>
      <span>Restoring creates a draft. This revision will need review.</span>
      <button class="memory-toolbar-btn" data-history-restore type="button" disabled>Restore as draft</button>
    </footer>
  `;
  document.body.append(dialog);
  const close = dialog.querySelector('[data-history-close]');
  const select = dialog.querySelector('[data-history-select]');
  const preview = dialog.querySelector('[data-history-preview]');
  const status = dialog.querySelector('[data-history-status]');
  const restore = dialog.querySelector('[data-history-restore]');
  dialog.querySelector('[data-history-name]').textContent = name;
  const lifecycle = new AbortController();
  let loadingPreview;
  let currentRevision;
  let selectedRevision;
  let restoring = false;
  let conflicted = false;
  const opener = returnFocus ?? document.activeElement;
  dialog.addEventListener('close', () => {
    lifecycle.abort();
    loadingPreview?.abort();
    dialog.remove();
    if (opener?.isConnected) opener.focus();
  }, { once: true });
  dialog.addEventListener('cancel', event => {
    if (restoring) event.preventDefault();
  });
  close.addEventListener('click', () => dialog.close());

  async function loadPreview() {
    loadingPreview?.abort();
    loadingPreview = new AbortController();
    const { signal } = loadingPreview;
    selectedRevision = null;
    restore.disabled = true;
    preview.textContent = '';
    if (conflicted) return;
    const revision = select.value;
    if (!revision) return;
    status.textContent = 'Loading preview…';
    try {
      const response = await fetch(`${root}/${encodeURIComponent(revision)}`, { signal });
      if (!response.ok) throw new Error('Preview unavailable');
      const { markdown } = await response.json();
      if (signal.aborted) return;
      preview.textContent = markdown;
      selectedRevision = revision;
      restore.disabled = false;
      status.textContent = 'Previewing saved Markdown.';
    } catch {
      if (!signal.aborted) status.textContent = 'Could not load this revision.';
    }
  }

  select.addEventListener('change', loadPreview);
  restore.addEventListener('click', async () => {
    if (!selectedRevision || restoring || conflicted) return;
    restoring = true;
    restore.disabled = close.disabled = select.disabled = true;
    status.textContent = 'Restoring revision…';
    try {
      const res = await fetch(`${root}/${encodeURIComponent(selectedRevision)}/restore`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_current_revision: currentRevision }),
      });
      if (res.status === 409) {
        conflicted = true;
        status.textContent = 'This skill changed. Close and reopen history before restoring.';
        return;
      }
      if (!res.ok) throw new Error('Restore failed');
    } catch {
      status.textContent = 'Could not confirm the restore. Check history before retrying.';
      conflicted = true;
      return;
    } finally {
      restoring = false;
      close.disabled = false;
      restore.disabled = select.disabled = conflicted;
    }
    dialog.close();
    onRestored?.();
  });

  dialog.showModal();
  try {
    const response = await fetch(root, { signal: lifecycle.signal });
    if (!response.ok) throw new Error('History unavailable');
    const data = await response.json();
    if (lifecycle.signal.aborted) return;
    currentRevision = data.current_revision;
    const rows = data.revisions || [];
    if (!rows.length) {
      status.textContent = 'No previous revisions yet.';
      return;
    }
    for (const row of rows) {
      const option = document.createElement('option');
      option.value = row.id;
      option.textContent = `${row.version} · ${new Date(row.at * 1000).toLocaleString()}`;
      select.append(option);
    }
    select.disabled = false;
    await loadPreview();
  } catch {
    if (!lifecycle.signal.aborted) status.textContent = 'Could not load revision history.';
  }
}
