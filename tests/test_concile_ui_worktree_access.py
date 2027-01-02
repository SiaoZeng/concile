"""The access shortcut is only useful for seats whose policy can change."""

from test_concile_ui_work import _browser


def test_git_worktree_mode_change_needs_confirmation_and_valid_binding():
    _browser(r"""
    const room = {room_id:'r', title:'Checkouts', layout:'stream', workspace_path:'/repo',
      worktree_enabled:true, auto_mode:'off', default_access_mode:'read-only',
      seat_configs:['bound','missing'].map(handle => ({handle, provider:'codex', enabled:true,
        access_mode:'workspace-edit', model:'test', effort:'medium'}))};
    const blocked = {configured_access_mode:'workspace-edit', effective_access_mode:'unavailable',
      enforceable:false, blocked:true};
    const snap = {room, rooms:[room], events:[], runs:[], locale:'en', active_runs:[],
      effective_seat_policies:{bound:blocked, missing:{...blocked, access_mode_locked:true}}};
    const catalog = {providers:{codex:{available:true, models:[], accessModes:[
      {id:'workspace-edit', blocked:true}, {id:'full-access'}]}}, workspaces:[]};
    const writes = [];
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:fs.readFileSync(file,'utf8')});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      if (args?.action==='update_seats') writes.push(args.seat_configs.map(s => s.access_mode));
      return route.fulfill({json:{structuredContent:name==='concile_app_catalog' ? catalog : snap}});
    });
    await page.goto(url);
    await page.locator('#concile-providers').click();
    const cards = page.locator('.seat-cfg-card.prov-codex');
    await cards.nth(1).locator('.seat-policy-warn').waitFor({state:'attached'});
    assert.equal(await cards.nth(1).locator('.seat-policy-warn button').count(), 0);
    const bound = cards.first();
    if (await bound.locator('.seat-expand').getAttribute('aria-expanded')==='false')
      await bound.locator('.seat-expand').click();
    const access = bound.locator('.seat-cfg-field select').nth(3);
    assert.ok((await access.boundingBox()).width > 250);
    await bound.locator('.seat-policy-warn button').click();
    const dialog = page.locator('dialog.confirm-dialog');
    await dialog.waitFor();
    assert.deepEqual(writes, []);
    const saved = page.waitForResponse(res => res.url().endsWith('/api/tool') &&
      res.request().postDataJSON().arguments?.action==='update_seats');
    await dialog.locator('button[value="confirm"]').click();
    await saved;
    assert.deepEqual(writes, [['full-access','workspace-edit']]);
    """)
