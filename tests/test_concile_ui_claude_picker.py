"""Claude model selection in Chromium with a compact, changing CLI catalog."""

from test_concile_ui_work import _browser


def test_claude_alias_pin_refresh_and_effort_controls():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const room = {room_id:'r', title:'Models', layout:'stream', workspace_path:'', default_access_mode:'read-only',
      auto_mode:'off', auto_max_rounds:0, seat_configs:[{handle:'writer', provider:'claude', enabled:true,
        access_mode:'read-only', model:'claude-opus-4-5', effort:'high'}]};
    const snap = {room, rooms:[room], events:[], runs:[], locale:'en', active_runs:[]};
    const listed = {verification:'listed', cliVersion:'2.1.352', selection:'pinned'};
    const alias = {...listed, id:'opus', displayName:'Claude Opus 5.5', selection:'alias'};
    const models = [
      {...listed, id:'claude-opus-5-6', verification:'incompatible', minCliVersion:'2.1.354'},
      alias,
      {...listed, id:'claude-opus-5-5', displayName:'Claude Opus 5.5', efforts:['low'], defaultEffort:'low'},
      {...listed, id:'claude-haiku-4-5', efforts:[]},
      {id:'sonnet', selection:'alias', verification:'unverified'},
    ];
    const claude = {models, available:true, defaultEfforts:['low','high'], defaultEffort:'high'};
    const catalog = {providers:{claude}, workspaces:[], catalogRevision:'v1'};
    const writes = [];
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      if (name==='concile_app_dispatch' && args.action==='update_seats') {
        room.seat_configs = args.seat_configs;
        const {model, effort} = args.seat_configs[0];
        writes.push([model, effort]);
      }
      return route.fulfill({json:{structuredContent:name==='concile_app_catalog' ? catalog : snap}});
    });
    await page.goto(url);
    await page.locator('#concile-providers').click();
    const card = page.locator('.seat-cfg-card.prov-claude');
    const field = i => card.locator('.seat-cfg-field select').nth(i);
    const picker = field(1), effort = field(2);
    const quick = page.locator('.compose-settings .effort-quick-sel');
    const values = sel => sel.locator('option').evaluateAll(options => options.map(o => o.value));
    const choose = async value => {
      const saved = page.waitForResponse(r => r.url().endsWith('/api/tool') &&
        r.request().postDataJSON().arguments?.action === 'update_seats');
      await picker.selectOption(value);
      await saved;
    };
    const refresh = async revision => {
      catalog.catalogRevision = revision;
      await page.getByRole('button', {name:/Reload models/}).click();
    };
    await picker.locator('option[value="opus"]').waitFor({state:'attached'});
    assert.equal(await picker.inputValue(), 'claude-opus-4-5');
    assert.match(await picker.locator('option:checked').textContent(), /4-5.*Unverified/);
    assert.match(await picker.locator('option[value="sonnet"]').textContent(), /Unverified/);
    const blocked = picker.locator('option[value="claude-opus-5-6"]');
    assert.match(await blocked.textContent(), /Requires Claude Code 2\.1\.354/);
    assert.ok(await blocked.isDisabled());
    await choose('opus');
    assert.match(await card.locator('.seat-expand').textContent(), /Opus 5\.5.*Automatic/);
    assert.match(await card.locator('.seat-details').textContent(), /Listed by Claude Code.*2\.1\.352/);
    assert.deepEqual(await values(effort), ['low','high']);
    assert.deepEqual(await values(quick), ['low','high']);
    await choose('claude-opus-5-5');
    alias.displayName = 'Claude Opus 5.6';
    await refresh('v2');
    await picker.locator('option[value="opus"]').filter({hasText:'5.6'}).waitFor({state:'attached'});
    assert.equal(await picker.inputValue(), 'claude-opus-5-5');
    assert.match(await picker.locator('option:checked').textContent(), /5\.5.*Fixed version/);
    assert.deepEqual(await values(quick), ['low']);
    await choose('claude-haiku-4-5');
    assert.ok(await effort.isDisabled());
    assert.equal(await quick.count(), 0);
    await choose('opus');
    Object.assign(alias, {verification:'incompatible', minCliVersion:'2.1.354'});
    await refresh('v3');
    await card.locator('.seat-expand').filter({hasText:'Requires Claude Code'}).waitFor();
    assert.equal(await picker.inputValue(), 'opus');
    assert.deepEqual(writes, [['opus','high'], ['claude-opus-5-5','low'], ['claude-haiku-4-5','default'], ['opus','high']]);
    """)
