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

function validProgress(value) {
  return value && Object.hasOwn(STATUSES, value.status)
    && Number.isSafeInteger(value.revision) && value.revision >= 0
    && Array.isArray(value.steps) && value.steps.length > 0
    && value.steps.every(step => typeof step === 'string')
    && new Set(value.steps).size === value.steps.length
    && Array.isArray(value.reviewed) && value.reviewed.every(step => value.steps.includes(step));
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
  const item = byId('next-step');
  const fields = byId('actions');
  const close = byId('close');
  const resume = byId('resume');
  const review = byId('review');
  const skip = byId('skip');
  const restart = byId('restart');
  const finish = byId('finish');
  const reload = byId('reload');

  let progress = null;
  let focusTarget = null;
  let generation = 0;
  let loading = false;

  function label(step) {
    return Object.hasOwn(STEPS, step) ? STEPS[step][0] : step;
  }

  function nextStep() {
    return progress?.steps.find(step => !progress.reviewed.includes(step));
  }

  function render() {
    const pending = !progress || loading;
    fields.disabled = pending;
    reload.hidden = pending ? loading : true;
    list.replaceChildren();
    item.hidden = true;
    if (!progress) return;

    for (const step of progress.steps) {
      const row = document.createElement('li');
      row.textContent = label(step) + (progress.reviewed.includes(step) ? ': reviewed' : ': not reviewed');
      row.classList.toggle('is-reviewed', progress.reviewed.includes(step));
      list.append(row);
    }

    const current = nextStep();
    const inProgress = progress.status === 'in_progress';
    resume.textContent = progress.status === 'not_started' ? 'Start checklist' : 'Resume checklist';
    resume.hidden = !['not_started', 'skipped'].includes(progress.status);
    skip.hidden = ['skipped', 'completed'].includes(progress.status);
    restart.hidden = progress.status !== 'completed';
    finish.hidden = !inProgress || Boolean(current);
    review.hidden = !inProgress || !current;
    if (!review.hidden) {
      item.hidden = false;
      item.textContent = Object.hasOwn(STEPS, current) ? STEPS[current][1] : 'Review ' + label(current) + '.';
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

  function announce(note = '') {
    status.textContent = note + STATUSES[progress.status] +
      ' · ' + progress.reviewed.length + ' of ' + progress.steps.length + ' reviewed';
  }

  async function load(note = '') {
    const id = generation;
    progress = null;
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

  async function change(action) {
    if (!dialog.open || !progress || loading) return;
    const id = generation;
    const payload = {action, revision: progress.revision};
    if (action === 'review') payload.step = nextStep();
    loading = true;
    render();
    try {
      const value = await request(payload);
      if (!current(id)) return;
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
    document.getElementById('overflow-menu')?.classList.add('hidden');
    ++generation;
    dialog.showModal();
    void load();
  });
  for (const [button, action] of [[resume, 'resume'], [review, 'review'], [skip, 'skip'], [restart, 'restart'], [finish, 'finish']]) {
    button.addEventListener('click', async () => {
      const id = generation;
      await change(action);
      if (!current(id)) return;
      const next = [review, resume, finish, restart, reload, close].find(item => !item.hidden && !item.matches(':disabled'));
      next?.focus();
    });
  }
  reload.addEventListener('click', () => { if (!loading) void load(); });
  close.addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    ++generation;
    progress = null;
    loading = false;
    focusTarget?.focus();
    focusTarget = null;
  });
}
