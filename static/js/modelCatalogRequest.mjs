// A broken model endpoint must not keep the picker busy indefinitely.
// The catalog is read-only; aborting this GET has no side effects.
export async function fetchModelCatalog(url, {
  fetchImpl = fetch,
  timeoutMs = 12000,
} = {}) {
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(url, {
      credentials: 'same-origin',
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`Model catalog HTTP ${response.status}`);
    const data = await response.json();
    if (!data || typeof data !== 'object' || !Array.isArray(data.items)) {
      throw new TypeError('Unexpected model catalog response');
    }
    return data;
  } finally {
    clearTimeout(deadline);
  }
}
