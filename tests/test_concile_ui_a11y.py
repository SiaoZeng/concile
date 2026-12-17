"""Accessibility smoke test (plan 5E) of the real built UI in headless Chromium against an isolated server.

Checks landmark/widget roles (navigation, main, log, live region, listbox/combobox, dialog, menu) and the
keyboard paths: arrow keys in the room list, Ctrl+K (Cmd+K on macOS) search dialog with focus entry and return,
a same-chat jump that keeps the focus on the revealed message, the room menu
(arrows, Escape back to its trigger), an export started from the keyboard whose download equals the server's
document, and the tabs of the cost dashboard. Never touches `~/.concile` (tmp DB, ephemeral port); no provider turns run.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from test_concile_ui_e2e import NODE_BIN, _find_playwright_module_path, _start_isolated_http_server

_DRIVER = r"""
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[2]);
const startUrl = process.argv[3];
const downloadPath = process.argv[4];

(async () => {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ viewport: { width: 1280, height: 820 }, acceptDownloads: true });
  const page = await context.newPage();
  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  await page.goto(startUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#concile-composer', { timeout: 10000 });
  await page.waitForSelector('.room-item[data-room-id]', { timeout: 10000 });
  await page.waitForSelector('[data-seq]', { timeout: 10000 });

  // 1. Landmarks and widget roles.
  const roles = await page.evaluate(() => {
    const q = (s) => document.querySelector(s);
    const composer = q('#concile-composer');
    return {
      nav: Boolean(q('[role="navigation"] .room-list')) && Boolean(q('[role="navigation"]').getAttribute('aria-label')),
      main: Boolean(q('[role="main"] #concile-composer')),
      log: q('[role="log"]')?.getAttribute('aria-live') === 'off' && Boolean(q('[role="log"]').getAttribute('aria-label')),
      liveRegion: q('[role="status"][aria-live="polite"].sr-only') !== null,
      liveZone: Boolean(q('.live-zone[role="region"]')?.getAttribute('aria-label')),
      composerLabel: Boolean(composer.getAttribute('aria-label')),
      combobox: composer.getAttribute('aria-controls') === 'concile-slash-popup'
        && q('#concile-slash-popup')?.getAttribute('role') === 'listbox'
        && composer.getAttribute('aria-expanded') === 'false',
      layoutGroup: q('.seg[role="group"] [aria-pressed="true"]') !== null,
      menuTrigger: q('.conv-menu-trigger')?.getAttribute('aria-haspopup') === 'menu',
    };
  });
  for (const [name, ok] of Object.entries(roles)) assert.ok(ok, `role check failed: ${name}`);

  // 2. Slash popup as a combobox: options, active descendant, Escape closes.
  const composer = page.locator('#concile-composer');
  await composer.click();
  await composer.fill('/');
  await page.waitForFunction(() => document.querySelector('#concile-composer').getAttribute('aria-expanded') === 'true');
  const slash = await page.evaluate(() => {
    const ta = document.querySelector('#concile-composer');
    const active = document.getElementById(ta.getAttribute('aria-activedescendant') || '');
    return { options: document.querySelectorAll('#concile-slash-popup [role="option"]').length,
             activeSelected: active?.getAttribute('aria-selected') === 'true' };
  });
  assert.ok(slash.options > 0 && slash.activeSelected, JSON.stringify(slash));
  await composer.fill('');
  await page.waitForFunction(() => document.querySelector('#concile-composer').getAttribute('aria-expanded') === 'false');

  // 3. Room list: arrow keys move between conversations.
  const rows = page.locator('.room-item[data-room-id]');
  assert.ok((await rows.count()) >= 2);
  await rows.nth(0).focus();
  await page.keyboard.press('ArrowDown');
  const movedTo = await page.evaluate(() => document.activeElement?.dataset?.roomId || '');
  assert.equal(movedTo, await rows.nth(1).getAttribute('data-room-id'));
  await page.keyboard.press('Home');
  assert.equal(await page.evaluate(() => document.activeElement?.dataset?.roomId || ''),
               await rows.nth(0).getAttribute('data-room-id'));

  // 4. Ctrl+K: modal dialog with a name, focus inside, results reachable by arrows, Escape returns focus.
  // Cmd+K on macOS (Ctrl+K stays the text fields' kill-line there), Ctrl+K elsewhere.
  await page.keyboard.press('ControlOrMeta+k');
  const dlg = page.locator('dialog.search-dialog[open]');
  await dlg.waitFor({ timeout: 5000 });
  const named = await page.evaluate(() => {
    const d = document.querySelector('dialog.search-dialog');
    const label = document.getElementById(d.getAttribute('aria-labelledby') || '');
    return Boolean(label?.textContent) && d.contains(document.activeElement)
      && document.activeElement.matches('input[type="search"]')
      && d.querySelector('[role="search"]') !== null && d.querySelector('[role="status"]') !== null;
  });
  assert.ok(named, 'search dialog is named and takes the focus');
  await page.keyboard.type('needle');
  await page.waitForSelector('dialog.search-dialog .search-hit', { timeout: 5000 });
  await page.keyboard.press('ArrowDown');
  assert.ok(await page.evaluate(() => document.activeElement?.classList.contains('search-hit')));
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('dialog.search-dialog'));
  assert.ok(await page.evaluate(() => document.activeElement?.classList.contains('room-item')), 'focus returned to the opener');

  // 4b. Searching from Providers must reveal the conversation and focus the matching message.
  await page.locator('#concile-providers').click();
  assert.equal(await page.locator('#concile-composer').isVisible(), false);
  await page.keyboard.press('ControlOrMeta+k');
  await dlg.waitFor({ timeout: 5000 });
  await page.keyboard.type('needle');
  await page.waitForSelector('dialog.search-dialog .search-hit', { timeout: 5000 });
  await page.keyboard.press('ArrowDown');
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => !document.querySelector('dialog.search-dialog'));
  await page.waitForTimeout(150);
  const jumped = await page.evaluate(() => ({
    seq: document.activeElement?.dataset?.seq || '', flash: document.activeElement?.classList.contains('search-flash'),
  }));
  assert.ok(jumped.seq && jumped.flash, `focus stays on the revealed message: ${JSON.stringify(jumped)}`);
  await rows.nth(0).focus();

  // 5. Room menu: opens on Enter with focus on the first item, arrows move, Escape returns to the trigger.
  const roomId = await rows.nth(0).getAttribute('data-room-id');
  const trigger = () => page.locator(`.room-item[data-room-id="${roomId}"] .conv-menu-trigger`);
  await trigger().focus();
  await page.keyboard.press('Enter');
  await page.waitForSelector('.ctx-menu[role="menu"]', { timeout: 5000 });
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('role')), 'menuitem');
  const first = await page.evaluate(() => document.activeElement.textContent);
  await page.keyboard.press('ArrowDown');
  assert.notEqual(await page.evaluate(() => document.activeElement.textContent), first);
  await page.keyboard.press('ArrowUp');
  assert.equal(await page.evaluate(() => document.activeElement.textContent), first);
  assert.equal(await trigger().getAttribute('aria-expanded'), 'true');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('.ctx-menu'));
  assert.ok(await page.evaluate((id) => document.activeElement?.matches(`.room-item[data-room-id="${id}"] .conv-menu-trigger`), roomId),
            'Escape returns focus to the menu trigger');

  // 6. Export from the keyboard: menu -> "Export (JSON)" -> a verified download.
  await page.keyboard.press('Enter');
  await page.waitForSelector('.ctx-menu[role="menu"]');
  const exportItem = page.locator('.ctx-menu [role="menuitem"]', { hasText: 'Export (JSON)' });
  for (let i = 0; i < 30 && !(await exportItem.evaluate((el) => el === document.activeElement)); i++) {
    await page.keyboard.press('ArrowDown');
  }
  const [download] = await Promise.all([page.waitForEvent('download', { timeout: 10000 }), page.keyboard.press('Enter')]);
  await download.saveAs(downloadPath);

  // 7. Cost dashboard: a dialog with WAI-ARIA tabs (roving tabindex, arrows), focus back on the header button.
  await page.locator('#concile-costs-btn').focus();
  await page.keyboard.press('Enter');
  await page.waitForSelector('dialog.costs-dialog[open] [role="tablist"]', { timeout: 5000 });
  const tabState = () => page.evaluate(() => {
    const tabs = [...document.querySelectorAll('dialog.costs-dialog [role="tab"]')];
    const panel = document.querySelector('dialog.costs-dialog [role="tabpanel"]');
    return { selected: tabs.findIndex((b) => b.getAttribute('aria-selected') === 'true'),
             tabbable: tabs.filter((b) => b.tabIndex === 0).length,
             labelled: panel.getAttribute('aria-labelledby') === tabs.find((b) => b.getAttribute('aria-selected') === 'true').id,
             rows: panel.querySelectorAll('tbody tr').length,
             focusIsTab: document.activeElement?.getAttribute('role') === 'tab' };
  });
  await page.locator('dialog.costs-dialog [role="tab"][aria-selected="true"]').focus();
  let ts = await tabState();
  assert.deepEqual([ts.selected, ts.tabbable, ts.labelled, ts.rows], [0, 1, true, 2], JSON.stringify(ts));
  await page.keyboard.press('ArrowRight');
  ts = await tabState();
  assert.deepEqual([ts.selected, ts.tabbable, ts.labelled, ts.focusIsTab, ts.rows], [1, 1, true, true, 2], JSON.stringify(ts));
  assert.deepEqual(await page.locator('dialog.costs-dialog tbody th').allTextContents(), ['historical-a', 'Unknown instance']);
  assert.match(await page.locator('.costs-scope').innerText(), /3 loaded messages/);
  assert.match(await page.locator('.costs-note').innerText(), /1 replies without a reported cost/);
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('dialog.costs-dialog'));
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'concile-costs-btn');

  assert.equal(pageErrors.length, 0, `page errors: ${pageErrors.join('; ')}`);
  await browser.close();
  console.log(JSON.stringify({ ok: 'A11Y_SMOKE_OK', roomId, filename: download.suggestedFilename() }));
})().catch((err) => { console.error(err); process.exit(1); });
"""


def test_a11y_roles_and_keyboard_paths_in_the_built_ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pw_path = _find_playwright_module_path()
    if not pw_path or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")
    from concile.room_io import export_room

    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        ws = str(tmp_path / "workspace")
        other = log.create_room(title="5E second room", workspace_path=ws)
        room = log.create_room(title="5E a11y room", workspace_path=ws)
        for rid in (other["room_id"], room["room_id"]):
            log.append_event(rid, author_seat="user", kind="question", content="find the needle in this chat")
            log.append_event(rid, author_seat="codex", kind="proposal", content="A reply with a needle, too.",
                             metadata={"run_id": "5e-run", "provider": "codex", "instance": "historical-a", "cost_reported": True, "cost_usd": 0.02,
                                       "usage": {"input_tokens": 50, "output_tokens": 7, "total_tokens": 57}})
            log.append_event(rid, author_seat="claude", kind="critique", content="Second seat.",
                             metadata={"run_id": "5e-run", "provider": "claude", "cost_reported": False,
                                       "usage": {"input_tokens": 5, "output_tokens": 1, "total_tokens": 6}})
        cap = srv.session_manager.mint_capability()["capability"]
        driver = tmp_path / "5e_a11y_driver.cjs"
        driver.write_text(_DRIVER, encoding="utf-8")
        download = tmp_path / "5e_a11y_export.json"
        proc = subprocess.run([NODE_BIN, str(driver), pw_path, f"{base}/#cap={cap}", str(download)],
                              capture_output=True, text=True, timeout=90)
        if proc.returncode != 0 and ("Executable doesn't exist" in proc.stderr or "Cannot find module" in proc.stderr):
            pytest.skip(f"Chromium binary unavailable in this environment: {proc.stderr[:200]}")
        assert proc.returncode == 0, f"a11y smoke failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        assert result["ok"] == "A11Y_SMOKE_OK"
        data = download.read_bytes()
        stamp = json.loads(data)["exported_at"]
        expected, _ = export_room(log, result["roomId"], exported_at=stamp)
        assert data == expected.encode("utf-8")
        assert result["filename"].endswith(".json")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()
