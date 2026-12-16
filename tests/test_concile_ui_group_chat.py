"""Exercise the shipped group chat UI without user rooms or CLI calls."""

from test_concile_ui_work import _browser


def test_browser_group_preview_limit_switch_and_literal_evidence():
    _browser(r"""
    const html = fs.readFileSync(file,'utf8');
    const room = {room_id:'r',title:'Chat',layout:'stream',workspace_path:'',default_access_mode:'read-only',
      auto_mode:'group',auto_max_rounds:0,seat_configs:['alpha','beta','disabled'].map(handle =>
        ({handle, label:handle, provider:'claude',enabled:handle!=='disabled',access_mode:'read-only', model:'test'}))};
    const actions = [];
    const events = [
      {seq:1,kind:'proposal',author_seat:'alpha',content:'Example\n[CONCILE_STATUS status=done]',
        metadata:{auto_mode:'group'}},
      {seq:2,kind:'system_note',author_seat:'system',content:'Fallback',display_content:'Reached limit',
        metadata:{auto_mode:'group',reason_code:'max_rounds',resumable:false}},
    ].map(e => ({...e,room_id:'r',event_id:String(e.seq),created_at:1,target_seats:[]}));
    const active = [{run_id:'busy',status:'running',seat_states:{
      alpha:{status:'streaming',provider:'claude',auto_mode:'group'}}}];
    let release;
    const hold = new Promise(resolve => { release = resolve; });
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      if (name === 'concile_app_catalog') return route.fulfill({json:{structuredContent:{providers:{},workspaces:[]}}});
      if (name === 'concile_app_dispatch') {
        actions.push(args);
        if (args.action==='update_room') {
          await hold;
          if (args.auto_mode) room.auto_mode=args.auto_mode;
          if (args.serial_writers != null) room.serial_writers=args.serial_writers;
        }
      }
      return route.fulfill({json:{structuredContent:{room,rooms:[room],events,runs:[],locale:'en',active_runs:active}}});
    });
    await page.goto(url);
    const mode = page.locator('.auto-quick-sel');
    const box = page.locator('#concile-composer');
    const preview = page.locator('.route-preview');
    assert.equal(await mode.inputValue(), 'group');
    assert.equal(await mode.locator('option:checked').textContent(), 'Group chat');
    assert.deepEqual(await mode.locator('option').evaluateAll(os=>os.map(o=>o.value)), ['group','off','complete']);
    assert.match(await mode.locator('option[value=complete]').textContent(), /Until Done/);
    assert.match(await preview.textContent(), /∞.*cost/);
    assert.equal(await box.getAttribute('aria-describedby'), await preview.getAttribute('id'));
    assert.ok(await preview.getAttribute('id'));
    assert.match(await page.locator('.msg-card .md-root').first().textContent(), /CONCILE_STATUS/);
    assert.match(await page.locator('.sys-note').textContent(), /Reached limit/);
    assert.equal(await page.locator('.autopilot-pause-btn:visible').count(), 0);
    for (const [text, names] of [
      ['See @beta', ['alpha','beta']], ['@alpha: Check @beta', ['alpha']],
      ['@beta, @alpha Check', ['beta','alpha']], ['@all Check', ['alpha','beta']],
      ['@alpha', []], ['@all @alpha Check', []], ['@unknown Check', []], ['@disabled Check', []], ['@alpha @missing Check', []],
      ['@beta /btw Check @alpha', ['beta']],
    ]) {
      await box.fill(text);
      const content = await preview.textContent();
      assert.deepEqual(content.match(/@(alpha|beta|disabled)\b/g) || [], names.map(s => '@'+s), content);
      if (!names.length) assert.ok(content.includes('⚠'));
    }
    await box.fill('@beta Next task');
    assert.match(await preview.textContent(), /join the room queue/);
    await box.fill('For both');
    assert.match(await preview.textContent(), /join the room queue/);
    if (!(await page.locator('.seat-cfg-card').count())) await page.locator('.header-right .btn').click();
    assert.equal(await page.locator('.room-runtime-bar .seg').count(), 2);
    assert.match(await preview.textContent(), /Parallel/);
    assert.equal(await page.getByRole('button', {name:/Parallel/, pressed:true}).count(), 1);
    const cap = page.locator('.mention-bar .rounds-quick-sel');
    assert.equal(await cap.inputValue(), '0');
    assert.match(await cap.locator('option:checked').textContent(), /∞/);
    assert.deepEqual(await cap.locator('option').evaluateAll(os=>os.map(o=>o.value)), ['0','1','3','6','12','30','60','120']);
    assert.equal(await page.locator('.room-runtime-bar select').count(), 0);
    await page.getByRole('button', {name:'Serial',exact:true}).click();
    await preview.filter({hasText:'Serial'}).waitFor();
    await mode.selectOption('off');
    await box.fill('Manual @beta');
    await box.press('Enter');
    await page.waitForSelector('.composer-actions button:disabled');
    assert.deepEqual(actions.map(a=>a.action), ['update_room']);
    const sent = page.waitForResponse(r => r.url().endsWith('/api/tool') &&
      r.request().postDataJSON().arguments?.action === 'send');
    release();
    await sent;
    await page.waitForSelector('.composer-actions button:enabled');
    await page.waitForFunction(() => document.querySelector('.auto-quick-sel')?.value==='off');
    assert.deepEqual(actions.map(a=>a.action), ['update_room','update_room','send']);
    assert.equal(actions[0].serial_writers, true);
    assert.equal(actions[2].prompt, 'Manual @beta');
    assert.equal(actions[2].expected_auto_mode, 'off');
    assert.equal(await cap.count(), 0);
    await box.fill('Manual @beta');
    assert.doesNotMatch(await preview.textContent(), /@alpha/);
    """)


def test_browser_group_routes_across_agents_then_recovers_from_bad_input(tmp_path, monkeypatch):
    """A real room, two scripted agents, one user send and a reload. No hidden continuation."""
    import test_concile_ui_e2e as ui
    from concile.orchestrator import ConcileOrchestrator
    from replay.fake_provider import scripted_providers
    from replay.gates import ReplayGates

    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    providers = scripted_providers(ReplayGates([]))
    providers["codex"].script(text="@pi Verify FR-17/A")
    providers["pi"].script(text="@user Verified FR-17/A")
    providers["codex"].script(text="@missing Please check")
    monkeypatch.setattr(ui, "ConcileOrchestrator", lambda event_log: ConcileOrchestrator(event_log=event_log, **providers))
    srv, orch, log, httpd, thread, base = ui._start_isolated_http_server(tmp_path, monkeypatch)
    try:
        room = log.create_room(
            title="Group", auto_mode="group", auto_max_rounds=0, workspace_path=str(tmp_path / "workspace"), default_access_mode="read-only",
            seat_configs=[dict(handle=h, provider=h, enabled=True, access_mode="read-only") for h in ("codex", "pi")])
        cap = srv.session_manager.mint_capability()["capability"]
        _browser(r"""
        await page.goto(url);
        const mode = page.locator('.auto-quick-sel');
        const box = page.locator('#concile-composer');
        const replies = page.locator('.history-zone .msg-card .md-root');
        assert.equal(await mode.inputValue(), 'group');
        const preview = page.locator('.route-preview');
        if (!(await page.locator('.seat-cfg-card').count())) await page.locator('.header-right .btn').click();
        await page.getByRole('button', {name:'Serial',exact:true}).click();
        await preview.filter({hasText:'Serial'}).waitFor();
        // Simulate a second client changing the cap after this window's last preview.
        async function stale(route) {
          const body = route.request().postDataJSON();
          if (body.arguments?.prompt === 'Stale limit') {
            body.arguments.expected_auto_max_rounds = 3;
            return route.continue({postData:JSON.stringify(body)});
          }
          await route.continue();
        }
        await page.route('**/api/tool', stale);
        await box.fill('Stale limit');
        await box.press('Enter');
        await page.locator('.banner.error').filter({hasText:'round limit'}).waitFor();
        assert.equal(await box.inputValue(), 'Stale limit');
        await page.unroute('**/api/tool', stale);
        await box.fill('@unknown Wrong recipient');
        await box.press('Enter');
        await page.locator('.banner.error').waitFor();
        assert.equal(await box.inputValue(), '@unknown Wrong recipient');
        const submitted = page.waitForRequest(r => r.url().endsWith('/api/tool') &&
          r.postDataJSON()?.arguments?.prompt === '@codex Check the reference with @pi');
        await box.fill('@codex Check the reference with @pi');
        await box.press('Enter');
        await replies.filter({hasText:'@user Verified FR-17/A'}).waitFor();
        assert.equal((await submitted).postDataJSON().arguments.expected_auto_max_rounds, 0);
        assert.equal((await submitted).postDataJSON().arguments.expected_serial_writers, true);
        assert.deepEqual(await replies.allInnerTexts(), ['@pi Verify FR-17/A','@user Verified FR-17/A']);
        await page.reload();
        await replies.filter({hasText:'@user Verified FR-17/A'}).waitFor();
        assert.equal(await mode.inputValue(), 'group');
        assert.match(await preview.innerText(), /Serial/);
        await box.fill('@codex Check');
        assert.doesNotMatch(await preview.innerText(), /Serial|Parallel/);
        assert.equal(await page.locator('.autopilot-paused').count(), 0);
        await box.fill('@codex Ask for a review');
        await box.press('Enter');
        await page.locator('.sys-note.group-notice').filter({hasText:'No handoff'}).waitFor();
        assert.equal(await replies.count(), 3);
        assert.equal(await page.locator('.autopilot-pause-btn').count(), 0);
        await page.setViewportSize({width:1320,height:840});
        const saved=page.waitForResponse(r => r.url().endsWith('/api/tool') && r.request().postDataJSON().arguments?.auto_mode==='off');
        await mode.selectOption('off');
        await saved;
        await page.reload();
        assert.equal(await mode.inputValue(), 'off');
        await page.getByTitle('New Concile chat').click();
        await page.waitForFunction(() => document.querySelector('.auto-quick-sel')?.value === 'complete');
        assert.match(await page.locator('.route-preview').innerText(), /paid follow-ups/);
        assert.equal(await page.locator('#concile-work-btn, #concile-work-archive').count(), 0);
        // The next-run control is accessible while settings are closed.
        assert.equal(await page.locator('.room-runtime-bar').count(), 0);
        const rounds = page.locator('.mention-bar .rounds-quick-sel');
        assert.equal(await rounds.inputValue(), '0');
        await mode.selectOption('group');
        await page.waitForFunction(() => document.querySelector('.route-preview')?.textContent.includes('Round limit ∞'));
        for (const value of [3, 0]) {
          const written = page.waitForResponse(r => r.url().endsWith('/api/tool') &&
            r.request().postDataJSON().arguments?.auto_max_rounds === value);
          await rounds.selectOption(String(value));
          assert.ok((await written).ok());
          await page.waitForFunction(v => document.querySelector('.route-preview')?.textContent.includes('Round limit ' + v), value || '∞');
          await page.reload();
          assert.equal(await mode.inputValue(), 'group');
          assert.equal(await rounds.inputValue(), String(value));
        }
        for (const [locale,label] of [['de','Gruppenchat'],['zh-TW','群組對話']]) {
          await page.locator('.lang-select').selectOption(locale);
          await page.waitForFunction(l => document.querySelector('.auto-quick-sel option:checked')?.textContent === l,label);
        }
        """, url=base + "/#cap=" + cap, secret=cap)
        assert log.get_room(room["room_id"])["auto_mode"] == "off"
        assert len(providers["codex"].calls) == 2
        assert len(providers["pi"].calls) == 1
        assert [e["author_seat"] for e in log.list_events(room["room_id"]) if e["kind"] == "proposal"] == [
            "codex", "pi", "codex"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()


def test_old_work_pause_is_history_even_after_returning_to_auto():
    _browser(r"""
    const room = {room_id:'r', title:'Chat', layout:'stream', workspace_path:'',default_access_mode:'read-only',
      auto_mode:'complete', auto_max_rounds:0, seat_configs:[{handle:'a', label:'a', provider:'claude',
        enabled:true, access_mode:'read-only', model:'test'}]};
    const events = [{seq:1,room_id:'r',kind:'system_note',author_seat:'user',content:'Prior work pause',
      metadata:{autopilot:true,auto_mode:'complete',autopilot_event:'stop_andon',reason_code:'work_pending'}}];
    const actions = [];
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:fs.readFileSync(file,'utf8')});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      if (name==='concile_app_catalog') return route.fulfill({json:{structuredContent:{providers:{},workspaces:[]}}});
      if (name==='concile_app_dispatch') {
        actions.push(args.action);
        room.auto_mode=args.auto_mode;
      }
      return route.fulfill({json:{structuredContent:{room,rooms:[room],events,runs:[],locale:'en',
        work_blockers:{job:1,waiting:1,observing:1,request:2,decision:1},work_open:5,state_version:room.auto_mode}}});
    });
    await page.goto(url);
    const preview=page.locator('.route-preview');
    const note=page.locator('.sys-note');
    const mode=page.locator('.auto-quick-sel');
    await note.waitFor();
    assert.match(await preview.textContent(), /paid follow-ups/);
    assert.doesNotMatch(await preview.textContent(), /open items/i);
    assert.equal(await page.locator('.autopilot-paused,#concile-work-btn').count(), 0);
    assert.equal(await note.locator('button').count(), 0);
    await note.locator('summary').click();
    assert.match(await note.innerText(), /Prior work pause/);
    await mode.selectOption('group');
    await page.waitForFunction(()=>document.querySelector('.route-preview')?.textContent.includes('Round limit'));
    assert.doesNotMatch(await preview.textContent(), /Autopilot/);
    await mode.selectOption('complete');
    await page.waitForFunction(()=>document.querySelector('.route-preview')?.textContent.includes('paid follow-ups'));
    assert.equal(await page.locator('.autopilot-paused,#concile-work-btn').count(), 0);
    assert.equal(await note.locator('button').count(), 0);
    assert.deepEqual(actions, ['update_room','update_room']);
    """)
