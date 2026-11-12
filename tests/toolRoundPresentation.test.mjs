import assert from 'node:assert/strict';
import test from 'node:test';
import { projectToolRoundText } from '../static/js/toolRoundPresentation.mjs';

const extractor = (text) => {
  const thinkingBlocks = [...text.matchAll(/<think>([\s\S]*?)<\/think>/g)]
    .map(match => match[1]);
  return { thinkingBlocks };
};

test('tool-call narration is not rendered as a separate answer', () => {
  const progress = 'The workspace is /workspace. Let me find the Python files.';
  assert.equal(projectToolRoundText(progress, {
    toolWasCalled: true, toolTimelineOwnsProgress: true, extractThinkingBlocks: extractor,
  }), '');
});

test('model prose without a tool call remains fully visible', () => {
  const answer = 'Let me explain the result. All tests passed.';
  assert.equal(projectToolRoundText(answer, {
    toolWasCalled: false, toolTimelineOwnsProgress: true, extractThinkingBlocks: extractor,
  }), answer);
});

test('incomplete or legacy history never drops model text', () => {
  const partial = 'This tool requires approval before continuing.';
  assert.equal(projectToolRoundText(partial, {
    toolWasCalled: true, toolTimelineOwnsProgress: false, extractThinkingBlocks: extractor,
  }), partial);
});

test('explicit native thinking is preserved while tool narration is hidden', () => {
  const text = '<think>Verify the tool schema.</think> I will call Glob now.';
  assert.equal(projectToolRoundText(text, {
    toolWasCalled: true, toolTimelineOwnsProgress: true, extractThinkingBlocks: extractor,
  }), '<think>Verify the tool schema.</think>');
});

test('the tool result is not an input and must remain unchanged', () => {
  const result = 'return code 1: permission denied';
  const before = { tool: 'bash', command: 'ls', output: result, exit_code: 1 };
  projectToolRoundText('I will check the command.', {
    toolWasCalled: true, toolTimelineOwnsProgress: true, extractThinkingBlocks: extractor,
  });
  assert.deepEqual(before, { tool: 'bash', command: 'ls', output: result, exit_code: 1 });
});

test('without a valid thinking extractor, fail open instead of losing text', () => {
  const progress = 'Preparing a user confirmation.';
  assert.equal(projectToolRoundText(progress, {
    toolWasCalled: true, toolTimelineOwnsProgress: true, extractThinkingBlocks: null,
  }), progress);
});
