"""Exercise work requests, decisions and time-based live feedback in the shipped UI."""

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
    const open = async () => {
      await page.goto(url);
      await page.locator('#concile-work-btn').press('Enter');
      await page.locator('.work-dialog').waitFor();
    };
    const confirm = () => page.locator('.confirm-actions button[value=confirm]').click();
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


@pytest.mark.parametrize("focus_id", ["concile-work-btn", "concile-costs-btn"])
def test_browser_unconfirmed_draft_live_clocks_and_explicit_forward(focus_id):
    _browser(r"""
    const html = fs.readFileSync(file,'utf8');
    const now = Math.floor(Date.now()/1000);
    const room = {room_id:'r',title:'A',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      auto_mode:'complete',auto_max_rounds:0,seat_configs:['a','b'].map(handle => ({handle, label:handle, provider:'claude',
        enabled:true, access_mode:'read-only', model:'test'}))};
    const draft = {draft_id:'d1',run_id:'run',reference:'build-47',source:'a',target:'b',signal:'handoff',summary:'Check <img src=x> edit'};
    const state = {status:'streaming',provider:'claude',quiet_since:now-900,quiet_tool:true,
      activity:'stale message',partial_text:'[CONCILE_STATUS status=handoff to=@b]\n[CONCILE_STATUS status=discuss to=@b'};
    const actions = [];
    let releaseCatalog;
    const catalogReady = new Promise(resolve => { releaseCatalog = resolve; });
    const snap = () => ({room, rooms:[room], events:[], runs:[], locale:'en', work_drafts:actions.length ? [] : [draft],
      work_items:actions.length ? [{...draft, item_id:'wi_1', revision:1, kind:'request', state:'forwarded',
        room_id:'r', created_at:now-300, updated_at:now, allowed_next:['cancelled'], due_at:now-60}] : [],
      active_runs:[{run_id:'run',status:'running',seat_states:{a:state}}]});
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
      return route.fulfill({json:{structuredContent:snap()}});
    });
    await page.goto(url);
    // Keyboard input can straddle the asynchronous catalog refresh on first open.
    const focusId = 'FOCUS_ID';
    const button = page.locator('#' + focusId);
    await button.focus();
    if (focusId === 'concile-costs-btn') {
      await page.keyboard.press('Enter');
      await page.locator('dialog.costs-dialog[open]').waitFor();
      await page.keyboard.press('Escape');
      await page.waitForFunction(() => !document.querySelector('dialog.costs-dialog'));
      assert.equal(await page.evaluate(() => document.activeElement.id), focusId);
    }
    const old = await button.elementHandle();
    releaseCatalog();
    await page.waitForFunction(node => !node.isConnected, old);
    assert.equal(await page.evaluate(() => document.activeElement.id), focusId);
    if (focusId !== 'concile-work-btn') await page.locator('#concile-work-btn').focus();
    await page.keyboard.press('Enter');
    await page.locator('.work-dialog').waitFor();
    const live = page.locator('.peer-progress');
    await live.filter({hasText:'Repeated status'}).waitFor();
    assert.match(await live.textContent(),/15m/);
    assert.match(await live.textContent(),/Unsent request/);
    assert.equal(await page.locator('.activity-line:visible').filter({hasText:'stale message'}).count(),0);
    const forward = page.locator('.work-draft button');
    await forward.click();
    assert.match(await page.locator('.confirm-body').textContent(),/build-47/);
    assert.equal(await page.locator('.work-dialog img, .confirm-dialog img').count(),0);
    await page.keyboard.press('Escape');
    assert.equal(actions.length,0);
    await forward.click();
    await confirm();
    await page.locator('[data-work-state=forwarded]').waitFor();
    assert.equal(actions.length,1);
    assert.equal(actions[0].action,'work_forward');
    assert.equal(actions[0].work_draft_id,'d1');
    assert.equal(actions[0].room_id,'r');
    assert.ok(actions[0].client_request_id);
    assert.equal(await page.locator('.work-draft').count(),0);
    await page.locator('.work-time').filter({hasText:'Overdue'}).waitFor();
    const time = await page.locator('.work-time').textContent();
    await page.waitForFunction(prev => document.querySelector('.work-time').textContent !== prev, time);
    assert.ok(await page.locator('.modal-body').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.activeElement?.id==='concile-work-btn');
    """.replace("FOCUS_ID", focus_id))


def test_browser_work_decision_reference_and_tracking_only(tmp_path, monkeypatch):
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        room = log.create_room(title="Work", workspace_path=str(tmp_path / "workspace"),
                               seat_configs=[{"handle": "a", "provider": "claude", "model": "test",
                                              "enabled": True, "access_mode": "read-only"}])
        cap = srv.session_manager.mint_capability()["capability"]
        _browser(r"""
    await page.goto(url);
    await page.locator('.room-runtime-bar').waitFor();
    assert.equal(await page.locator('.header-right #concile-work-btn').count(), 0);
    await page.locator('.room-runtime-bar #concile-work-btn').press('Enter');
    await page.locator('.work-dialog').waitFor();
    async function create(kind, summary) {
      const section = page.locator('.work-create');
      await section.locator('summary').click();
      await section.locator('[name=work_kind]').selectOption(kind);
      await section.locator('[name=work_summary]').fill(summary);
      await section.locator('[name=work_reference]').fill('v3.4');
      if (kind === 'job') {
        const local = new Date(Date.now()+43200000);
        const due = new Date(local.getTime()-local.getTimezoneOffset()*60000).toISOString().slice(0,16);
        await section.locator('[name=work_due_at]').fill(due);
        await section.locator('[name=work_target]').selectOption('a');
        await section.locator('[name=work_resource]').fill('studio');
        await section.locator('[name=work_depends_on]').selectOption({index:1});
      }
      await section.locator('[type=submit]').click();
      const item = page.locator('.work-item').filter({hasText:summary});
      await item.waitFor();
      await page.locator('.header-right #concile-work-btn').waitFor({state:'attached'});
      assert.equal(await page.locator('#concile-work-btn').count(), 1);
      await item.locator('summary').click();
      return item;
    }
    const decision = await create('decision','Approve the preview');
    const reason = 'Confirmed '.repeat(24) + 'Verified both versions now';
    assert.equal(reason.length,266);
    assert.equal(await decision.locator('[name=work_detail]:visible').count(),0);
    await decision.locator('[name=work_state]').selectOption('completed');
    await decision.locator('[name=work_detail]').fill(reason);
    await decision.locator('[type=submit]').click();
    const body = page.locator('.confirm-dialog');
    await body.filter({hasText:'v3.4'}).waitFor();
    assert.ok((await body.textContent()).includes('Approve the preview'));
    await confirm();
    const completed = page.locator('[data-work-state=completed]');
    await completed.waitFor({state:'attached'});
    assert.equal(await completed.locator('p').textContent(),reason);
    const job = await create('job','Render an image');
    assert.equal(await job.locator('option[value=completed]').count(),0);
    assert.equal(await job.locator('[name=work_detail]:visible').count(),0);
    await job.locator('[name=work_state]').selectOption('review');
    const evidence = 'Technical evidence '.repeat(300) + 'checksum';
    await job.locator('[name=work_detail]').fill(evidence);
    assert.ok(await job.locator('[name=work_state]').isDisabled());
    const check = job.locator('.work-check');
    await check.click();
    await body.filter({hasText:'read-only'}).waitFor();
    assert.ok((await body.textContent()).includes('@a'));
    await page.keyboard.press('Escape');
    await check.click();
    await confirm();
    await job.filter({hasText:'Scheduled'}).waitFor();
    assert.equal(await check.count(),0);
    assert.equal(await job.locator('[name=work_detail]').inputValue(),evidence);
    await job.locator('[name=work_detail]').fill('');
    await job.locator('[name=work_state]').selectOption('cancelled');
    await job.locator('[type=submit]').click();
    await body.filter({hasText:'external'}).waitFor();
    await confirm();
    await page.locator('[data-work-state=cancelled]').waitFor({state:'attached'});
    """, url=base + "/#cap=" + cap, secret=cap)
        items = {r['kind']: r for r in log.list_work_items(room["room_id"])}
        assert items["decision"]["state"] == "completed"
        assert items["decision"]["detail"] == "Confirmed " * 24 + "Verified both versions now"
        assert items["decision"]["target"] == "user"
        assert items["job"]["state"] == "cancelled"
        assert items["job"]["depends_on"] == items["decision"]["item_id"]
        assert items["job"]["resource"] == "studio"
        schedules = orch.scheduler.list_schedules(room_id=room["room_id"])
        assert len(schedules) == 1 and schedules[0]["kind"] == "once"
        assert not log.list_runs(room["room_id"])
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


def test_old_wait_note_opens_work_without_a_turn_and_reconciles_two_observations(tmp_path, monkeypatch):
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        room = log.create_room(title="Wait", auto_mode="complete", workspace_path=str(tmp_path / "workspace"))
        rid = room["room_id"]
        log.append_event(rid, author_seat="user", kind="system_note", content="Work is pending.",
                         metadata={"autopilot": True, "autopilot_event": "stop_andon",
                                   "reason_code": "work_pending", "resumable": True})
        for i in range(101):
            log.put_work_item(rid, kind="request", source="user", target="codex", origin=f"task{i}",
                              summary=f"Observation {i}")
        for source in ["primary", "copy"]:
            log.put_work_item(rid, kind="job", source="codex", target="codex", origin=source,
                              summary=source, state="waiting",
                              reference="farm:pid-25:/export/8" if source == "copy" else "farm:/export/8")
        cap = srv.session_manager.mint_capability()["capability"]
        _browser(r"""
    await page.goto(url);
    const btn = page.locator('[data-pause-action=work]');
    await btn.waitFor();
    await page.locator('.autopilot-paused').filter({hasText:'Waiting × 2'}).waitFor();
    assert.equal(await page.locator('[data-pause-action=continue]').count(), 0);
    assert.match(await page.locator('#concile-work-btn').textContent(), /103/);
    await btn.press('Enter');
    await page.locator('.work-more').click();
    await page.locator('.work-item').filter({hasText:'Observation 0'}).waitFor();
    const copy = page.locator('.work-item').filter({has:page.locator('.work-summary',{hasText:'copy'})});
    assert.match(await copy.locator('summary').innerText(), /Possible duplicate.*host and path/i);
    assert.match(await copy.locator('.work-time').innerText(), /Last record/);
    await copy.locator('summary').click();
    await copy.locator('[name=work_state]').selectOption('waiting');
    assert.equal(await copy.locator('[name=work_detail]').evaluate(el=>el.required),true);
    await copy.locator('[name=work_detail]').fill('Exported frame 500');
    await copy.locator('[type=submit]').click();
    await copy.locator('p').filter({hasText:'Exported frame 500'}).waitFor();
    assert.equal(await copy.locator('.work-check').count(),0);
    await copy.locator('.work-choose').click();
    await copy.locator('.work-link').click();
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('[data-work-state=cancelled]').count(),0);
    await copy.locator('.work-link').click();
    await confirm();
    await page.locator('[data-work-state=cancelled]').waitFor({state:'attached'});
    assert.equal(await page.locator('.work-match').count(),0);
    await page.keyboard.press('Escape');
    await page.locator('.autopilot-paused').filter({hasText:'Waiting × 1'}).waitFor();
    await btn.press('Enter');
    await page.locator('.work-dialog').waitFor();
    """, url=f"{base}/#cap={cap}", secret=cap)
        assert not log.list_runs(rid)
        assert log.work_blockers(rid)["job"] == 1
        assert not any(ev["kind"] == "question" for ev in log.list_events(rid))
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()
        orch.close()
        log.close()


def test_browser_check_now_requires_cost_confirmation_and_never_updates_the_job(tmp_path, monkeypatch):
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        room = log.create_room(title="Report", workspace_path=str(tmp_path / "workspace"),
                               seat_configs=[{"handle": "a", "provider": "claude", "model": "test",
                                              "enabled": True, "access_mode": "read-only"}])
        rid = room["room_id"]
        job = log.put_work_item(rid, kind="job", target="a", source="user", summary="Upload",
                                origin="upload", state="running", reference="storage:upload-8", due_at=1)
        job = log.transition_work_item(rid, job["item_id"], state="running", revision=1, detail="Chunk 25 of 79")
        cap = srv.session_manager.mint_capability()["capability"]
        _browser(r"""
    await open();
    const job = page.locator('.work-item');
    await job.locator('summary').click();
    const check = job.getByRole('button',{name:'Check once now'});
    await check.click();
    const body = page.locator('.confirm-scope');
    assert.match(await body.innerText(),/read-only.*@a.*model credits/);
    assert.match(await page.locator('.confirm-body').textContent(),/Chunk 25 of 79/);
    await page.keyboard.press('Escape');
    assert.equal(await job.locator('.work-check').count(),1);
    assert.equal(await page.locator('[data-work-state=running]').count(),1);
    """, url=f"{base}/#cap={cap}", secret=cap)
        assert log.get_work_item(rid, job["item_id"]) == job
        assert not orch.scheduler.list_schedules() and not log.list_runs(rid)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


def test_browser_job_acceptance_and_optional_resume_are_separate_confirmed_actions():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const now = Math.floor(Date.now()/1000);
    const room = {room_id:'r',title:'Test',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      auto_mode:'complete',auto_max_rounds:0,seat_configs:['a','b'].map(handle => ({handle, label:handle, provider:'claude',
        enabled:true, access_mode:'read-only', model:'test'}))};
    const events = [1,2].map(seq => ({seq, room_id:'r', author_seat:'user', kind:'system_note',
      content:'Historical pause ' + seq, metadata:{autopilot:true, autopilot_event:'stop_andon',
        reason_code:'work_pending', resumable:true}}));
    for (const [i,kind] of ['question','proposal'].entries()) {
      events.push({seq:3+i,room_id:'r',round_id:'check',kind,author_seat:i?'a':'user',target_seats:['a'],
        content:'Read-only observation',metadata:{work_check_id:'sch_check_last_1'}});
    }
    const actions = [];
    let token = 'old';
    const snapshot = () => {
      const n = actions.length;
      const items = ['first','last'].map((item_id,i) => {
        const state = i < n ? 'completed' : i === n ? 'review' : 'running';
        return {room_id:'r', item_id, kind:'job', state, source:'user', target:'a', created_at:now, updated_at:now,
          revision:3+i, reference:'ref-'+i, summary:'Check '+i, detail:'Latest evidence <img src=x> '+i,
          allowed_next:state==='review' ? ['failed','completed'] : [],
          ...(n===0 && i===1 ? {due_at:now-120,check_status:'active'} : {}),
          ...(n===1 && i===1 ? {resume_digest:token, resume_targets:['a','b']} : {})};
      });
      return {room,rooms:[room],events,runs:[],locale:'en',work_items:items,effective_seat_policies:Object.fromEntries(
          ['a','b'].map(h=>[h,{effective_access_mode:'read-only',blocked:false,enforceable:true}])),
        work_blockers:{job:2-n,review:n<2?1:0,observing:n===0?1:0,running:n===0?1:0},state_version:token+n};
    };
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      if (name==='concile_app_dispatch') actions.push(args);
      return route.fulfill({json:{structuredContent:name==='concile_app_catalog'?{providers:{},workspaces:[]}:snapshot()}});
    });
    await page.goto(url);
    const note = page.locator('.autopilot-paused').last();
    await note.waitFor();
    assert.match(await note.textContent(),/Review and accept × 1/);
    assert.match(await note.textContent(),/Autopilot paused.*Running × 1/);
    assert.match(await note.innerText(),/Last report only.*in chat/);
    assert.match(await note.innerText(),/Check · Scheduled × 1/);
    assert.doesNotMatch(await note.innerText(),/Overdue/);
    assert.equal(await note.locator('button').innerText(),'View work list');
    assert.match(await page.locator('.autopilot-paused').first().textContent(),/Historical pause 1/);
    assert.equal(await page.locator('[data-pause-action=work]:visible').count(),1);
    await note.locator('[data-pause-action=work]').click();
    const card = page.locator('[data-work-state=review]');
    assert.ok(await card.evaluate(el=>el.open && el.querySelector('summary')===document.activeElement));
    assert.equal(await card.locator('.work-resume').count(),0);
    assert.match(await card.locator('.work-status').innerText(),/Review and accept/);
    assert.match(await card.innerText(),/Technical review provides evidence/);
    assert.equal(await card.locator('select:visible,textarea:visible').count(),0);
    await card.locator('.work-accept').click();
    const body = page.locator('.confirm-body');
    assert.match(await body.innerText(),/Latest evidence <img src=x> 0/);
    assert.match(await body.innerText(),/No model call/);
    await page.keyboard.press('Escape');
    assert.equal(actions.length,0);
    await card.locator('.work-accept').click();
    await confirm();
    const resume = card.locator('.work-resume');
    await card.locator(':scope > summary').click();
    await resume.waitFor();
    assert.equal(await resume.getAttribute('type'),'button');
    assert.equal(actions.length,1);
    assert.equal(actions[0].action,'work_update');
    assert.equal(actions[0].work_item_id,'first');
    assert.equal(actions[0].work_state,'completed');
    assert.equal('work_resume_digest' in actions[0],false);
    assert.equal(await card.locator('select:visible,textarea:visible').count(),0);
    const previous = await resume.elementHandle();
    await resume.click();
    token = 'fresh';
    await page.waitForFunction(el => !el.isConnected, previous);
    await confirm();
    await page.locator('.work-dialog [role=alert]').filter({hasText:'Work changed'}).waitFor();
    await resume.click();
    assert.equal(actions.length,1);
    for (const fact of ['last','Rev. 4','ref-1','Check 1','Latest evidence <img src=x> 1','@a','@b','Read-Only','credits','∞'])
      assert.ok((await page.locator('.confirm-dialog').innerText()).includes(fact),fact);
    assert.equal(await page.locator('.confirm-body img').count(),0);
    await page.keyboard.press('Escape');
    assert.equal(actions.length,1);
    await resume.click();
    await confirm();
    await card.waitFor({state:'detached'});
    assert.equal(actions.length,2);
    const {client_request_id, ...payload} = actions[1];
    assert.ok(client_request_id);
    assert.deepEqual(payload,{action:'work_update',room_id:'r',work_item_id:'last',work_revision:4,
      work_state:'completed',work_detail:'',work_resume_digest:'fresh'});
    """)


@pytest.mark.parametrize("group", [False, True, "team"], ids=["manual", "status-round", "team"])
def test_browser_last_review_round_trips_through_the_real_transport(tmp_path, monkeypatch, group):
    """A digest must survive MCP/HTTP redaction and reach the atomic admission guard unchanged."""
    import test_concile_ui_e2e as ui
    from concile.dispatch_models import SendRequest
    from concile.orchestrator import ConcileOrchestrator
    from replay.fake_provider import scripted_providers
    from replay.gates import ReplayGates
    from test_work_checks import _finish
    from test_work_coordination import DONE

    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    providers = scripted_providers(ReplayGates([]))
    for provider in providers.values():
        provider.default_text = DONE
    monkeypatch.setattr(ui, "ConcileOrchestrator", lambda event_log: ConcileOrchestrator(event_log=event_log, **providers))
    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        seats = [{"handle": "codex", "provider": "codex", "enabled": True,
                  "access_mode": "read-only", "model": "gpt-6.2-astra"}]
        if group == "team":
            seats.append({"handle": "pi", "provider": "pi", "enabled": True, "access_mode": "read-only"})
        room = log.create_room(title="Export", workspace_path=str(tmp_path / "workspace"), auto_mode="complete",
                               seat_configs=seats)
        rid = room["room_id"]
        job = log.put_work_item(rid, kind="job", target="codex", source="user", summary="Export film", origin="ui:1",
                                reference="v3", state="running")
        result = orch.send_message(SendRequest(room_id=rid, prompt="Inspect output", wait_seconds=15))
        assert result["autopilot"]["stop_reason"] == "work_pending"
        assert len(providers["codex"].calls) == 1
        if group == "team":
            cap = srv.session_manager.mint_capability()["capability"]
            _browser(r"""
            await page.goto(url);
            await page.locator('.autopilot-paused .work-team').click();
            const body=await page.locator('.confirm-dialog').innerText();
            for (const text of ['@codex','@pi','Export film','credits']) assert.ok(body.includes(text));
            await confirm();
            await page.waitForFunction(() => document.querySelectorAll('.autopilot-paused').length === 2);
            assert.equal(await page.locator('.work-team:visible').count(),1);
            """, url=base + "/#cap=" + cap, secret=cap)
            assert len(log.list_runs(rid)) == 2
            assert all(len(providers[s].calls) == 2 for s in ("pi", "codex"))
            assert log.get_work_item(rid, job["item_id"])["revision"] == 1
            return
        if group:
            report = dict(item_id=job["item_id"], revision=1, state="review", detail="Checked all frames")
            providers["codex"].script("reply", text="CONCILE_WORK " + json.dumps(report) + "\n" + DONE.splitlines()[-1])
        cap = srv.session_manager.mint_capability()["capability"]
        _browser(r"""
        await page.goto(url);
        const view = page.locator('[data-pause-action=work]');
        """ + (r"""
        await page.locator('.autopilot-paused .work-round').click();
        await confirm();
        await page.locator('.autopilot-paused').filter({hasText:'Review and accept × 1'}).waitFor();
        await view.click();
        """ if group else r"""
        await view.click();
        const card=page.locator('[data-work-state=running]');
        await card.locator('summary').click();
        await card.locator('[name=work_state]').selectOption('review');
        await card.locator('[name=work_detail]').fill('Checked all frames');
        await card.locator('[type=submit]').click();
        """) + r"""
        const next=page.locator('[data-work-state=review]');
        await next.waitFor();
        if (!await next.evaluate(el => el.open)) await next.locator(':scope > summary').click();
        await next.locator('.work-resume').click();
        const body=page.locator('.confirm-dialog');
        assert.match(await body.innerText(),/Checked all frames/);
        assert.match(await body.innerText(),/@codex/);
        await confirm();
        await page.locator('[data-work-state=completed]').waitFor({state:'attached'});
        """, url=base + "/#cap=" + cap, secret=cap)
        runs = log.list_runs(rid)
        expected = 3 if group else 2
        assert len(runs) == expected and all(_finish(orch, r["run_id"]) == "completed" for r in runs)
        marked = [e["kind"] for e in log.list_events(rid) if e["metadata"].get("work_review_round")]
        assert marked == (["question", "proposal"] if group else [])
        assert len(providers["codex"].calls) == expected
        assert "Checked all frames" in providers["codex"].calls[-1]["prompt"]
        assert log.get_work_item(rid, job["item_id"])["state"] == "completed"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        orch.close()
        log.close()


@pytest.mark.parametrize("action", ["work_review", "work_team"])
def test_browser_mixed_pause_and_deliberate_round(action):
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const now = Math.floor(Date.now()/1000);
    const room = {room_id:'r',title:'Test',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      auto_mode:'complete',auto_max_rounds:30,seat_configs:['a','b'].map(handle => ({handle,label:handle,provider:'codex',
        enabled:true,access_mode:handle==='a'?'full-access':'read-only',model:'test'}))};
    const events = [1,2].map(seq => ({seq,room_id:'r',author_seat:'user',kind:'system_note',
      content:'Pause '+seq,metadata:{autopilot:true,autopilot_event:'stop_andon',reason_code:'work_pending'}}));
    const actions = [];
    let state = 1;
    const team = 'ROUND_ACTION' === 'work_team';
    const selector = team ? '.work-team' : '.work-round';
    const snap = () => {
      const rows = ['review','running','waiting','draft'].map((status,i) => ({
        room_id:'r',item_id:'item'+i,kind:i===3?'request':'job',state:status,source:'user',target:i===2?'b':'a',
        created_at:now-5000,updated_at:now-3600,revision:i+1,reference:'ref-'+i,summary:'Export '+i,detail:'Latest '+i+' Evidence'.repeat(190),
        due_at:i===2 ? now+3 : now-120,allowed_next:i===0?['completed']:['cancelled'],
        ...(i===3?{draft_seen_seq:27}:i===1?{check_status:'completed'}:{})}));
      const review = {digest:(state===1?'a':'b').repeat(64),pause_seq:2,items:['item1','item2'],targets:['a','b']};
      return {room,rooms:[room],events,runs:[],locale:'en',work_items:rows,work_open:3,
        effective_seat_policies:{a:{effective_access_mode:'read-only',blocked:false,enforceable:true},
          b:{effective_access_mode:'full-access',blocked:false,enforceable:true}},
        work_blockers:{job:3,review:1,observing:2,running:1,waiting:1}, state_version:String(state),
        ...(state===3?{}:{work_review:review,work_team:{...review,digest:(state===1?'c':'d').repeat(64),
          items:['item0','item1','item2']}})};
    };
    await page.route('**/*', async route => {
      const req=route.request();
      if(req.resourceType()==='document')return route.fulfill({contentType:'text/html',body:html});
      if(!req.url().endsWith('/api/tool'))return route.abort();
      const {name,arguments:args}=req.postDataJSON();
      if(name==='concile_app_dispatch'){
        actions.push(args);
        state=3;
        events.push({room_id:'r',seq:3,author_seat:'user',kind:'question',target_seats:['a','b'],
          metadata:team?{work_team:true}:{work_review_round:true,work_pause_seq:2},content:'Continue'});
      }
      await route.fulfill({json:{structuredContent:name==='concile_app_catalog'?{providers:{},workspaces:[]}:snap()}});
    });
    await page.goto(url);
    const pause=page.locator('.autopilot-paused').last();
    await pause.waitFor();
    assert.match(await pause.innerText(),/Review and accept × 1.*Running × 1.*Waiting × 1/);
    assert.equal(await page.locator('.autopilot-paused .work-round:visible').count(),1);
    assert.ok(await pause.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    assert.equal(await page.locator('.autopilot-paused .work-team:visible').count(),1);
    await pause.locator(selector).click();
    const approval=page.locator('.confirm-dialog');
    const scope=approval.locator('.confirm-scope');
    assert.match(await scope.innerText(),/@a.*Read-Only/);
    assert.match(await scope.innerText(),/@b.*Full Access/);
    if(team) assert.match(await scope.innerText(),/30/);
    else assert.doesNotMatch(await scope.innerText(),/30/);
    assert.ok(await approval.locator('.confirm-body').evaluate(el=>el.scrollHeight>el.clientHeight));
    for(const text of ['@a','@b','2','Full Access','Read-Only','Export 1','ref-2','Latest 2','credits','Autopilot'])
      assert.ok((await approval.innerText()).includes(text),text);
    if (team) {
      assert.match(await approval.innerText(),/Export 0/);
      assert.match(await approval.innerText(),/independent/i);
      assert.match(await approval.innerText(),/no jobs are accepted/i);
    } else assert.doesNotMatch(await approval.innerText(),/Export 0/);
    await page.keyboard.press('Escape');
    assert.equal(actions.length,0);
    await pause.locator('[data-pause-action=work]').click();
    const dlg=page.locator('.work-dialog');
    const held=dlg.locator('[data-work-state=draft]');
    assert.equal(await held.isVisible(),false);
    assert.ok(await dlg.locator('.work-team').evaluate(el=>el===document.activeElement));
    assert.equal(await held.locator('option[value=pending]').count(),0);
    assert.doesNotMatch(await dlg.locator('[data-work-state=review] .work-time').innerText(),/Overdue/);
    assert.match(await dlg.locator('[data-work-state=running]').innerText(),/Check · Completed/);
    await dlg.locator('[data-work-state=waiting] .work-time').filter({hasText:'Overdue'}).waitFor();
    assert.match(await pause.innerText(),/Overdue.*1/);
    await dlg.locator(selector).click();
    state=2;
    await page.waitForFunction(()=>document.querySelector('.work-dialog .work-round').dataset.version==='b'.repeat(64));
    await confirm();
    await dlg.locator('[role=alert]').filter({hasText:'Work changed'}).waitFor();
    assert.equal(actions.length,0);
    await dlg.locator(selector).click();
    await confirm();
    await pause.locator(selector).waitFor({state:'hidden'});
    await dlg.locator('[role=status]').filter({hasText:team?'Team resumed':'Status requested'}).waitFor();
    assert.equal(await dlg.locator('[role=alert]:visible').count(),0);
    assert.equal(actions.length,1);
    const {client_request_id, ...payload}=actions[0];
    assert.ok(client_request_id);
    assert.deepEqual(payload,team ? {action:'work_team',room_id:'r',work_team_digest:'d'.repeat(64)}
                                  : {action:'work_review',room_id:'r',work_review_digest:'b'.repeat(64)});
    assert.equal(await page.locator('.work-round:visible').count(),0);
    assert.equal(await pause.locator('[data-pause-action=work]:visible').count(),team?0:1);
    """.replace("ROUND_ACTION", action))


def test_browser_saved_drafts_only_offer_send_or_discard_and_ignore_delivered_in_count():
    _browser(r"""
    const html=fs.readFileSync(file,'utf8');
    const room={room_id:'r',title:'Drafts',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      seat_configs:[{handle:'a',label:'a',provider:'claude',enabled:true,access_mode:'read-only',model:'test'}]};
    const actions=[];
    const snap=()=>({room,rooms:[room],runs:[],events:[],locale:'en',state_version:String(actions.length),
      work_items:['first','second','delivered'].map(id=>({
        room_id:'r',item_id:id,kind:'request',source:'user',target:'a',summary:id,revision:actions.some(a=>a.work_item_id===id)?2:1,
        created_at:1,updated_at:1,state:actions.find(a=>a.work_item_id===id)?.work_state||'draft',
        allowed_next:['pending','cancelled','failed'],...(id==='delivered'?{draft_seen_seq:29}:{})}))});
    await page.route('**/*', async route=>{
      const req=route.request();
      if(req.resourceType()==='document')return route.fulfill({contentType:'text/html',body:html});
      if(!req.url().endsWith('/api/tool'))return route.abort();
      const {name,arguments:args}=req.postDataJSON();
      if(name==='concile_app_dispatch')actions.push(args);
      await route.fulfill({json:{structuredContent:name==='concile_app_catalog'?{providers:{},workspaces:[]}:snap()}});
    });
    await open();
    assert.match(await page.locator('#concile-work-btn').textContent(),/2/);
    assert.equal(await page.locator('.work-list [data-work-state=draft]').count(),2);
    assert.equal(await page.locator('.work-archive [data-work-id=delivered] button').count(),0);
    for (const [id,label] of [['first','Send next turn'],['second','Discard draft']]) {
      const card=page.locator('[data-work-id='+id+']');
      await card.locator('summary').click();
      assert.deepEqual(await card.locator('button').allTextContents(),['Send next turn','Discard draft']);
      assert.equal(await card.locator('select,textarea').count(),0);
      await card.getByRole('button',{name:label}).click();
      await confirm();
      await page.waitForFunction(id=>document.querySelector('[data-work-id='+id+']').dataset.workState!=='draft',id);
    }
    assert.deepEqual(actions.map(a=>[a.work_item_id,a.work_state]),[['first','pending'],['second','cancelled']]);
    """)


def test_browser_work_policy_drift_blocks_dispatch_and_keeps_unsubmitted_evidence():
    _browser(r"""
    const html=fs.readFileSync(file,'utf8');
    const room={room_id:'r',title:'Drift',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      seat_configs:[{handle:'a',label:'a',provider:'claude',enabled:true,access_mode:'read-only',model:'test'}]};
    let revision=1;
    const actions=[];
    const snap=()=>({room,rooms:[room],runs:[],events:[],locale:'en',state_version:String(revision),
      effective_seat_policies:{a:{effective_access_mode:revision===1?'read-only':'unavailable',
        blocked:revision!==1,enforceable:revision===1,reason:revision===1?'':'Policy unavailable'}},
      work_review:{items:['job'],pause_seq:1,targets:['a'],digest:'f'.repeat(64)},
      work_items:[{room_id:'r',item_id:'job',kind:'job',source:'user',target:'a',summary:'Render',revision,
        created_at:1,updated_at:1,state:'running',allowed_next:['running','review']}]});
    await page.route('**/*', async route=>{
      const req=route.request();
      if(req.resourceType()==='document')return route.fulfill({contentType:'text/html',body:html});
      if(!req.url().endsWith('/api/tool'))return route.abort();
      const {name,arguments:args}=req.postDataJSON();
      if(name==='concile_app_dispatch')actions.push(args);
      await route.fulfill({json:{structuredContent:name==='concile_app_catalog'?{providers:{},workspaces:[]}:snap()}});
    });
    await open();
    const card=page.locator('.work-item');
    await card.locator('summary').click();
    await card.locator('[name=work_state]').selectOption('running');
    const evidence='Version 1 '.repeat(240)+'checksum';
    await card.locator('textarea').fill(evidence);
    const start=page.locator('.work-round');
    await start.click();
    revision=2;
    await page.locator('[data-revision="2"]').waitFor({state:'attached'});
    await confirm();
    await page.locator('[role=alert]').filter({hasText:'Policy unavailable'}).waitFor();
    assert.equal(await page.locator('.work-draft p').textContent(),evidence);
    assert.equal(await card.locator('textarea').inputValue(),'');
    await start.click();
    assert.equal(await page.locator('.confirm-dialog').count(),0);
    assert.equal(actions.length,0);
    """)
