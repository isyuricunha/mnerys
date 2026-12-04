(() => {
  const panel = document.querySelector('main[data-turn-id][data-status-url]');
  const button = document.getElementById('saved-turn-watch');
  const detail = document.getElementById('saved-turn-watch-detail');
  const status = document.getElementById('saved-turn-status');
  const effects = document.getElementById('saved-turn-effects');
  const answer = document.getElementById('saved-turn-answer');
  const responseText = answer?.querySelector('pre');
  const empty = document.getElementById('saved-turn-empty');
  const preview = document.getElementById('saved-turn-preview');
  const partialText = preview?.querySelector('pre');
  if (!panel || !button || !detail || !status || !answer || !responseText || !empty || !partialText) return;

  const labels = new Map([
    ['running', 'Still running'], ['completed', 'Completed'], ['cancelled', 'Cancelled'],
    ['failed', 'Failed'], ['interrupted', 'Interrupted'],
    ['awaiting_approval', 'Awaiting review'], ['approval_decided', 'Review recorded'],
  ]);
  let generation = 0;
  let active = false;
  let terminal = false;
  let awaitingReview = panel.hasAttribute('data-awaiting-review');
  let deadline = 0;
  let cursor = 0;
  let previewChars = 0;
  let timer;
  let inflight;

  function idleLabel() {
    return terminal ? 'Finished watching' : awaitingReview ? 'Check review status' : 'Watch status';
  }

  function stop(message) {
    // A now-disabled watch control would drop keyboard focus to the page.
    const returnFocus = terminal && document.activeElement === button;
    active = false;
    generation++;
    clearTimeout(timer);
    inflight?.abort();
    button.textContent = idleLabel();
    button.disabled = terminal;
    detail.textContent = message;
    if (returnFocus) status.focus();
  }

  async function check(epoch) {
    if (!active || epoch !== generation) return;
    if (performance.now() >= deadline) {
      stop(awaitingReview
        ? 'Could not confirm the review status. Check again or reload.'
        : 'Stopped after two minutes. The turn may still be running.');
      return;
    }
    if (document.hidden) {
      // A hidden tab neither polls nor extends the deadline.
      timer = setTimeout(() => check(epoch), 2000);
      return;
    }
    const controller = new AbortController();
    inflight = controller;
    const requestTimeout = setTimeout(() => controller.abort(), Math.min(5000, deadline - performance.now()));
    try {
      const url = new URL(panel.dataset.statusUrl, window.location.href);
      url.searchParams.set('after_text', String(cursor));
      const result = await fetch(url, {
        method: 'GET', mode: 'same-origin', credentials: 'same-origin',
        cache: 'no-store', redirect: 'error', signal: controller.signal,
      });
      if (!result.ok) throw new Error('Status unavailable');
      const view = await result.json();
      if (
        view.turn_id !== panel.dataset.turnId || !labels.has(view.status)
        || (awaitingReview && !['awaiting_approval', 'approval_decided', 'interrupted'].includes(view.status))
        || (view.text !== null && (view.status !== 'completed' || typeof view.text !== 'string'))
        || !Number.isInteger(view.next_after_text) || view.next_after_text < cursor || view.next_after_text > 10000000
        || typeof view.preview !== 'string' || view.preview.length > 32768
        || (view.preview && (view.status !== 'running' || view.next_after_text === cursor))
      ) throw new Error('Invalid saved turn');
      if (!active || epoch !== generation) return;
      const label = labels.get(view.status);
      if (status.textContent !== label) status.textContent = label;
      if (effects) effects.hidden = view.status !== 'interrupted';
      cursor = view.next_after_text;
      if (view.status === 'running' && view.preview && previewChars < 32768) {
        const chunk = Array.from(view.preview).slice(0, 32768 - previewChars);
        previewChars += chunk.length;
        partialText.append(document.createTextNode(chunk.join('')));
        if (previewChars >= 32768) partialText.append('\n[Preview limit reached.]');
        preview.hidden = false;
        empty.hidden = true;
      }
      if (view.status !== 'running') {
        preview.hidden = true;
        partialText.textContent = '';
        empty.hidden = Boolean(view.text);
      }
      if (view.text) {
        responseText.textContent = view.text;
        answer.hidden = false;
        empty.hidden = true;
      }
      if (view.status === 'awaiting_approval') {
        awaitingReview = true;
        stop('Check again after the review is decided. This page cannot approve or deny it.');
        return;
      }
      if (view.status !== 'running') {
        terminal = true;
        stop('Saved status is up to date.');
        return;
      }
      timer = setTimeout(() => check(epoch), 2000);
    } catch {
      if (epoch === generation) {
        preview.hidden = true;
        partialText.textContent = '';
        empty.hidden = false;
        stop(awaitingReview
          ? 'Could not confirm the review status. Check again or reload.'
          : 'Could not confirm the status. Reload or watch again.');
      }
    } finally {
      clearTimeout(requestTimeout);
      if (inflight === controller) inflight = undefined;
    }
  }

  button.textContent = idleLabel();
  button.hidden = false;
  button.addEventListener('click', () => {
    if (active) {
      if (!awaitingReview) stop('Stopped watching. The turn was not cancelled.');
      return;
    }
    if (!terminal) {
      active = true;
      cursor = 0;
      previewChars = 0;
      partialText.textContent = '';
      preview.hidden = true;
      empty.hidden = false;
      deadline = performance.now() + (awaitingReview ? 5000 : 120000);
      button.textContent = awaitingReview ? 'Checking review status…' : 'Stop watching';
      detail.textContent = awaitingReview
        ? 'Checking whether the review decision has been recorded.'
        : 'Watching this turn without running the model again. Live preview appears when available.';
      void check(++generation);
    }
  });
  window.addEventListener('pagehide', () => {
    if (active) stop('Stopped watching. The turn was not cancelled.');
  });
})();
