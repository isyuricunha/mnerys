"""The existing sidebar action only displays a confirmed conversation rename."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest


def test_sidebar_rename_sends_known_revision_and_never_reports_conflict_as_success():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed")
    source = Path("static/js/sessions.js").read_text(encoding="utf-8")
    function = re.search(r"async function saveSessionName\(session, name\) \{[\s\S]*?\n\}\n", source)
    assert function
    script = function.group(0) + r"""
const assert = require('node:assert/strict');
const API_BASE = 'https://fixture.invalid';
const calls = [], toasts = [];
const uiModule = {showToast: message => toasts.push(message)};
const row = {id: 'chat-1', name: 'Original', revision: 12};
let response;
const fetch = async (url, request) => {
  calls.push(request);
  assert.equal(url, API_BASE + '/api/session/chat-1');
  assert.equal(request.method, 'PATCH');
  assert.equal(request.body.get('name'), 'New title');
  return response;
};
(async () => {
  response = {ok: false, status: 409};
  await saveSessionName(row, 'New title');
  assert.equal(row.name, 'Original');
  assert.equal(calls[0].body.get('expected_revision'), '12');
  assert.match(toasts.at(-1), /Changed|changed/);
  assert.ok(!toasts.includes('Renamed'));
  response = {ok: true, json: async () => ({id: 'wrong', name: 'New title', revision: 13})};
  await saveSessionName(row, 'New title');
  assert.equal(row.name, 'Original');
  assert.ok(!toasts.includes('Renamed'));
  response = {ok: true, json: async () => ({id: row.id, name: 'New title', revision: 13})};
  await saveSessionName(row, 'New title');
  assert.equal(row.name, 'New title');
  assert.equal(row.revision, 13);
  assert.equal(toasts.at(-1), 'Renamed');
})().catch(error => { console.error(error); process.exit(1); });
"""
    subprocess.run([node, "-e", script], check=True, timeout=10)
