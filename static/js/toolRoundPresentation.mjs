// One shared presentation boundary for live streaming and history replay.
// Model-authored narration before and between tool calls is ordinary visible
// assistant content. Only *explicit* reasoning deltas / <think> delimiters
// may enter the thinking panel. Tool receipts and model text remain independent.
// Older callers pass optional flags; they no longer suppress or rewrite prose.
export function projectToolRoundText(text, _options = {}) {
  return String(text ?? '');
}
