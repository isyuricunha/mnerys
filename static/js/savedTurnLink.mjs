// Only the authenticated stream transport can advertise a durable view.
export function savedTurnHref(headers, apiBase, pageHref) {
  const run = headers.get('X-Odysseus-Run-Id');
  if (!run || !/^[A-Za-z0-9_-]{1,128}$/.test(run) || headers.get('X-Mnerys-Saved-Turn') !== run) {
    return null;
  }
  try {
    const page = new URL(pageHref);
    const base = new URL(apiBase || page.origin, page);
    if (!['http:', 'https:'].includes(base.protocol) || base.origin !== page.origin
      || base.username || base.password || base.search || base.hash) return null;
    return base.origin + base.pathname.replace(/\/+$/, '') + '/turns/' + run;
  } catch {
    return null;
  }
}

export function makeSavedTurnLink(headers, apiBase) {
  const href = savedTurnHref(headers, apiBase, window.location.href);
  if (!href) return null;
  const link = document.createElement('a');
  link.className = 'saved-turn-link';
  link.href = href;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.textContent = 'Open saved turn';
  link.setAttribute('aria-label', 'Open saved turn in a new tab');
  return link;
}
