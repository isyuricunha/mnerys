// Shared model/tool presentation boundary used by live Web and history replay.
// Tool-call narration is ordinary model text, not private reasoning; do not
// display it as another answer when tool receipts and a later final answer own
// the visible timeline. The original text remains in the round event ledger.
export function projectToolRoundText(text, {
  toolWasCalled = false,
  toolTimelineOwnsProgress = false,
  extractThinkingBlocks = null,
} = {}) {
  const original = String(text ?? '');
  if (!toolWasCalled || !toolTimelineOwnsProgress || typeof extractThinkingBlocks !== 'function') {
    return original;
  }
  const parsed = extractThinkingBlocks(original);
  // Keep only explicit/provider-delimited thinking content, never transform
  // ordinary pre-tool narration into thinking. If there is no native thinking,
  // the tool cards represent this round without a redundant message bubble.
  const thinking = Array.isArray(parsed?.thinkingBlocks)
    ? parsed.thinkingBlocks.filter(block => typeof block === 'string' && block.trim())
    : [];
  return thinking.map(block => `<think>${block}</think>`).join('\n\n');
}
