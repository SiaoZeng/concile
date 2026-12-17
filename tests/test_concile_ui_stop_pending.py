"""A room Stop must also cancel a send held in the browser behind a seat write."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from test_concile_ui_e2e import DIST_HTML, NODE_BIN, _find_playwright_module_path


_DRIVER = r"""
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[2]);
const html = require('node:fs').readFileSync(process.argv[3], 'utf8');
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 820 } });
    page.setDefaultTimeout(7000);
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    const actions = [];
    let releaseWrite;
    const writeGate = new Promise(resolve => { releaseWrite = resolve; });
    let running = true;
    let access = 'full-access';
    const snapshot = () => {
      const room = {
        room_id: 'a', title: 'Room A', layout: 'stream', workspace_path: '', default_access_mode: access,
        auto_mode: 'off', created_at: 1, updated_at: 1,
        seat_configs: [{ handle: 'astra', label: 'Astra', provider: 'claude',
                         model: 'test', enabled: true, access_mode: access }],
      };
      return { room, rooms: [room], events: [], runs: [], locale: 'en',
               active_runs: running ? [{ run_id: 'busy', status: 'running', seat_states: {} }] : [] };
    };
    // Serve the real bundle, with all HTTP traffic intercepted. No provider or listening port is needed.
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType() === 'document') return route.fulfill({ contentType: 'text/html', body: html });
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const { name, arguments: args } = req.postDataJSON();
      const reply = structuredContent => route.fulfill({ json: { structuredContent } });
      if (name === 'concile_app_state') return reply(snapshot());
      if (name !== 'concile_app_dispatch') return reply({});
      actions.push(args.action);
      if (args.action === 'set_access_all') {
        access = args.access_mode;
        const saved = snapshot();
        await writeGate;
        return reply(saved);
      }
      if (args.action === 'stop_run') {
        running = false;
        return reply({ ...snapshot(), stopped_run_ids: ['busy'] });
      }
      return reply(snapshot());
    });
    const isAction = (req, action) => req.url().endsWith('/api/tool')
      && req.postDataJSON().arguments?.action === action;
    await page.goto('http://concile.invalid/');
    const input = page.locator('#concile-composer');
    const prompt = 'Follow up on the current run';
    await input.fill(prompt);
    const saving = page.waitForRequest(req => isAction(req, 'set_access_all'));
    await page.locator('#concile-providers').click();
    await page.locator('#bulk-access .seg').locator('button').first().click();
    assert.equal((await saving).postDataJSON().arguments.access_mode, 'read-only');
    await page.locator('#concile-providers').click();
    await page.locator('.composer-actions .btn-primary').click();
    assert.equal(await input.inputValue(), '');
    const stopped = page.waitForResponse(res => isAction(res.request(), 'stop_run'));
    await page.locator('.composer-actions .btn-danger').click();
    assert.deepEqual((await (await stopped).json()).structuredContent.stopped_run_ids, ['busy']);
    const saved = page.waitForResponse(res => isAction(res.request(), 'set_access_all'));
    releaseWrite();
    await saved;
    await page.waitForSelector('.composer-actions .btn-primary:enabled');
    assert.deepEqual(actions, ['set_access_all', 'stop_run'], 'the stopped send must not reach the server');
    assert.equal(await input.inputValue(), prompt, 'retain the unsent draft');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exit(1); });
"""


def test_room_stop_cancels_send_awaiting_seat_write(tmp_path: Path) -> None:
    playwright = _find_playwright_module_path()
    if not playwright or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")
    driver = tmp_path / "stop_pending.cjs"
    driver.write_text(_DRIVER, encoding="utf-8")
    proc = subprocess.run([NODE_BIN, str(driver), playwright, str(DIST_HTML)],
                          capture_output=True, text=True, timeout=40)
    if proc.returncode and "Executable doesn't exist" in proc.stderr:
        pytest.skip("Chromium binary unavailable in this environment")
    assert proc.returncode == 0, proc.stderr
