// Canonical client-facing display of Gateway model limits.
// Unknown != unlimited; a provider default is not a verified numeric limit.
export const MAX_SESSION_OUTPUT_SETTING = 131072;

export function tokenCount(value) {
  return Number.isSafeInteger(value) && value > 0
    ? value.toLocaleString('en-US') : 'Unknown';
}

export function sourceLabel(source) {
  return ({
    provider: 'Provider',
    override: 'User override',
    models_dev: 'models.dev',
    built_in: 'Built-in estimate',
    unknown: 'Unknown',
  })[source] || 'Unknown';
}

export function outputSliderSpec(capability, configured) {
  const reported = Number.isSafeInteger(capability) && capability > 0
    ? capability : null;
  if (reported === null) {
    // Preserve the old manual output control for custom/unknown providers.
    // 32k is a LOCAL unverified safety range, never a provider capability.
    const manualMax = 32768;
    const set = Number.isSafeInteger(configured) && configured > 0 ? configured : null;
    return {
      enabled: true, min: 0, max: manualMax, step: 256,
      value: set === null ? 0 : Math.min(set, manualMax),
      label: set === null ? 'Provider default · max unknown'
        : `${tokenCount(Math.min(set, manualMax))} · unverified cap`,
      providerMax: null,
    };
  }
  const cap = Math.min(reported, MAX_SESSION_OUTPUT_SETTING);
  const set = Number.isSafeInteger(configured) && configured > 0 ? configured : null;
  return {
    enabled: true, min: 0, max: cap,
    step: cap <= 4096 ? 64 : cap <= 16384 ? 256 : 1024,
    value: set === null ? 0 : Math.min(set, cap),
    label: set === null ? 'Provider default'
      : set > cap ? `Configured ${tokenCount(set)} · capped at ${tokenCount(cap)}`
      : tokenCount(set),
    providerMax: reported,
  };
}
