const ID = /^gwr-[a-f0-9-]{30,100}$/;
const LABEL = {
  active: 'Scheduled',
  paused: 'Paused',
  cancelled: 'Cancelled',
  completed: 'Completed',
  denied: 'Not delivered',
  expired: 'Expired',
};

// datetime-local has no offset. Round-trip through the device zone to reject
// missing clock times (e.g. DST gaps), then submit the explicit UTC instant.
export function reminderLocalInstant(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(value);
  if (!match) return null;
  const [year, month, day, hour, minute] = match.slice(1).map(Number);
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime()) || parsed.getFullYear() !== year
      || parsed.getMonth() !== month - 1 || parsed.getDate() !== day
      || parsed.getHours() !== hour || parsed.getMinutes() !== minute) return null;
  return parsed.toISOString();
}

function reminderPayload(value) {
  return value && ID.test(value.id ?? '') && typeof value.name === 'string'
    && typeof value.scheduled_at === 'string' && Number.isFinite(Date.parse(value.scheduled_at))
    && Object.hasOwn(LABEL, value.status) && value.destination === 'web' && value.delivery === 'in_app_only'
    && (value.receipt_recorded_at === undefined || (
      value.status === 'completed' && typeof value.receipt_recorded_at === 'string'
      && /(?:Z|[+-]\d{2}:\d{2})$/.test(value.receipt_recorded_at)
      && Number.isFinite(Date.parse(value.receipt_recorded_at))
    ));
}

function localLabel(instant) {
  return new Date(instant).toLocaleString(undefined, {
    year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
  });
}

function newKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, '0')).join('');
}

export function initWebReminders(apiBase) {
  const byId = id => document.getElementById('web-reminder-' + id);
  const launch = document.getElementById('overflow-web-reminder-btn');
  const dialog = byId('dialog');
  if (!launch || !dialog || dialog.dataset.bound) return;
  dialog.dataset.bound = 'true';
  const endpoint = apiBase + '/api/v1/workflows/reminders';
  const form = byId('form');
  const name = byId('name'), message = byId('message'), time = byId('time');
  const preview = byId('preview'), status = byId('status'), list = byId('list');
  const fields = byId('fields'), reload = byId('reload'), close = byId('close'), retry = byId('retry');

  let busy = false, available = false, pending = null, canPause = false, canSchedule = true;

  function lock() {
    fields.disabled = busy || !available || !canSchedule || Boolean(pending);
    retry.hidden = !pending;
    retry.disabled = busy || !available || !canSchedule;
    reload.disabled = busy;
    for (const control of list.querySelectorAll('button, input')) control.disabled = busy || !available;
  }

  async function request(path = '', method = 'GET', body) {
    const options = {method, cache: 'no-store', credentials: 'same-origin'};
    if (body) {
      options.headers = {'Content-Type': 'application/json'};
      options.body = JSON.stringify(body);
    }
    const response = await fetch(endpoint + path, options);
    if (!response.ok) throw Object.assign(new Error('Reminder request failed'), {status: response.status});
    return response.json();
  }

  function rescheduleForm(row) {
    const resume = row.status === 'paused';
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = resume ? 'Resume at a new time' : 'Change time';
    summary.setAttribute('aria-label', (resume ? 'Resume reminder: ' : 'Change reminder time: ') + row.name);
    const form = document.createElement('form');
    const label = document.createElement('label');
    label.textContent = 'New date and time on this device';
    const input = document.createElement('input');
    input.type = 'datetime-local';
    input.required = true;
    label.append(input);
    const preview = document.createElement('p');
    preview.setAttribute('aria-live', 'polite');
    const submit = document.createElement('button');
    submit.type = 'submit';
    submit.textContent = resume ? 'Resume reminder' : 'Save new time';
    form.append(label, preview, submit);
    details.append(summary, form);
    input.addEventListener('input', () => {
      const instant = reminderLocalInstant(input.value);
      preview.textContent = instant ? 'On this device: ' + localLabel(instant) + ' · UTC: ' + instant : '';
    });
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (busy || !available || !form.reportValidity()) return;
      const instant = reminderLocalInstant(input.value);
      if (!instant || Date.parse(instant) <= Date.now()) {
        status.textContent = 'Choose a valid future time.';
        input.focus();
        return;
      }
      void reschedule(row, instant, resume);
    });
    return details;
  }

  async function reschedule(row, instant, resume) {
    busy = true;
    lock();
    let replaced = false;
    try {
      const path = '/' + encodeURIComponent(row.id) + (resume ? '/resume' : '');
      const saved = await request(path, 'PATCH', {
        scheduled_at: instant, expected_revision: row.revision,
      });
      const revisions = resume ? [row.revision + 1] : [row.revision, row.revision + 1];
      if (!reminderPayload(saved) || saved.id !== row.id || Date.parse(saved.scheduled_at) !== Date.parse(instant)
          || !revisions.includes(saved.revision) || saved.status === 'paused') {
        throw new Error('Invalid reminder time confirmation');
      }
      status.textContent = saved.status === 'active'
        ? (resume ? 'Reminder resumed for ' : 'Reminder moved to ') + localLabel(saved.scheduled_at) + '.'
        : 'The reminder is ' + LABEL[saved.status].toLowerCase() + '.';
      try {
        await readList();
        replaced = true;
      } catch {
        available = false;
        status.textContent += ' Reload the list to see it.';
      }
    } catch (error) {
      status.textContent = error.status === 409 ? 'The reminder changed or is no longer pending. Reload the list.'
        : error.status === 422 ? 'Choose a future time within 366 days.'
          : 'New time not confirmed. Retry the same time or reload to check.';
    } finally {
      busy = false;
      lock();
      if (replaced && dialog.open) reload.focus();
    }
  }

  function putList(rows, more) {
    list.replaceChildren();
    for (const row of rows) {
      const item = document.createElement('li');
      const title = document.createElement('strong');
      title.textContent = row.name;
      const detail = document.createElement('span');
      if (row.status === 'completed') {
        detail.textContent = 'Completed · Scheduled for ' + localLabel(row.scheduled_at) + ' · ';
        if (row.receipt_recorded_at) {
          const receiptTime = document.createElement('time');
          receiptTime.dateTime = row.receipt_recorded_at;
          receiptTime.textContent = localLabel(row.receipt_recorded_at);
          detail.append('In-app receipt recorded ', receiptTime);
        } else {
          detail.append('Receipt time not available');
        }
      } else {
        detail.textContent = LABEL[row.status] + (row.status === 'paused' ? ' · Previous time: ' : ' · ')
          + localLabel(row.scheduled_at);
      }
      item.append(title, detail);
      const paused = row.status === 'paused' && canPause;
      if ((row.status === 'active' || paused) && Number.isSafeInteger(row.revision) && row.revision >= 0) {
        const actions = document.createElement('div');
        actions.className = 'web-reminder-row-actions';
        const makeButton = (label, action) => {
          const button = document.createElement('button');
          button.type = 'button';
          button.textContent = label;
          button.setAttribute('aria-label', label + ' reminder: ' + row.name);
          button.addEventListener('click', () => void updateState(row, action));
          return button;
        };
        if (canPause && !paused) actions.append(makeButton('Pause', 'pause'));
        actions.append(makeButton('Cancel', 'cancel'));
        item.append(actions, rescheduleForm(row));
      }
      list.append(item);
    }
    if (!rows.length || more) {
      const row = document.createElement('li');
      row.textContent = more ? 'Showing recent reminders only.' : 'No private reminders yet.';
      list.append(row);
    }
  }

  async function readList() {
    const value = await request('?include_paused=true');
    if (!Array.isArray(value.reminders) || !value.reminders.every(reminderPayload)) throw new Error('Invalid reminders');
    canPause = value.pause_resume === true;
    canSchedule = value.scheduling_enabled !== false;
    available = true;
    putList(value.reminders, value.has_more === true);
  }

  async function refresh() {
    if (busy) return;
    busy = true;
    lock();
    status.textContent = 'Loading your reminders…';
    try {
      await readList();
      status.textContent = pending ? 'Schedule not confirmed. Retry the exact request.'
        : canSchedule ? 'Reminders loaded.' : 'Reminders loaded. Scheduling is disabled.';
    } catch (error) {
      available = false;
      list.replaceChildren();
      status.textContent = error.status === 401 ? 'Sign in to use private reminders.' : 'Could not load reminders.';
    } finally {
      busy = false;
      lock();
    }
  }

  async function submit() {
    if (busy || !available || !pending) return;
    busy = true;
    lock();
    status.textContent = 'Scheduling…';
    try {
      const row = await request('', 'POST', pending);
      if (!reminderPayload(row)) throw new Error('Invalid reminder confirmation');
      pending = null;
      form.reset();
      updatePreview();
      status.textContent = row.status === 'active' ? 'Reminder scheduled for ' + localLabel(row.scheduled_at) + '.'
        : 'The reminder is ' + LABEL[row.status].toLowerCase() + '.';
      try {
        await readList();
      } catch {
        available = false;
        status.textContent += ' Reload the list to see it.';
      }
    } catch (error) {
      const definitive = [400, 401, 403, 409, 422].includes(error.status);
      if (definitive) {
        pending = null;
        status.textContent = error.status === 422
          ? 'Check the title, text and future time. Nothing was scheduled.'
          : 'The Gateway refused this request.';
      } else {
        status.textContent = 'Schedule not confirmed. Retry the exact request to avoid a duplicate.';
      }
    } finally {
      busy = false;
      lock();
    }
  }

  async function updateState(row, action) {
    const pause = action === 'pause';
    if (busy || !available || !ID.test(row.id) || (pause && !canPause)) return;
    busy = true;
    lock();
    try {
      const saved = await request('/' + encodeURIComponent(row.id) + '/' + action, 'PATCH', {
        expected_revision: row.revision,
      });
      const expected = pause ? 'paused' : 'cancelled';
      const revision = row.revision + (pause ? 1 : 0);
      if (!reminderPayload(saved) || saved.id !== row.id || saved.status !== expected
          || saved.revision !== revision) throw new Error('Invalid reminder status confirmation');
      status.textContent = 'Reminder ' + expected + '.';
      try {
        await readList();
      } catch {
        available = false;
        status.textContent += ' Reload the list to see it.';
      }
    } catch (error) {
      status.textContent = error.status === 409 ? 'The reminder changed or is no longer pending. Reload the list.'
        : (pause ? 'Pause' : 'Cancellation') + ' not confirmed. Retry or reload to check.';
    } finally {
      busy = false;
      lock();
      if (dialog.open) reload.focus();
    }
  }

  function updatePreview() {
    const instant = reminderLocalInstant(time.value);
    preview.textContent = instant ? 'On this device: ' + localLabel(instant) + ' · UTC: ' + instant : '';
  }

  time.addEventListener('input', updatePreview);
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (busy || !available || pending || !form.reportValidity()) return;
    const instant = reminderLocalInstant(time.value);
    if (!instant || Date.parse(instant) <= Date.now()) {
      status.textContent = 'Choose a valid future time.';
      time.focus();
      return;
    }
    pending = {key: newKey(), name: name.value.trim(), message: message.value.trim(), scheduled_at: instant};
    void submit();
  });
  retry.addEventListener('click', () => void submit());
  reload.addEventListener('click', () => void refresh());
  launch.addEventListener('click', () => {
    if (dialog.open) return;
    dialog.showModal();
    void refresh();
  });
  close.addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    if (!dialog.open) document.getElementById('overflow-plus-btn')?.focus();
  });
}
