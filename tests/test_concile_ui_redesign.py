"""Real bundled UI with deterministic snapshots, no provider calls."""

from test_concile_ui_work import _browser


def test_themes_navigation_and_turn_identity():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const seats = ['alpha', 'beta', 'dormant'].map((handle, i) => ({
      handle, provider: 'codex', model: 'example', effort: 'medium',
      enabled: i !== 2, access_mode: 'read-only'
    }));
    const room = {room_id:'r', layout:'stream', title:'Test', workspace_path:'Example',
      seat_configs:seats, auto_mode:'group', auto_max_rounds:6, default_access_mode:'full-access'};
    const events = Array.from({length:30}, (_, i) => ({
      room_id:'r', seq:i+1, event_id:String(i), kind:'question', author_seat:'user',
      content:'Question ' + i, created_at:1700000000+i, target_seats:[], metadata:{}
    }));
    const active = {status:'running',run_id:'a',seat_states:{
      alpha:{...seats[0],status:'streaming',partial_text:'Reviewing',turn_id:'one'},
      beta:{...seats[1],status:'queued',queued_note_mode:'both'}
    }};
    const actions = [];
    await page.route('**/*', route => {
      const req = route.request();
      if (req.resourceType() === 'document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:a} = req.postDataJSON();
      if (a.action) actions.push(a);
      if (a.layout) room.layout = a.layout;
      return route.fulfill({json:{structuredContent:name==='concile_app_catalog'
        ? {providers:{},workspaces:['Example']}
        : {room,rooms:[room],events,runs:[],active_runs:[active],locale:'en'}}});
    });
    await page.emulateMedia({colorScheme:'dark'});
    await page.goto(url);
    const theme = page.locator('.theme-select');
    const box = page.locator('#concile-composer');
    const bg = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    const dark = 'rgb(20, 20, 24)', light = 'rgb(255, 252, 247)';
    assert.equal(await theme.inputValue(), 'system');
    assert.equal(await bg(), dark);
    await theme.selectOption('light');
    assert.equal(await bg(), light);
    await page.reload();
    assert.equal(await theme.inputValue(), 'light');
    assert.equal(await bg(), light);
    await page.emulateMedia({colorScheme:'light'});
    await theme.selectOption('dark');
    assert.equal(await bg(), dark);
    await theme.selectOption('system');
    assert.equal(await bg(), light);
    await page.emulateMedia({colorScheme:'dark'});
    assert.equal(await bg(), dark);
    const panel = page.locator('#concile-providers');
    const rail = page.locator('#activity');
    assert.equal(await rail.isVisible(), false);
    await page.setViewportSize({width:1400,height:850});
    await rail.waitFor();
    await page.locator('.rail-toggle').click();
    assert.equal(await rail.isVisible(), false);
    await page.locator('.rail-toggle').click();
    await box.fill('Preserve me');
    const canvas = page.locator('.canvas');
    await canvas.hover();
    await page.mouse.wheel(0,-1200);
    await page.waitForFunction(() => {
      const el=document.querySelector('.canvas');
      return el.scrollHeight-el.scrollTop-el.clientHeight>500;
    });
    // Off-screen messages use estimated heights. Compare the visible anchor after layout settles.
    const anchor = () => canvas.evaluate(async el => {
      for (let i=0;i<5;i++) await new Promise(requestAnimationFrame);
      const y = el.getBoundingClientRect().top;
      const item = [...el.querySelectorAll('.user-msg')].find(node=>node.getBoundingClientRect().top>=y);
      return [item.querySelector('.md-root').textContent,Math.round(item.getBoundingClientRect().top-y)];
    });
    const top=await anchor();
    await panel.click();
    const markSelector='.seat-cfg-card.prov-codex .provider-mark';
    const mark=page.locator(markSelector).first();
    await mark.waitFor({state:'attached'});
    // Opening the panel fetches the catalog and replaces the cards. Read the current
    // element's computed style synchronously before awaiting image decoding.
    await page.evaluate(async selector=>{
      const img=new Image();
      img.src=getComputedStyle(document.querySelector(selector)).backgroundImage.slice(5,-2);
      await img.decode();
      if (img.naturalWidth!==308 || img.naturalHeight!==44) throw new Error('Invalid provider strip');
    },markSelector);
    assert.equal(await mark.locator('..').getAttribute('aria-hidden'),'true');
    assert.equal(await page.locator('.seat-cfg-card.prov-codex img').count(),0);
    assert.equal(await box.isVisible(), false);
    await page.locator('#bulk-access button').last().click();
    assert.match(await page.locator('.confirm-scope').innerText(), /@dormant/);
    await page.keyboard.press('Escape');
    await page.locator('dialog').waitFor({state:'detached'});
    assert.ok(!actions.some(a=>a.action==='set_access_all'));
    await panel.click();
    assert.equal(await box.inputValue(), 'Preserve me');
    assert.deepEqual(await anchor(),top);
    await page.locator('.header-right .seg button').last().click();
    await page.locator('.live-zone.split').waitFor();
    assert.equal(await box.inputValue(), 'Preserve me');
    await page.locator('.header-right .seg button').first().click();
    await page.locator('.live-zone:not(.split)').waitFor();
    const input=page.locator('.msg-card:not(.queued) .steer-row input');
    assert.equal(await input.isVisible(),false);
    await page.locator('.steer-toggle:visible').click();
    await input.fill('Check totals');
    const sent=page.waitForResponse(r=>r.url().endsWith('/api/tool') && r.request().postDataJSON().arguments.action==='steer_seat');
    await input.press('Enter');
    await sent;
    const hint=actions.find(a=>a.action==='steer_seat');
    assert.equal(hint.expected_turn_id, 'one');
    assert.equal(hint.seat_handle,'alpha');
    assert.equal(hint.run_id,'a');
    assert.equal(await page.locator('.queued .steer-row input').isVisible(),true);
    assert.equal(await box.inputValue(), 'Preserve me');
    """)


def test_antigravity_steer_readiness_and_delayed_failure_preserves_drafts():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const seat = {handle:'neon', provider:'antigravity', instance:'custom-agy', enabled:true, model:'example'};
    const room = {room_id:'r', layout:'stream', title:'Test', workspace_path:'', seat_configs:[seat]};
    const state = {provider:seat.provider, status:'queued', queued_note_mode:'both'};
    const active = {status:'running', run_id:'a', seat_states:{neon:state}};
    const catalog = {providers:{}, slashCommands:[{name:'steer',seat_capabilities:{neon:{available:true}}}]};
    const actions = [];
    let rejectSteer;
    await page.route('**/*', route => {
      const req = route.request();
      if (req.resourceType() === 'document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:a} = req.postDataJSON();
      if (a.action) actions.push(a);
      if (a.action === 'steer_seat') {
        rejectSteer = () => route.fulfill({json:{isError:true,structuredContent:{error:'Turn expired'}}});
        return;
      }
      return route.fulfill({json:{structuredContent:name==='concile_app_catalog' ? catalog
        : {room,rooms:[room],events:[],runs:[],active_runs:[active],locale:'en'}}});
    });
    await page.goto(url);
    const input = page.locator('.steer-row input');
    const toggle = page.locator('.steer-toggle');
    const box = page.locator('#concile-composer');
    const advance = async (activity, patch) => {
      Object.assign(state,patch,{activity});
      await page.locator('.live-zone .activity-line').filter({hasText:activity}).waitFor();
    };
    await input.fill('queued note');
    await advance('Starting', {status:'running',queued_note_mode:''});
    assert.equal(await box.inputValue(),'@neon queued note');
    assert.equal(await toggle.isVisible(),false);
    await advance('Bound', {transport:'agy_acp_stdio',thread_id:'sid'});
    assert.equal(await toggle.isVisible(),false);
    await advance('Fallback', {status:'streaming',transport:'agy_stream_json'});
    assert.equal(await toggle.isVisible(),false);
    await box.fill('@neon new request');
    assert.match(await page.locator('#route').innerText(),/if possible/);
    await advance('Sidecar', {transport:'agy_acp_stdio',thread_id:''});
    assert.equal(await toggle.isVisible(),false);
    await advance('Ready', {thread_id:'sid'});
    await toggle.click();
    assert.equal(await page.locator('.composer-actions .btn-primary').innerText(),'Steer');
    await box.fill('Original  ');
    const send = async text => {
      await input.fill(text);
      const request = page.waitForRequest(r => r.url().endsWith('/api/tool')
        && r.postDataJSON().arguments.prompt === text);
      await input.press('Enter');
      await request;
    };
    const recovered = value => page.waitForFunction(v => document.querySelector('#concile-composer').value === v, value);
    await send('first');
    await input.fill('second');
    await rejectSteer();
    await recovered('Original  \n@neon first');
    assert.equal(await input.inputValue(),'second');
    await send('second');
    await toggle.click();
    assert.equal(await input.isVisible(),false);
    await rejectSteer();
    await recovered('Original  \n@neon first\n@neon second');
    assert.equal(await input.inputValue(),'');
    assert.deepEqual(actions.map(a=>[a.action,a.run_id,a.seat_handle,a.prompt]),
      [['steer_seat','a','neon','first'],['steer_seat','a','neon','second']]);

    // The standalone ACP driver uses a different transport tag for an AGY-flavor instance.
    Object.assign(seat,{provider:'acp',instance:'custom-acp'});
    Object.assign(state,{provider:'acp',status:'running',transport:'acp_stdio:agy_acp'});
    await page.reload();
    await advance('Connecting', {});
    assert.equal(await toggle.isVisible(),false);
    await advance('Receiving', {status:'streaming'});
    await toggle.waitFor();
    """)


def test_embedded_host_theme_updates_with_storage_disabled():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const host = `<!doctype html><body>
      <script>
      const room={room_id:'r',layout:'stream',title:'Test',workspace_path:'',seat_configs:[]};
      window.addEventListener('message', ({data:m,source}) => {
        if (!m || m.id===undefined) return;
        const result = m.method==='ui/initialize' ? {
          protocolVersion:'2026-01-26',hostInfo:{name:'Test', version:'1'},hostCapabilities:{serverTools:{}},
          hostContext:{theme:'dark',locale:'en',styles:{variables:{
            '--color-background-primary':'#171819','--color-background-info':'#192430',
            '--color-text-inverse':'#0d1117'
          }}}
        } : {structuredContent:m.params?.name==='concile_app_catalog' ? {providers:{},workspaces:[]} :
          {room,rooms:[room],events:[],runs:[],active_runs:[]}};
        source.postMessage({jsonrpc:'2.0',id:m.id,result},'*');
      });
      </script>
      <iframe sandbox="allow-scripts" src="/app" width="370" height="740"></iframe>`;
    await page.route('**/*', r=>r.fulfill({contentType:'text/html',body:r.request().url()===url?host:html}));
    await page.emulateMedia({colorScheme:'light'});
    await page.goto(url);
    const frame=page.frameLocator('iframe');
    const theme=frame.locator('.theme-select');
    const bg=()=>frame.locator('body').evaluate(el=>getComputedStyle(el).backgroundColor);
    const notify=async (theme,color)=>page.evaluate(([theme,color])=>{
      document.querySelector('iframe').contentWindow.postMessage({
        jsonrpc:'2.0',method:'ui/notifications/host-context-changed',
        params:{theme,styles:{variables:{'--color-background-primary':color}}}
      },'*');
    },[theme,color]);
    assert.equal(await theme.inputValue(),'system');
    assert.equal(await bg(),'rgb(20, 20, 24)');
    await frame.locator('#concile-providers').click();
    assert.equal(await frame.locator('.design-picker button').count(),2);
    await frame.locator('[data-ifocus="design-metal"]').click();
    await frame.locator('body[data-design=metal]').waitFor();
    await frame.locator('[data-ifocus="design-matte"]').click();
    await frame.locator('#concile-providers').click();
    assert.equal(await bg(),'rgb(20, 20, 24)');
    const send=frame.locator('.composer-actions .btn-primary');
    const actionColors=()=>send.evaluate(el=>{
      const style=getComputedStyle(el);
      return [style.backgroundColor,style.color];
    });
    assert.deepEqual(await actionColors(),['rgb(228, 188, 114)','rgb(38, 26, 14)']);
    await send.evaluate(el=>{el.disabled=true});
    assert.deepEqual(await actionColors(),['rgb(201, 185, 149)','rgb(81, 66, 57)']);
    assert.equal(await send.evaluate(el=>getComputedStyle(el).opacity),'1');
    await send.evaluate(el=>{el.disabled=false});
    await theme.selectOption('light');
    assert.deepEqual(await actionColors(),['rgb(228, 188, 114)','rgb(38, 26, 14)']);
    assert.equal(await bg(),'rgb(255, 252, 247)');
    await notify('dark','#202122');
    await theme.selectOption('system');
    assert.equal(await bg(),'rgb(20, 20, 24)');
    await theme.selectOption('dark');
    await notify('light','#f7f7f7');
    assert.equal(await bg(),'rgb(20, 20, 24)');
    await theme.selectOption('system');
    assert.equal(await bg(),'rgb(255, 252, 247)');
    """)


def test_desktop_panel_keeps_room_and_composer_visible_when_host_context_changes():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const host = `<!doctype html><body>
      <script>
      const paths = ['/first/gh/demo','/second/gh/demo'];
      window.calls = [];
      window.notify = (kind,params) => document.querySelector('iframe').contentWindow.postMessage({
        jsonrpc:'2.0',method:'ui/notifications/'+kind,params
      },'*');
      window.addEventListener('message', ({data:m,source}) => {
        if (!m || m.id===undefined) return;
        const reply = result => source.postMessage({jsonrpc:'2.0',id:m.id,result},'*');
        if (m.method==='ui/initialize') {
          window.modes = m.params.appCapabilities.availableDisplayModes;
          return reply({protocolVersion:m.params.protocolVersion,hostCapabilities:{serverTools:{}},
            hostContext:{displayMode:'fullscreen',containerDimensions:{maxHeight:900}}});
        }
        window.calls.push(m.params.name);
        if (m.params.name==='concile_app_state') {
          const id=m.params.arguments.room_id || 'initial';
          const room={room_id:id,title:id,layout:'stream',seat_configs:[],
            workspace_path:paths[id==='chosen'?1:0]};
          return reply({structuredContent:{room,rooms:[room],events:[],runs:[],active_runs:[]}});
        }
        reply({structuredContent:{providers:{},workspaces:paths}});
      });
      </script>
      <iframe sandbox="allow-scripts" src="/view" width="360" height="900"></iframe>`;
    await page.route('**/*',r=>r.fulfill({contentType:'text/html',body:r.request().url()===url?host:html}));
    await page.goto(url);
    const view = page.frames().find(f=>f.parentFrame());
    const ws = view.locator('.ws-picker select');
    await ws.waitFor();
    assert.deepEqual(await page.evaluate(()=>window.modes),['inline','fullscreen']);
    await view.waitForFunction(()=>document.querySelector('.ws-picker select')?.options.length===4);
    assert.equal(await ws.getAttribute('title'),'/first/gh/demo');
    assert.deepEqual((await ws.locator('option').allTextContents()).slice(1,3),['/first/gh/demo','/second/gh/demo']);
    await ws.focus();
    await page.evaluate(()=>notify('tool-input',{arguments:{workspace:'/second/gh/demo'}}));
    await view.waitForFunction(()=>document.querySelector('#app').inert);
    await page.evaluate(()=>notify('tool-result',{content:[{type:'text',text:JSON.stringify({room_id:'chosen'})}]}));
    await view.waitForFunction(()=>document.querySelector('.title-input')?.value==='chosen');
    assert.equal(await ws.inputValue(),'/second/gh/demo');
    assert.equal(await ws.getAttribute('title'),'/second/gh/demo');
    const context = delta=>page.evaluate(d=>notify('host-context-changed',d),delta);
    const height = n=>view.waitForFunction(h=>document.getElementById('app').clientHeight===h,n);
    await height(900);
    await context({'openai/occludingRects':[{x:10,y:812,width:330,height:80}]});
    await height(812);
    assert.ok(await view.locator('#concile-composer').evaluate(el=>el.getBoundingClientRect().bottom<=812));
    await context({displayMode:'inline'});
    await height(760);
    await context({displayMode:'fullscreen','openai/occludingRects':[]});
    await height(900);
    assert.equal(await ws.inputValue(),'/second/gh/demo');
    await page.evaluate(()=>notify('tool-input',{arguments:{workspace:'/absent'}}));
    await view.waitForFunction(()=>document.querySelector('#app').inert);
    await page.evaluate(()=>notify('tool-result',{isError:true,structuredContent:{error:'Unknown project'}}));
    const failure = view.locator('dialog.room-open-error');
    await failure.waitFor();
    assert.equal(await failure.locator('.modal-body').textContent(),'Unknown project');
    await failure.locator('.modal-close').click();
    await page.evaluate(()=>notify('tool-input',{arguments:{room_id:'cancelled'}}));
    await view.waitForFunction(()=>document.querySelector('#app').inert);
    await page.evaluate(()=>notify('tool-cancelled',{}));
    await view.waitForFunction(()=>!document.querySelector('#app').inert);
    assert.equal(await ws.inputValue(),'/second/gh/demo');
    assert.ok((await page.evaluate(()=>window.calls)).every(name=>['concile_app_state','concile_app_catalog'].includes(name)));
    """)


def test_embedded_open_targets_room_even_with_late_boot_response():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const host = `<!doctype html><body>
      <script>
      function snapshot(id) {
        const room={room_id:id,layout:'stream',title:id,workspace_path:'',seat_configs:[]};
        return {room,rooms:[room],events:[],runs:[],active_runs:[]};
      }
      const notify=(kind,params)=>document.querySelector('iframe').contentWindow.postMessage({
        jsonrpc:'2.0',method:'ui/notifications/'+kind,params
      },'*');
      window.addEventListener('message', ({data:m,source}) => {
        if (!m || m.id===undefined) return;
        const reply=result=>source.postMessage({jsonrpc:'2.0',id:m.id,result},'*');
        if (m.method==='ui/initialize') return reply({
          protocolVersion:'2026-01-26',hostInfo:{name:'Test',version:'1'},hostCapabilities:{serverTools:{}}
        });
        if (m.params?.name==='concile_app_state') {
          const target=m.params.arguments?.room_id;
          if (target) return reply({structuredContent:snapshot(target)});
          notify('tool-result',{structuredContent:snapshot('requested')});
          reply({structuredContent:snapshot('latest')});
          return;
        }
        reply({structuredContent:{providers:{},workspaces:[]}});
      });
      </script>
      <iframe sandbox="allow-scripts" src="/app" width="370" height="740"></iframe>`;
    await page.route('**/*',r=>r.fulfill({contentType:'text/html',body:r.request().url()===url?host:html}));
    await page.goto(url);
    const title=page.frameLocator('iframe').locator('.title-input');
    await title.waitFor();
    await title.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    assert.equal(await title.inputValue(),'requested');
    await page.frameLocator('iframe').locator('.ws-picker select').focus();
    await page.evaluate(()=>{
      notify('tool-input',{arguments:{room_id:'another'}});
      notify('tool-result',{content:[{type:'text',text:'Opened'}]});
    });
    const app=page.frames().find(f=>f.parentFrame());
    await app.waitForFunction(()=>document.querySelector('.title-input')?.value==='another');
    assert.equal(await title.inputValue(),'another');
    """)


def test_design_switches_per_room_without_losing_drafts_or_host_mode(tmp_path, monkeypatch):
    from test_concile_ui_e2e import _start_isolated_http_server

    srv, orch, log, httpd, thread, base = _start_isolated_http_server(tmp_path, monkeypatch)
    try:
        other, active = [log.create_room(title=name, workspace_path=str(tmp_path / "workspace"))["room_id"]
                         for name in ("Other", "Review")]
        cap = srv.session_manager.mint_capability()["capability"]
        _browser(r"""
        await page.setViewportSize({width:1400,height:870});
        await page.goto(url);
        const panel = page.locator('#concile-providers');
        const pick = name => page.locator('[data-ifocus="design-'+name+'"]');
        const design = name => page.locator('body[data-design="'+name+'"]').waitFor();
        const switchTo = name => page.locator('.room-item-title').filter({hasText:name}).click();
        const draft = page.locator('#concile-composer');
        await design('matte');
        await page.locator('.theme-select').selectOption('light');
        await draft.fill('Keep this draft');
        await panel.click();
        await page.getByRole('button',{name:'Room settings'}).click();
        assert.equal(await pick('matte').getAttribute('aria-pressed'),'true');
        assert.equal(await page.locator('.design-picker button').count(),2);
        for (const id of ['metal','matte','metal']) {
          const reply = page.waitForResponse(r=>r.url().endsWith('/api/tool') &&
            r.request().postDataJSON()?.arguments?.design===id);
          await pick(id).focus();
          await page.keyboard.press('Enter');
          assert.equal((await (await reply).json()).structuredContent.room.design,id);
          await design(id);
          assert.equal(await pick(id).getAttribute('aria-pressed'),'true');
          assert.equal(await page.locator('.design-picker [aria-pressed=true]').count(),1);
          assert.equal(await page.locator('.theme-select').inputValue(),'light');
          // An authoritative refresh can replace the optimistic button between locator resolution
          // and evaluation. Check the focused element and its identity in one browser task.
          assert.equal(await page.evaluate(() => document.activeElement?.dataset.ifocus), 'design-' + id);
        }
        await page.setViewportSize({width:320,height:750});
        assert.ok(await page.locator('.design-picker').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
        await page.setViewportSize({width:1400,height:870});
        await panel.click();
        assert.equal(await draft.inputValue(),'Keep this draft');
        assert.match(await page.locator('.header').evaluate(el=>getComputedStyle(el).backgroundImage), /gradient/);
        await switchTo('Other');
        await design('matte');
        await switchTo('Review');
        await design('metal');
        assert.equal(await draft.inputValue(),'Keep this draft');
        await page.reload();
        await design('metal');
        """, url=f"{base}/#cap={cap}", secret=cap)
        assert log.get_room(active)["design"] == "metal"
        assert log.get_room(other)["design"] == "matte"
        assert not log.list_runs(active)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        orch.close()
        log.close()
