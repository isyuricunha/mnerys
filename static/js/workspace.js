// static/js/workspace.js
//
// Workspace picker: browse server directories in a draggable modal, choose a
// folder, and show the current conversation's confirmed working directory.
// Saved conversations use the same server setting as the CLI. An unsaved
// conversation can carry a draft directory until its first materialization.
import uiModule from './ui.js?v=20260916largetoolscroll1';
import { makeWindowDraggable } from './windowDrag.js';

const API_BASE = window.location.origin;
// Same folder glyph as the overflow menu item + pill (not an emoji).
const _FOLDER_SVG = '<svg class="workspace-row-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>';
let _modal = null;
let _picker = null;
let _savedWorkspace = null;
let _workspaceRead = 0;
let _workspaceWrite = false;

const currentSessionId = () => window.sessionModule?.getCurrentSessionId?.() || null;
const pendingChat = () => window.sessionModule?.getPendingChat?.() || null;

export function getWorkspace() {
  const id = currentSessionId();
  return id ? (_savedWorkspace?.id === id ? _savedWorkspace.cwd || '' : '')
    : pendingChat()?.cwd || '';
}

async function readWorkspace(id) {
  const res = await fetch(`${API_BASE}/api/session/${encodeURIComponent(id)}/workspace`, {
    credentials: 'same-origin', cache: 'no-store',
  });
  if (!res.ok) return null;
  const state = await res.json();
  return state?.id === id && (state.cwd === null || typeof state.cwd === 'string')
    && (state.revision === null || Number.isSafeInteger(state.revision))
    ? state : null;
}

export async function refreshWorkspace() {
  const id = currentSessionId();
  const request = ++_workspaceRead;
  if (!id) {
    _savedWorkspace = null;
    syncWorkspaceIndicator(getWorkspace());
    return null;
  }
  if (_savedWorkspace?.id !== id) {
    _savedWorkspace = null;
    syncWorkspaceIndicator('');
  }
  try {
    const state = await readWorkspace(id);
    if (!state || request !== _workspaceRead || currentSessionId() !== id) return null;
    _savedWorkspace = state;
    syncWorkspaceIndicator(getWorkspace());
    return state;
  } catch {
    return null;
  }
}

function _basename(p) {
  if (!p) return '';
  // Handle both POSIX (/) and Windows (\) separators.
  const parts = p.replace(/[\\/]+$/, '').split(/[\\/]/);
  return parts[parts.length - 1] || p;
}

// Workspace only applies to agent mode (it scopes the file/shell tools), so the
// pill + overflow entry are hidden in chat mode, like the bash toggle.
function _isChatMode() {
  const b = document.getElementById('mode-chat-btn');
  return !!(b && b.classList.contains('active'));
}

export function syncWorkspaceIndicator(path) {
  const chat = _isChatMode();
  const pill = document.getElementById('workspace-indicator-btn');
  const name = document.getElementById('workspace-indicator-name');
  const overflow = document.getElementById('overflow-workspace-btn');
  if (pill) {
    pill.style.display = (path && !chat) ? '' : 'none';
    pill.classList.toggle('active', !!path);
    if (path) pill.title = `Workspace: ${path}\nFile tools are scoped here; shell commands start here under required filesystem/process containment.\nClick to open workspace picker. Click X to clear.`;
  }
  if (name) name.textContent = path ? _basename(path) : '';
  if (overflow) {
    overflow.style.display = chat ? 'none' : '';
    overflow.classList.toggle('active', !!path);
  }
  // Recompute the "+" overflow dot (app.js owns updatePlusDot via this event).
  try { document.dispatchEvent(new CustomEvent('overflow-state-change')); } catch (_) {}
}

// Called by the agent/chat mode toggle so the pill + overflow entry follow mode.
export function applyMode(_mode) {
  syncWorkspaceIndicator(getWorkspace());
}

// Keep the originally reviewed revision. A refused edit reloads the state
// but never implicitly retries against the other client's revision.
const isCurrentPicker = picker => _picker === picker && currentSessionId() === picker.id
  && (picker.id !== null || pendingChat() === picker.draft);

async function saveWorkspace(path, resolvePath, picker = null) {
  const id = currentSessionId();
  const draft = id ? null : pendingChat();
  if (!id && !draft) return { ok: false, path: null, reason: 'no-conversation' };
  if (picker && !isCurrentPicker(picker)) return { ok: false, path: null, reason: 'changed' };
  if (_workspaceWrite) return { ok: false, path: null, reason: 'busy' };
  _workspaceWrite = true;
  try {
    const state = id
      ? (picker ? picker.reviewed : (_savedWorkspace?.id === id ? _savedWorkspace : await refreshWorkspace()))
      : null;
    if (id && !state) return { ok: false, path: null, reason: 'unavailable' };
    let canonical = path;
    if (path && resolvePath) {
      const vet = await fetch(`${API_BASE}/api/workspace/vet?path=${encodeURIComponent(path)}`, {
        credentials: 'same-origin',
      });
      if (!vet.ok) return { ok: false, path: null, reason: 'invalid' };
      const validated = await vet.json();
      if (!validated.ok || !validated.path) return { ok: false, path: null, reason: 'invalid' };
      canonical = validated.path;
    }
    if (currentSessionId() !== id || (!id && pendingChat() !== draft)
        || (picker && !isCurrentPicker(picker))) {
      return { ok: false, path: null, reason: 'changed' };
    }
    if (draft) {
      draft.cwd = canonical || '';
      syncWorkspaceIndicator(getWorkspace());
      return { ok: true, path: canonical || null };
    }
    const body = new FormData();
    body.append('cwd', canonical);
    if (Number.isSafeInteger(state.revision)) body.append('expected_revision', String(state.revision));
    const res = await fetch(`${API_BASE}/api/session/${encodeURIComponent(id)}`, {
      method: 'PATCH', credentials: 'same-origin', body,
    });
    if (!res.ok) {
      if (res.status === 409 && currentSessionId() === id) await refreshWorkspace();
      return { ok: false, path: null, reason: res.status === 409 ? 'conflict' : 'refused' };
    }
    const saved = await res.json();
    if (saved.id !== id || saved.cwd !== (canonical || null)
        || (Number.isSafeInteger(state.revision) && saved.revision !== state.revision + 1)) {
      if (currentSessionId() === id) await refreshWorkspace();
      return { ok: false, path: null, reason: 'unconfirmed' };
    }
    if (currentSessionId() === id && !(
      _savedWorkspace?.id === id && Number.isSafeInteger(_savedWorkspace.revision)
      && _savedWorkspace.revision > saved.revision
    )) {
      ++_workspaceRead;
      _savedWorkspace = saved;
      syncWorkspaceIndicator(getWorkspace());
    }
    return { ok: true, path: saved.cwd };
  } catch {
    if (id && currentSessionId() === id) await refreshWorkspace();
    return { ok: false, path: null, reason: 'unconfirmed' };
  } finally {
    _workspaceWrite = false;
  }
}

export const vetAndSetWorkspace = path => saveWorkspace(path, true);
export const clearWorkspace = () => saveWorkspace('', false);

export function workspaceFailureMessage(reason) {
  if (reason === 'conflict') return 'Workspace changed in another client. Review the current folder before trying again.';
  if (reason === 'changed') return 'The selected conversation changed. No folder was saved.';
  if (reason === 'no-conversation') return 'Select a conversation before choosing a workspace.';
  if (reason === 'busy') return 'A workspace change is already in progress.';
  return 'Could not confirm the workspace change.';
}

async function _load(path) {
  const url = `${API_BASE}/api/workspace/browse${path ? `?path=${encodeURIComponent(path)}` : ''}`;
  const res = await fetch(url, { credentials: 'same-origin' });
  if (!res.ok) throw new Error(`browse failed: ${res.status}`);
  return res.json();
}

function _canUseFolder(picker) {
  return Boolean(picker?.path && isCurrentPicker(picker)
    && _modal.querySelector('#workspace-cur-path').value === picker.path);
}

function _render(data, picker) {
  picker.path = data.selectable === false ? null : data.path;
  const body = _modal.querySelector('#workspace-body');
  const pathEl = _modal.querySelector('#workspace-cur-path');
  if (pathEl) {
    // Reflect the resolved (realpath) location back into the editable field.
    pathEl.value = data.path;
    pathEl.title = data.path;
  }
  let rows = '';
  if (data.parent) {
    rows += `<div class="workspace-row workspace-up" data-path="${encodeURIComponent(data.parent)}">↑ ..</div>`;
  }
  for (const d of data.dirs) {
    // Backend supplies the full child path (os.path.join → cross-platform).
    rows += `<div class="workspace-row" data-path="${encodeURIComponent(d.path)}">${_FOLDER_SVG}<span>${uiModule.esc(d.name)}</span></div>`;
  }
  if (data.truncated) {
    rows += '<div class="workspace-empty">Too many folders to list. Type or paste a path above to jump in.</div>';
  }
  if (!data.dirs.length && !data.parent) rows = '<div class="workspace-empty">No subfolders</div>';
  body.innerHTML = rows || '<div class="workspace-empty">No subfolders</div>';
  body.querySelectorAll('.workspace-row').forEach((row) => {
    row.addEventListener('click', () => _navigate(decodeURIComponent(row.dataset.path), picker));
  });
  // Filesystem roots (and sensitive dirs) can be browsed through but never
  // bound as the workspace; the backend rejects them too.
  const useBtn = _modal.querySelector('#workspace-use');
  if (useBtn) {
    useBtn.disabled = !_canUseFolder(picker);
    useBtn.title = data.selectable === false ? 'This folder cannot be used as a workspace' : '';
  }
}

async function _navigate(path, picker = _picker) {
  if (!picker?.ready || !isCurrentPicker(picker)) return;
  const request = ++picker.browse;
  picker.path = null;
  const use = _modal.querySelector('#workspace-use');
  use.disabled = true;
  try {
    const data = await _load(path);
    if (isCurrentPicker(picker) && request === picker.browse) _render(data, picker);
  } catch {
    if (isCurrentPicker(picker) && request === picker.browse) uiModule.showError('Could not open folder');
  }
}

function _getModal() {
  if (_modal) return _modal;
  _modal = document.createElement('div');
  _modal.id = 'workspace-modal';
  _modal.className = 'modal';
  _modal.style.display = 'none';
  _modal.innerHTML = `
    <div class="modal-content">
      <div class="modal-header">
        <h4><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>Select workspace</h4>
        <button class="close-btn" id="workspace-close" aria-label="Close">✖</button>
      </div>
      <input type="text" class="styled-prompt-input workspace-cur" id="workspace-cur-path"
             spellcheck="false" autocomplete="off" autocapitalize="off" autocorrect="off"
             placeholder="Type or paste a folder path, then press Enter" />
      <p class="muted workspace-note">File tools are <strong>confined</strong> to this folder. Shell commands start here under required filesystem/process containment. A workspace selects a working directory; actual access is controlled by server permissions and the sandbox.</p>
      <div class="modal-body workspace-body" id="workspace-body"></div>
      <div class="modal-footer workspace-footer">
        <button type="button" class="confirm-btn confirm-btn-secondary" id="workspace-cancel"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>Cancel</button>
        <button type="button" class="confirm-btn confirm-btn-primary" id="workspace-use">${_FOLDER_SVG}Use this folder</button>
      </div>
    </div>`;
  document.body.appendChild(_modal);
  _modal.querySelector('#workspace-close').addEventListener('click', closeWorkspaceBrowser);
  _modal.querySelector('#workspace-cancel').addEventListener('click', closeWorkspaceBrowser);
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !_modal || _modal.style.display === 'none') return;
    e.preventDefault();
    e.stopImmediatePropagation();
    closeWorkspaceBrowser();
  }, true);
  // Editable path bar: Enter navigates to a typed/pasted folder.
  const directory = _modal.querySelector('#workspace-cur-path');
  directory.addEventListener('input', () => {
    const picker = _picker;
    if (!picker || !isCurrentPicker(picker)) return;
    // A pending browse may not replace a more recent edit to the text field.
    ++picker.browse;
    _modal.querySelector('#workspace-use').disabled = !_canUseFolder(picker);
  });
  directory.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      const v = e.target.value.trim();
      if (v) _navigate(v);
    }
  });
  _modal.querySelector('#workspace-use').addEventListener('click', async () => {
    const picker = _picker;
    if (!_canUseFolder(picker)) return;
    const result = await saveWorkspace(picker.path, false, picker);
    if (!isCurrentPicker(picker)) return;
    uiModule.showToast(result.ok ? `Workspace set: ${_basename(result.path)}`
      : workspaceFailureMessage(result.reason));
    if (result.ok || result.reason === 'conflict') closeWorkspaceBrowser();
  });
  const content = _modal.querySelector('.modal-content');
  const header = _modal.querySelector('.modal-header');
  if (content && header) makeWindowDraggable(_modal, { content, header });
  return _modal;
}

export async function openWorkspaceBrowser() {
  const id = currentSessionId();
  const draft = id ? null : pendingChat();
  if (!id && !draft) {
    uiModule.showToast(workspaceFailureMessage('no-conversation'));
    return;
  }
  const modal = _getModal();
  // The selection belongs to the revision displayed on opening this picker,
  // not to a newer passive refresh of the toolbar's workspace indicator.
  const picker = { id, draft, reviewed: null, browse: 0, path: null, ready: false };
  _picker = picker;
  const directory = modal.querySelector('#workspace-cur-path');
  directory.value = directory.title = '';
  directory.disabled = true;
  modal.querySelector('#workspace-body').replaceChildren();
  modal.querySelector('#workspace-use').disabled = true;
  modal.style.display = 'flex';
  try {
    picker.reviewed = id ? await readWorkspace(id) : null;
    if (!isCurrentPicker(picker)) return;
    if (id && !picker.reviewed) throw new Error('Workspace is unavailable');
    picker.ready = true;
    directory.disabled = false;
    await _navigate(id ? picker.reviewed.cwd || '' : draft.cwd || '', picker);
  } catch {
    if (isCurrentPicker(picker)) uiModule.showError('Could not browse folders');
  }
}

export function closeWorkspaceBrowser() {
  _picker = null;
  if (_modal) _modal.style.display = 'none';
}

export function initWorkspace() {
  window.addEventListener('odysseus:session-changed', () => {
    closeWorkspaceBrowser();
    void refreshWorkspace();
  });
  window.addEventListener('focus', () => void refreshWorkspace());
  void refreshWorkspace();
  const overflow = document.getElementById('overflow-workspace-btn');
  if (overflow) overflow.addEventListener('click', openWorkspaceBrowser);
  const pill = document.getElementById('workspace-indicator-btn');
  if (pill) {
    pill.addEventListener('click', openWorkspaceBrowser);
    const clearBtn = pill.querySelector('.tool-indicator-x');
    if (clearBtn) {
      clearBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const result = await clearWorkspace();
        uiModule.showToast(result.ok ? 'Workspace cleared' : workspaceFailureMessage(result.reason));
      });
    }
  }
}

export default { initWorkspace, openWorkspaceBrowser, getWorkspace, refreshWorkspace, vetAndSetWorkspace, clearWorkspace, workspaceFailureMessage, syncWorkspaceIndicator, applyMode };
