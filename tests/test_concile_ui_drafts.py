"""Room isolation in the built UI. Hold actual HTTP dispatch replies, never run provider turns."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from test_concile_ui_e2e import NODE_BIN, _find_playwright_module_path, _start_isolated_http_server

_DRIVER = r"""
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[2]);
const [, , , url, roomA, roomB] = process.argv;
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 820 } });
    page.setDefaultTimeout(7000);
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    const input = page.locator('#concile-composer');
    const alert = page.locator('.banner-alert-slot');
    const checkbox = page.locator('.attachment-chip input[type="checkbox"]');
    const openRoom = async (id, name) => {
      await page.locator('.room-item[data-room-id="' + id + '"]').click();
      await page.waitForFunction(name => document.querySelector('.title-input')?.value === name, name);
    };
    const a = () => openRoom(roomA, 'Room A');
    const b = () => openRoom(roomB, 'Room B');
    // Delay delivery after the real HTTP response arrives. Keep one stable fetch wrapper:
    // enabling/disabling Chromium request interception mid-flight can disturb unrelated polls.
    await page.addInitScript(() => {
      const original = window.fetch;
      const gates = new Map();
      window.holdAction = action => {
        let ready, release;
        const received = new Promise(resolve => { ready = resolve; });
        const wait = new Promise(resolve => { release = resolve; });
        gates.set(action, { ready, received, release, wait });
      };
      window.waitForAction = action => gates.get(action).received;
      window.releaseAction = action => {
        gates.get(action).release();
        gates.delete(action);
      };
      window.fetch = async (url, options) => {
        const args = url === '/api/tool' ? JSON.parse(options.body).arguments : {};
        const gate = gates.get(args.action);
        const response = await original(url, options);
        if (gate) {
          gate.ready({ args, reply: await response.clone().json() });
          await gate.wait;
        }
        return response;
      };
    });
    const delay = async (action, submit) => {
      await page.evaluate(a => window.holdAction(a), action);
      await submit();
      const {args, reply} = await page.evaluate(a => window.waitForAction(a), action);
      assert.equal(args.room_id, roomA);
      return {args, reply, release: () => page.evaluate(a => window.releaseAction(a), action)};
    };
    const delayedSend = async (prompt, failed) => {
      const request = await delay('send', async () => {
        await input.fill(prompt);
        await input.press('Enter');
      });
      assert.equal(request.args.attachment_ids?.length, 1);
      assert.equal(request.reply.structuredContent.request_status === 'failed', failed);
      assert.equal(await checkbox.first().isChecked(), false, 'the next draft starts with no files selected');
      return async () => {
        await request.release();
        await page.waitForSelector('.composer-actions .btn-primary:enabled');
      };
    };

    await page.goto(url, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => document.querySelector('.title-input')?.value === 'Room A');
    await page.locator('input[type=file]').setInputFiles({
      name: 'draft.txt', mimeType: 'text/plain', buffer: Buffer.from('room A attachment'),
    });
    await page.waitForSelector('.attachment-chip input:checked');

    // A real delayed rejection must stay with its original room, even when B is empty.
    const fail = await delayedSend('first A', true);
    await b();
    await fail();
    assert.equal(await input.inputValue(), '', 'A must not restore into B');
    assert.equal(await alert.textContent(), '');
    assert.equal(await checkbox.count(), 0);
    await input.fill('unsent B');
    await a();
    assert.equal(await input.inputValue(), 'first A');
    assert.match(await alert.textContent(), /rejected A/);
    assert.equal(await checkbox.isChecked(), true);

    // Empty is a deliberate edit. A newer revision wins even after returning to A.
    const failAgain = await delayedSend('second A', true);
    await b();
    assert.equal(await input.inputValue(), 'unsent B');
    assert.equal(await alert.textContent(), '');
    await a();
    await input.fill('new A');
    await input.fill('');
    await failAgain();
    assert.equal(await input.inputValue(), '');
    assert.match(await alert.textContent(), /rejected A/);
    assert.equal(await checkbox.isChecked(), false);

    // Re-selecting the same attachment belongs to the next draft.
    await checkbox.check();
    const succeed = await delayedSend('accepted A', false);
    await b();
    await a();
    await input.fill('third A');
    await checkbox.uncheck();
    await checkbox.check();
    await succeed();
    assert.equal(await checkbox.isChecked(), true);
    assert.equal(await input.inputValue(), 'third A');
    assert.equal(await alert.textContent(), '');
    await b();
    assert.equal(await input.inputValue(), 'unsent B');
    await a();
    assert.equal(await input.inputValue(), 'third A');

    // Normal send consumes the selected attachment. A late fork must not navigate away from B.
    const fork = await delayedSend('fork A', false);
    await b();
    await fork();
    assert.equal(await input.inputValue(), 'unsent B');
    assert.equal(await page.locator('.title-input').inputValue(), 'Room B');
    await a();
    assert.equal(await checkbox.isChecked(), false);
    assert.equal(await input.inputValue(), '');

    // A delayed upload response cannot attach its file to the draft after a send.
    const upload = await delay('upload_attachment', () => page.locator('input[type=file]').setInputFiles({
      name: 'previous.txt', mimeType: 'text/plain', buffer: Buffer.from('earlier draft'),
    }));
    await checkbox.first().check();
    const last = await delayedSend('accepted A', false);
    await last();
    await input.fill('later A');
    // Synchronize with the fresh state read triggered by discarding the late upload snapshot.
    const refreshed = page.waitForResponse(response => {
      const body = response.request().postDataJSON();
      return body?.name === 'concile_app_state' && body.arguments.room_id === roomA && !body.arguments.known_version;
    });
    await upload.release();
    await refreshed;
    await page.locator('.attachment-chip').nth(1).waitFor();
    assert.equal(await page.locator('.attachment-chip input:checked').count(), 0);
    assert.equal(await input.inputValue(), 'later A');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
"""


def test_room_drafts_survive_out_of_order_dispatch_replies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pw_path = _find_playwright_module_path()
    if not pw_path or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")
    from concile.event_log_rooms import RoomNotFoundError

    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        ws = str(tmp_path / "workspace")
        fork = log.create_room(title="Fork", workspace_path=ws)["room_id"]
        b = log.create_room(title="Room B", workspace_path=ws)["room_id"]
        a = log.create_room(title="Room A", workspace_path=ws)["room_id"]

        def send(request):
            if request.prompt == "fork A":
                return {"run_id": "test-fork", "forked_room": True, "room_id": fork}
            if request.prompt == "accepted A":
                return {"run_id": "test-accepted"}
            raise RoomNotFoundError("rejected A")

        monkeypatch.setattr(orch, "send_message", send)
        driver = tmp_path / "drafts.cjs"
        driver.write_text(_DRIVER, encoding="utf-8")
        cap = srv.session_manager.mint_capability()["capability"]
        proc = subprocess.run([NODE_BIN, str(driver), pw_path, f"{base}/#cap={cap}", a, b],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode and ("Executable doesn't exist" in proc.stderr or "Cannot find module" in proc.stderr):
            pytest.skip("Chromium binary unavailable in this environment")
        assert proc.returncode == 0, proc.stderr
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()
