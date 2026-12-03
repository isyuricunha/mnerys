(() => {
  const panel = document.querySelector('main[data-turn-id][data-status-url]');
  const button = document.getElementById('saved-turn-watch');
  const detail = document.getElementById('saved-turn-watch-detail');
  const status = document.getElementById('saved-turn-status');
  const answer = document.getElementById('saved-turn-answer');
  const responseText = answer?.querySelector('pre');
  const empty = document.getElementById('saved-turn-empty');
  if (!panel || !button || !detail || !status || !answer || !responseText || !empty) return;

  const labels = new Map([
    ['running', 'Still running'], ['completed', 'Completed'], ['cancelled', 'Cancelled'],
    ['failed', 'Failed'], ['interrupted', 'Interrupted'],
    ['awaiting_approval', 'Awaiting review'], ['approval_decided', 'Review recorded'],
  ]);
  let generation = 0;
  let active = false;
  let terminal = false;
  let deadline = 0;
  let timer;
  let inflight;

  function stop(message) {
    active = false;
    generation++;
    clearTimeout(timer);
    inflight?.abort();
    button.textContent = terminal ? 'Finished watching' : 'Watch status';
    button.disabled = terminal;
    detail.textContent = message;
  }

  async function check(epoch) {
    if (!active || epoch !== generation) return;
    if (performance.now() >= deadline) {
      stop('Stopped after two minutes. The turn may still be running.');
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
      const result = await fetch(panel.dataset.statusUrl, {
        method: 'GET', mode: 'same-origin', credentials: 'same-origin',
        cache: 'no-store', redirect: 'error', signal: controller.signal,
      });
      if (!result.ok) throw new Error('Status unavailable');
      const view = await result.json();
      if (
        view.turn_id !== panel.dataset.turnId || !labels.has(view.status)
        || (view.text !== null && (view.status !== 'completed' || typeof view.text !== 'string'))
      ) throw new Error('Invalid saved turn');
      if (!active || epoch !== generation) return;
      status.textContent = labels.get(view.status);
      if (view.text) {
        responseText.textContent = view.text;
        answer.hidden = false;
        empty.hidden = true;
      }
      if (view.status !== 'running') {
        terminal = true;
        stop('Saved status is up to date.');
        return;
      }
      timer = setTimeout(() => check(epoch), 2000);
    } catch {
      if (epoch === generation) stop('Could not confirm the status. Reload or watch again.');
    } finally {
      clearTimeout(requestTimeout);
      if (inflight === controller) inflight = undefined;
    }
  }

  button.hidden = false;
  button.addEventListener('click', () => {
    if (active) {
      stop('Stopped watching. The turn was not cancelled.');
      return;
    }
    if (!terminal) {
      active = true;
      deadline = performance.now() + 120000;
      button.textContent = 'Stop watching';
      detail.textContent = 'Watching this saved turn without running the model again.';
      void check(++generation);
    }
  });
  window.addEventListener('pagehide', () => {
    if (active) stop('Stopped watching. The turn was not cancelled.');
  });
})();
