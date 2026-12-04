const STEPS = {
  identity: ['Identity', 'Review your account and any private agent profiles you want to use.'],
  language: ['Language', 'Review the display language and how you want your agent to reply.'],
  provider: ['Provider and model', 'Use /setup to add a private provider. Try a message separately to test generation.'],
  memory: ['Memory', 'Review memory settings and decide what you want Mnerys to remember.'],
  tools: ['Tool permissions', 'Review allowed tools and approvals before giving an agent access.'],
  telegram: ['Telegram (optional)', 'Use Link Telegram in a saved chat only if you want to connect it.'],
};

const STATUSES = {
  not_started: 'Not started',
  in_progress: 'In progress',
  skipped: 'Skipped for now',
  completed: 'Review complete',
};

const CONFIGURED_MODELS_TIMEOUT_MS = 12000;

const ACTION_STATUSES = {
  resume: 'in_progress', review: 'in_progress', skip: 'skipped', restart: 'in_progress', finish: 'completed',
};

function validProgress(value) {
  return value && Object.hasOwn(STATUSES, value.status)
    && Number.isSafeInteger(value.revision) && value.revision >= 0
    && Array.isArray(value.steps) && value.steps.length > 0
    && value.steps.every(step => typeof step === 'string')
    && new Set(value.steps).size === value.steps.length
    && Array.isArray(value.reviewed) && value.reviewed.every(step => value.steps.includes(step))
    && new Set(value.reviewed).size === value.reviewed.length;
}

export function initOnboarding(apiBase) {
  const byId = suffix => document.getElementById('onboarding-' + suffix);
  const dialog = byId('dialog');
  const launchers = [...document.querySelectorAll('[data-open-onboarding]')];
  if (!dialog || !launchers.length || dialog.dataset.bound) return;
  dialog.dataset.bound = 'true';
  const endpoint = apiBase + '/api/v1/onboarding';
  const status = byId('status');
  const list = byId('steps');
  const item = byId('next-step'), reviewFields = byId('review-fields'), choice = byId('step-choice');
  const fields = byId('actions');
  const close = byId('close');
  const resume = byId('resume');
  const review = byId('review');
  const skip = byId('skip');
  const restart = byId('restart');
  const finish = byId('finish');
  const reload = byId('reload');
  const catalog = byId('model-catalog'), modelRefresh = byId('model-refresh');
  const modelStatus = byId('model-status'), modelList = byId('model-list');
  const advertised = byId('advertised'), advertisedList = byId('advertised-list');
  const advertisedStatus = byId('advertised-status');
  const inventoryActions = { agents: byId('agents-read'), tools: byId('tools-read') };
  let modelRequest = null, inventoryRequest = null;
  const confirmation = byId('restart-confirmation');
  const keep = byId('restart-keep'), confirm = byId('restart-confirm');

  let progress = null;
  let focusTarget = null;
  let generation = 0;
  let loading = false, restartRevision = null;

  function label(step) {
    return Object.hasOwn(STEPS, step) ? STEPS[step][0] : step;
  }

  function describeStep() {
    const step = choice.value;
    item.textContent = Object.hasOwn(STEPS, step) ? STEPS[step][1] : 'Review ' + label(step) + '.';
  }

  function render() {
    const pending = !progress || loading, confirming = restartRevision !== null;
    fields.disabled = choice.disabled = pending || confirming;
    confirmation.hidden = !confirming;
    catalog.hidden = !progress || confirming;
    modelRefresh.disabled = pending || confirming;
    if (advertised) {
      advertised.hidden = !progress || confirming;
      for (const button of Object.values(inventoryActions)) button.disabled = pending || confirming;
    }
    reload.hidden = pending ? loading : true;
    list.replaceChildren();
    reviewFields.hidden = true;
    if (!progress) {
      choice.replaceChildren();
      resume.hidden = false;
      resume.textContent = 'Start checklist';
      for (const button of [review, skip, finish, restart]) button.hidden = true;
      return;
    }

    for (const step of progress.steps) {
      const row = document.createElement('li');
      row.textContent = label(step) + (progress.reviewed.includes(step) ? ': reviewed' : ': not reviewed');
      row.classList.toggle('is-reviewed', progress.reviewed.includes(step));
      list.append(row);
    }

    const unseen = progress.steps.filter(step => !progress.reviewed.includes(step));
    const inProgress = progress.status === 'in_progress';
    resume.textContent = progress.status === 'not_started' ? 'Start checklist' : 'Resume checklist';
    resume.hidden = !['not_started', 'skipped'].includes(progress.status);
    skip.hidden = ['skipped', 'completed'].includes(progress.status);
    restart.hidden = !progress.reviewed.length;
    finish.hidden = !inProgress || unseen.length > 0;
    reviewFields.hidden = review.hidden = !inProgress || !unseen.length;
    if (!review.hidden) {
      const current = choice.value;
      choice.replaceChildren(...unseen.map(step => new Option(label(step), step)));
      if (unseen.includes(current)) choice.value = current;
      describeStep();
    }
  }

  async function request(data) {
    const options = {credentials: 'same-origin', cache: 'no-store'};
    if (data) {
      options.method = 'PATCH';
      options.headers = {'Content-Type': 'application/json'};
      options.body = JSON.stringify(data);
    }
    const response = await fetch(endpoint, options);
    if (!response.ok) throw Object.assign(new Error('Onboarding unavailable'), {status: response.status});
    const value = await response.json();
    if (!validProgress(value)) throw new Error('Invalid checklist');
    return value;
  }

  const current = id => dialog.open && generation === id;

  function resetModels() {
    modelRequest?.abort();
    modelRequest = null;
    modelStatus.textContent = '';
    modelList.replaceChildren();
    modelList.hidden = true;
    modelRefresh.removeAttribute('aria-disabled');
  }

  modelRefresh.addEventListener('click', async () => {
    if (!dialog.open || !progress || loading || restartRevision !== null || modelRequest) return;
    const id = generation;
    resetModels();
    const controller = new AbortController();
    modelRequest = controller;
    modelRefresh.setAttribute('aria-disabled', 'true');
    modelStatus.textContent = 'Loading configured models…';
    let timedOut = false;
    // Reading the local Gateway inventory makes no provider call. Bound both
    // headers and body so a stalled read cannot lock the checklist control.
    const deadline = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, CONFIGURED_MODELS_TIMEOUT_MS);
    try {
      const response = await fetch(apiBase + '/api/v1/models', {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (!response.ok) throw new Error();
      const body = await response.json();
      if (!current(id) || modelRequest !== controller) return;
      if (!Array.isArray(body?.models) || body.models.some(row =>
        !row || typeof row.id !== 'string' || !row.id.trim()
      )) throw new Error();
      const rows = document.createDocumentFragment();
      for (const row of body.models) {
        const option = document.createElement('li');
        const model = document.createElement('code');
        const route = document.createElement('code');
        model.textContent = row.id;
        route.textContent = typeof row.endpoint_id === 'string' && row.endpoint_id.trim()
          ? row.endpoint_id : 'not reported';
        option.append(model, ' · Route: ', route);
        rows.append(option);
      }
      modelList.replaceChildren(rows);
      modelList.hidden = body.models.length === 0;
      modelStatus.textContent = body.models.length === 0 ? 'No configured models are visible to this account.'
        : `${body.models.length} registered ${body.models.length === 1 ? 'model route' : 'model routes'}. Inference not tested.`;
    } catch (_) {
      if (current(id) && modelRequest === controller) {
        modelStatus.textContent = timedOut ? 'Configured models did not respond in time. Try again.'
          : 'Could not load configured models.';
      }
    } finally {
      clearTimeout(deadline);
      if (modelRequest === controller) {
        modelRequest = null;
        modelRefresh.removeAttribute('aria-disabled');
      }
    }
  });

  function resetAdvertised(collapse = false) {
    if (!advertised) return;
    inventoryRequest?.abort();
    inventoryRequest = null;
    advertisedStatus.textContent = '';
    advertisedList.replaceChildren();
    advertisedList.hidden = true;
    if (collapse) advertised.open = false;
  }

  function inventoryRows(payload, kind) {
    const label = value => typeof value === 'string' && value.trim()
      && [...value].every(char => char === ' ' || !/[\p{C}\p{Z}]/u.test(char));
    const rows = payload?.[kind];
    if (!Array.isArray(rows)) throw new Error('Invalid advertised inventory');
    return rows.map(row => {
      if (kind === 'tools' && label(row)) return [row];
      if (kind === 'agents' && row && label(row.id)) {
        const modes = Object.hasOwn(row, 'modes') ? row.modes : [];
        if (Array.isArray(modes) && modes.every(label)) return [row.id, ...modes];
      }
      throw new Error('Invalid advertised entry');
    });
  }

  async function showAdvertised(kind) {
    if (!dialog.open || !advertised?.open || !progress || loading || restartRevision !== null) return;
    const id = generation;
    resetAdvertised();
    const controller = new AbortController();
    inventoryRequest = controller;
    advertisedStatus.textContent = `Loading advertised ${kind}…`;
    try {
      const response = await fetch(apiBase + '/api/v1/' + kind, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (response.status !== 200) throw new Error('Inventory unavailable');
      const body = await response.json();
      if (!current(id) || inventoryRequest !== controller) return;
      const rows = inventoryRows(body, kind);
      const fragment = document.createDocumentFragment();
      for (const [name, ...modes] of rows) {
        const item = document.createElement('li');
        const code = document.createElement('code');
        code.textContent = name;
        item.append(code);
        modes.forEach((mode, index) => {
          const shown = document.createElement('code');
          shown.textContent = mode;
          item.append(index === 0 ? ' · Modes: ' : ', ', shown);
        });
        fragment.append(item);
      }
      advertisedList.replaceChildren(fragment);
      advertisedList.hidden = rows.length === 0;
      advertisedStatus.textContent = rows.length ? `Advertised ${kind} · ${rows.length}`
        : `No ${kind} were advertised by the Gateway.`;
    } catch {
      if (current(id) && inventoryRequest === controller) advertisedStatus.textContent = `Could not load advertised ${kind}.`;
    } finally {
      if (inventoryRequest === controller) inventoryRequest = null;
    }
  }

  if (advertised) {
    for (const [kind, button] of Object.entries(inventoryActions)) {
      button.addEventListener('click', () => void showAdvertised(kind));
    }
    advertised.addEventListener('toggle', () => {
      if (!advertised.open) resetAdvertised();
    });
  }

  function announce(note = '') {
    status.textContent = note + STATUSES[progress.status] +
      ' · ' + progress.reviewed.length + ' of ' + progress.steps.length + ' reviewed';
  }

  async function load(note = '') {
    const id = generation;
    progress = restartRevision = null;
    resetModels();
    resetAdvertised(true);
    loading = true;
    status.textContent = 'Loading your checklist…';
    render();
    try {
      const value = await request();
      if (!current(id)) return;
      progress = value;
      announce(note);
    } catch (error) {
      if (!current(id)) return;
      status.textContent = error.status === 401
        ? 'Sign in to keep checklist progress across clients.'
        : 'The checklist could not be loaded.';
    } finally {
      if (current(id)) {
        loading = false;
        render();
      }
    }
  }

  async function change(action, reviewedRevision) {
    if (!dialog.open || !progress || loading || restartRevision !== null) return;
    const id = generation;
    const before = progress;
    const payload = {action, revision: reviewedRevision ?? before.revision};
    if (action === 'review') {
      payload.step = choice.value;
      if (!progress.steps.includes(payload.step) || progress.reviewed.includes(payload.step)) return;
    }
    const marks = new Set(action === 'restart' ? [] : before.reviewed);
    if (action === 'review') marks.add(payload.step);
    loading = true;
    render();
    try {
      const value = await request(payload);
      if (!current(id)) return;
      // Enabled actions all change this exact revision. An unrelated or
      // stale receipt may be well-formed but cannot confirm this write.
      if (value.revision !== payload.revision + 1 || value.status !== ACTION_STATUSES[action]
          || value.steps.length !== before.steps.length
          || !value.steps.every((step, index) => step === before.steps[index])
          || value.reviewed.length !== marks.size || !value.reviewed.every(step => marks.has(step))) {
        throw new Error('Checklist update not confirmed');
      }
      progress = value;
      announce();
    } catch (error) {
      if (!current(id)) return;
      if (error.status === 409) {
        await load('Updated from the server. ');
        return;
      }
      progress = null;
      status.textContent = 'The change was not confirmed. Reload progress before retrying.';
    } finally {
      if (current(id)) {
        loading = false;
        render();
      }
    }
  }

  for (const launcher of launchers) launcher.addEventListener('click', () => {
    if (dialog.open) return;
    focusTarget = launcher.id === 'overflow-onboarding-btn'
      ? document.getElementById('overflow-plus-btn') : launcher;
    ++generation;
    dialog.showModal();
    void load();
  });
  function focusAction(id) {
    if (!current(id)) return;
    [review, resume, finish, restart, reload, close]
      .find(button => !button.hidden && !button.matches(':disabled'))?.focus();
  }
  async function withActionFocus(trigger, perform) {
    const id = generation;
    const restore = document.activeElement === trigger;
    await perform();
    // Loading can disable or hide the focused control. Restore its focus
    // only if the user hasn't moved to a different control while waiting.
    if (restore && [trigger, dialog, document.body].includes(document.activeElement)) focusAction(id);
  }
  for (const [button, action] of [[resume, 'resume'], [review, 'review'], [skip, 'skip'], [finish, 'finish']]) {
    button.addEventListener('click', () => { void withActionFocus(button, () => change(action)); });
  }
  choice.addEventListener('change', describeStep);
  restart.addEventListener('click', () => {
    if (!dialog.open || !progress?.reviewed.length || loading || restartRevision !== null) return;
    restartRevision = progress.revision;
    resetAdvertised(true);
    render();
    keep.focus();
  });
  function keepProgress() {
    restartRevision = null;
    render();
    restart.focus();
  }
  keep.addEventListener('click', keepProgress);
  confirm.addEventListener('click', async () => {
    if (restartRevision === null) return;
    const revision = restartRevision;
    restartRevision = null;
    await withActionFocus(confirm, () => change('restart', revision));
  });
  dialog.addEventListener('cancel', event => {
    if (restartRevision === null) return;
    event.preventDefault();
    keepProgress();
  });
  reload.addEventListener('click', async () => {
    if (loading || !dialog.open) return;
    await withActionFocus(reload, load);
  });
  close.addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    ++generation;
    progress = restartRevision = null;
    resetModels();
    resetAdvertised(true);
    loading = false;
    focusTarget?.focus();
    focusTarget = null;
  });
}
