"""Exercise the read-only archive and time-based live feedback in the shipped UI."""

from __future__ import annotations

import json
import subprocess

import pytest

from test_concile_ui_e2e import DIST_HTML, NODE_BIN, _find_playwright_module_path, _start_isolated_http_server


def _browser(script, *, url="http://concile.invalid/", secret=""):
    pw = _find_playwright_module_path()
    if not pw or not NODE_BIN:
        pytest.skip("Playwright/Node not installed in this environment")
    driver = r"""
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[1]);
const fs = require('node:fs');
const {url, file} = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({viewport: {width: 390, height: 810}});
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    page.setDefaultTimeout(6000);
""" + script + r"""
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(err => { console.error(err.message); process.exitCode = 1; });
"""
    proc = subprocess.run([NODE_BIN, "-e", driver, pw], text=True, capture_output=True, timeout=44,
                          input=json.dumps({"file": str(DIST_HTML), "url": url}))
    if proc.returncode and "Executable doesn't exist" in proc.stderr:
        pytest.skip("Chromium not installed")
    if proc.returncode:
        pytest.fail((proc.stderr.replace(secret, "[redacted]") if secret else proc.stderr)[:780])


def test_browser_preserves_costs_focus_and_live_clocks_without_draft_actions():
    _browser(r"""
    const html = fs.readFileSync(file,'utf8');
    const now = Math.floor(Date.now()/1000);
    const room = {room_id:'r',title:'A',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      auto_mode:'complete',auto_max_rounds:0,seat_configs:['a','b'].map(handle => ({handle, label:handle, provider:'claude',
        enabled:true, access_mode:'read-only', model:'test'}))};
    const draft = {draft_id:'d1',run_id:'run',source:'a',target:'b',signal:'handoff',summary:'Check edit'};
    const state = {status:'streaming',provider:'claude',quiet_since:now-900,quiet_tool:true,
      activity:'stale message',partial_text:'[CONCILE_STATUS status=handoff to=@b]\n[CONCILE_STATUS status=discuss to=@b'};
    const actions = [];
    let releaseCatalog;
    const catalogReady = new Promise(resolve => { releaseCatalog = resolve; });
    const snap = {room, rooms:[room], events:[], runs:[], locale:'en', work_drafts:[draft],
      active_runs:[{run_id:'run',status:'running',seat_states:{a:state}}]};
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      if (name==='concile_app_dispatch') actions.push(args);
      if (name === 'concile_app_catalog') {
        await catalogReady;
        return route.fulfill({json:{structuredContent:{providers:{},workspaces:[]}}});
      }
      return route.fulfill({json:{structuredContent:snap}});
    });
    await page.goto(url);
    const focusId = 'concile-costs-btn';
    const button = page.locator('#' + focusId);
    await button.press('Enter');
    await page.locator('dialog.costs-dialog[open]').waitFor();
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.querySelector('dialog.costs-dialog'));
    assert.equal(await page.evaluate(() => document.activeElement.id), focusId);
    const old = await button.elementHandle();
    releaseCatalog();
    await page.waitForFunction(node => !node.isConnected, old);
    assert.equal(await page.evaluate(() => document.activeElement.id), focusId);
    const live = page.locator('.peer-progress');
    await live.filter({hasText:'Repeated status'}).waitFor();
    const first = await live.textContent();
    assert.match(first,/15m/);
    assert.doesNotMatch(first,/Unsent request/);
    await page.waitForFunction(v => document.querySelector('.peer-progress').textContent !== v, first);
    assert.equal(await page.locator('.activity-line:visible').filter({hasText:'stale message'}).count(),0);
    if (!(await page.locator('.seat-cfg-card').count())) await page.locator('.header-right .btn').click();
    assert.equal(await page.locator('#concile-work-btn, #concile-work-archive, .work-draft').count(),0);
    assert.deepEqual(actions, []);
    """)


def test_browser_archive_is_lazy_paginated_and_read_only(tmp_path, monkeypatch):
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        rid = log.create_room(title="Past", workspace_path=str(tmp_path / "workspace"))["room_id"]
        for n in range(101):
            log.put_work_item(rid, kind="request", source="user", target="codex", origin=f"task{n}",
                              summary=f"Note {n}", state="draft" if n == 0 else "pending")
        job = log.put_work_item(rid, kind="job", source="codex", target="codex", origin="export",
                                summary="Export <img src=x>", state="waiting", reference="film-1")
        # A single historical record can exceed the host response size once escaped.
        with log._write() as conn:
            conn.execute("UPDATE work_items SET detail=? WHERE item_id=?",
                         ("α\n" * 160_000 + "END", job["item_id"]))
        cap = srv.session_manager.mint_capability()["capability"]
        _browser(r"""
    const pages = [], actions = [];
    let releaseCatalog;
    const catalogReady = new Promise(resolve => { releaseCatalog = resolve; });
    await page.route('**/api/tool', async route => {
      if (route.request().postDataJSON().name === 'concile_app_catalog') await catalogReady;
      await route.continue();
    });
    page.on('request', r => {
      if (!r.url().endsWith('/api/tool')) return;
      const {name,arguments:args} = r.postDataJSON();
      if (name==='concile_app_dispatch') actions.push(args.action);
      if (args?.work_page !== undefined) pages.push([args.work_page,args.work_chunk||0]);
    });
    await page.goto(url);
    await page.locator('.auto-quick-sel').waitFor();
    if (!(await page.locator('.seat-cfg-card').count())) await page.locator('.header-right .btn').click();
    const btn = page.locator('.room-runtime-bar #concile-work-archive');
    await btn.waitFor();
    assert.equal(await page.locator('.header-right #concile-work-archive, #concile-work-btn').count(),0);
    assert.deepEqual(pages, []);
    // A slow provider catalog can rebuild the panel between keyboard focus and Enter.
    await btn.focus();
    const old = await btn.elementHandle();
    releaseCatalog();
    await page.waitForFunction(node => !node.isConnected, old);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'concile-work-archive');
    await page.keyboard.press('Enter');
    await page.locator('dialog.work-archive[open]').waitFor();
    const dlg = page.locator('dialog.work-archive');
    const cards = dlg.locator('details');
    const first = cards.first();
    await first.locator('summary').click();
    assert.equal(await cards.count(), 1);
    assert.match(await first.innerText(), /film-1/);
    assert.equal(await first.locator('.work-detail').textContent(), 'α\n'.repeat(160000) + 'END');
    assert.equal(await dlg.locator('img,textarea,input,select,form').count(),0);
    assert.ok(pages.length>1);
    assert.deepEqual(pages, pages.map((_,i)=>[0,i]));
    const more = dlg.locator('.work-more');
    await more.click();
    await cards.nth(100).waitFor();
    assert.ok(await cards.nth(1).locator('summary').evaluate(el=>el===document.activeElement));
    await more.click();
    await cards.nth(101).waitFor();
    assert.deepEqual(pages.slice(-2),[[1,0],[101,0]]);
    assert.match(await cards.last().innerText(), /Unsent draft/);
    assert.equal(await cards.last().locator('.work-summary').textContent(), 'Note 0');
    assert.equal(await dlg.locator('button:visible').count(),1);
    assert.ok(await dlg.locator('.modal-body').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.activeElement?.id==='concile-work-archive');
    assert.deepEqual(actions, []);
    """, url=f"{base}/#cap={cap}", secret=cap)
        assert not log.list_runs(rid)
        assert log.get_work_item(rid, job["item_id"])["state"] == "waiting"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


def test_archive_rejects_partial_or_stale_pages_before_display():
    _browser(r"""
    const html = fs.readFileSync(file,'utf8');
    const room = {room_id:'r',title:'Past',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      auto_mode:'complete',auto_max_rounds:0,seat_configs:[{provider:'claude',handle:'a',enabled:true}]};
    const snap = {room,rooms:[room],events:[],runs:[],locale:'en',work_stamp:42,work_total:1};
    const item = {item_id:'wi',room_id:'r',kind:'request',source:'a',target:'user',state:'running',
      summary:'Evidence',detail:'<img src=x>',updated_at:1,revision:1};
    let calls = 0;
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      if (name==='concile_app_catalog') return route.fulfill({json:{structuredContent:{providers:{},workspaces:[]}}});
      if (args?.work_page!==undefined) {
        const page = {room_id:'r',work_page:0,work_total:1,work_stamp:42,work_items:[item]};
        if (++calls===1) Object.assign(page,{work_items:[],work_chunk:0,work_chunk_count:2,work_json_chunk:'{"detail":"partial'});
        if (calls===2) Object.assign(page,{work_items:[],work_chunk:1,work_chunk_count:2,work_json_chunk:'"}',work_stamp:43});
        return route.fulfill({json:{structuredContent:page}});
      }
      return route.fulfill({json:{structuredContent:snap}});
    });
    await page.goto(url);
    await page.locator('.auto-quick-sel').waitFor();
    if (!(await page.locator('.seat-cfg-card').count())) await page.locator('.header-right .btn').click();
    await page.locator('#concile-work-archive').click();
    const dlg = page.locator('dialog.work-archive');
    await dlg.locator('[role=alert]').filter({hasText:'Failed to load'}).waitFor();
    assert.equal(await dlg.locator('details').count(),0);
    await dlg.locator('.work-more').click();
    await dlg.locator('summary').click();
    assert.equal(await dlg.locator('.work-detail').innerText(),'<img src=x>');
    assert.equal(await dlg.locator('img').count(),0);
    assert.equal(calls,3);
    """)
