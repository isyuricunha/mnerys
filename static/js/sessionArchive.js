// Both Library surfaces use the same existing, authenticated Web routes.
export async function setSessionArchived(apiBase, sessionId, archived) {
  const action = archived ? 'archive' : 'unarchive';
  const expected = archived ? 'archived' : 'unarchived';
  try {
    const response = await fetch(`${apiBase}/api/session/${encodeURIComponent(sessionId)}/${action}`, {
      method: 'POST', credentials: 'same-origin',
    });
    if (!response.ok) return false;
    return (await response.json())?.status === expected;
  } catch {
    return false;
  }
}

export function reportArchiveResult(ui, archived, receipts, noun = 'session') {
  if (!receipts.length) return;
  const confirmed = receipts.filter(result => result === true).length;
  const word = archived ? 'archived' : 'restored';
  if (confirmed !== receipts.length) {
    ui.showError(`${confirmed} ${word}; ${receipts.length - confirmed} not confirmed. Check the refreshed list before retrying.`);
  } else {
    ui.showToast(receipts.length === 1 ? `${noun[0].toUpperCase()}${noun.slice(1)} ${word}` : `${confirmed} ${noun}s ${word}`);
  }
}
