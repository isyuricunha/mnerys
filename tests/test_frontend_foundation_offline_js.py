"""Real Chromium proof at the existing /static/ service-worker scope.

This deliberately does not widen SW scope or claim offline SPA root reload.
The helper is first evaluated offline, after install-time precaching only.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers.stylesheets import stylesheet_cache_version, stylesheet_urls

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_precached_helper_imports_offline_in_a_fresh_page_and_panels_stay_lazy():
    script = r'''
      import assert from 'node:assert/strict';
      import { chromium } from 'playwright';
      const origin = process.env.ODYSSEUS_TEST_STATIC_ORIGIN;
      const shell = JSON.parse(process.env.MNERYS_STATIC_SHELL_FIXTURE);
      const browser = await chromium.launch({
        headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
      });
      try {
        const context = await browser.newContext({ serviceWorkers: 'allow' });
        const page = await context.newPage();
        await page.goto(`${origin}${shell.panels}`);
        const installed = await page.evaluate(async (shell) => {
          const sibling = await caches.open('another-app-fixture');
          await sibling.put('/static/js/unrelated-cache-fixture.js', new Response('not a Mnerys module'));
          await caches.open('mnerys-v0-fixture');
          await navigator.serviceWorker.register(shell.worker);
          const registration = await navigator.serviceWorker.ready;
          if (!navigator.serviceWorker.controller) await new Promise(resolve => navigator.serviceWorker.addEventListener('controllerchange', resolve, { once: true }));
          const response = await caches.match('/static/js/actionMenuOrder.js');
          return { scope: registration.scope, cached: !!response && response.ok,
            obsoleteRemoved: !await caches.has('mnerys-v0-fixture'),
            siblingPreserved: await caches.has('another-app-fixture') };
        }, shell);
        assert.equal(installed.scope, `${origin}/static/`);
        assert.equal(installed.cached, true);
        assert.equal(installed.obsoleteRemoved, true);
        assert.equal(installed.siblingPreserved, true);
        // New page gives a fresh ES-module map. No helper import occurred online.
        await context.setOffline(true);
        const offline = await context.newPage();
        await offline.goto(`${origin}${shell.panels}`);
        const requests = [];
        offline.on('request', request => requests.push(request.url()));
        const result = await offline.evaluate(async (shell) => {
          const helper = await import('/static/js/actionMenuOrder.js');
          const again = await import('./actionMenuOrder.js');
          const panels = await import(shell.panels);
          const diagnostics = await import('/static/js/settings/providerHealth.js');
          const styles = await Promise.all(shell.styles.map(async (url) => {
            const response = await fetch(url);
            return response.ok && (response.headers.get('Content-Type') || '').includes('text/css');
          }));
          return {
            styles,
            diagnosticsAvailable: typeof diagnostics.bindProviderHealth === 'function',
            sameModule: helper === again,
            unrelatedAssetRejected: await fetch('/static/js/unrelated-cache-fixture.js')
              .then(() => false, () => true),
            exports: Object.keys(helper).sort(),
            order: helper.orderActionMenuItems([{ label: 'Delete' }, { label: 'Rename' }]).map(i => i.label),
            panels: panels.panelNames(),
          };
        }, shell);
        assert.deepEqual(result.styles, shell.styles.map(() => true));
        assert.equal(result.sameModule, true);
        assert.equal(result.diagnosticsAvailable, true);
        assert.equal(result.unrelatedAssetRejected, true);
        assert.deepEqual(result.order, ['Rename', 'Delete']);
        assert.ok(result.panels.includes('editor'));
        assert.equal(requests.some(url => url.includes('/galleryEditor.js')), false);
        console.log(JSON.stringify({ ...result, ...installed }));
      } finally { await browser.close(); }
    '''
    worker_source = (ROOT / "static/sw.js").read_text(encoding="utf-8")
    panels = re.findall(r"'(/static/js/panels\.js\?v=[A-Za-z0-9_-]+)'", worker_source)
    assert len(panels) == 1
    fixture = {
        "panels": panels[0],
        "worker": f"/static/sw.js?v={stylesheet_cache_version()}",
        "styles": stylesheet_urls(),
    }
    result = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT,
        capture_output=True, text=True, timeout=90,
        env={**os.environ, "MNERYS_STATIC_SHELL_FIXTURE": json.dumps(fixture)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    assert data["exports"] == ["SELECT_MENU_ICON", "actionMenuRank", "orderActionMenuItems"]
