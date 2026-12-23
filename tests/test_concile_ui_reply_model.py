"""The transcript records the model for each reply independently of the current seat."""

from test_concile_ui_work import _browser


def test_claude_reply_uses_assistant_model_and_never_current_seat():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const room = {room_id:'r', title:'A', layout:'stream', workspace_path:'', default_access_mode:'read-only',
      auto_mode:'off', auto_max_rounds:0, seat_configs:[{handle:'a', provider:'claude', enabled:true,
        access_mode:'read-only', model:'claude-sonnet-4-6'}]};
    const events = [
      {requested_model:'opus', model:'claude-opus-4-6', reported_model:'claude-opus-4-6'},
      {requested_model:'claude-opus-4-6', model:'claude-opus-4-6', reported_model:'claude-haiku-4-5-20251001'},
      {requested_model:'opus', model:'claude-opus-4-6', reported_model:''},
      {model:'claude-opus-4-5'},
      {},
      {provider:'codex', requested_model:'gpt-1', model:'gpt-2'},
      {model:'opus[1m]'},
      {requested_model:'claude-opus-4-6', model:'claude-opus-4-6', reported_model:'claude-opus-4-6'},
    ].map((metadata, i) => ({seq:i+1, room_id:'r', event_id:String(i+1), created_at:1, author_seat:'a',
      target_seats:[], kind:'proposal', content:'Answer', metadata:{provider:'claude', ...metadata}}));
    const snap = {room, rooms:[room], events, runs:[], locale:'en', active_runs:[]};
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const catalog = req.postDataJSON().name === 'concile_app_catalog';
      return route.fulfill({json:{structuredContent:catalog ? {providers:{},workspaces:[]} : snap}});
    });
    await page.goto(url);
    const cards = page.locator('.msg-card[data-seq]');
    await cards.nth(7).waitFor();
    const badge = i => cards.nth(i).locator('.msg-head .pill');
    assert.equal(await badge(0).textContent(), 'Opus 4.6');
    assert.equal(await badge(0).getAttribute('title'), 'opus → claude-opus-4-6');
    assert.equal(await cards.nth(0).locator('.telemetry-pill').count(), 0);
    assert.equal(await badge(1).textContent(), 'Haiku 4.5');
    assert.equal(await badge(1).getAttribute('title'), 'claude-opus-4-6 → claude-haiku-4-5-20251001');
    assert.match(await badge(2).textContent(), /opus.*unconfirmed/);
    assert.doesNotMatch(await cards.nth(2).textContent(), /4-6/);
    assert.equal(await badge(3).textContent(), 'claude-opus-4-5');
    assert.equal(await badge(4).count(), 0);
    assert.equal(await cards.nth(5).locator('.telemetry-pill').textContent(), 'gpt-1 → gpt-2');
    assert.match(await badge(6).textContent(), /opus\[1m\].*unconfirmed/);
    assert.equal(await badge(7).getAttribute('title'), 'claude-opus-4-6');
    assert.ok(await cards.evaluateAll(nodes => nodes.every(n => n.scrollWidth <= n.clientWidth + 1)));
    """)
