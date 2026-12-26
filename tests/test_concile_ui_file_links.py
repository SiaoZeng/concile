"""Exercise actual pointer selection and explicit file actions in the shipped chat."""

from test_concile_ui_work import _browser


def test_chat_file_selection_and_explicit_actions():
    _browser(r"""
    const html = fs.readFileSync(file, 'utf8');
    const uri = 'file:///project/Film%20V3.html', path = '/project/Film V3.html';
    const room = {room_id:'r', title:'Test', layout:'stream', workspace_path:'/project', seat_configs:[]};
    const events = [{seq:1, author_seat:'alpha', kind:'proposal', target_seats:[], metadata:{},
      created_at:1700000000, content:'[Player](' + uri + ') [Other](file:///project/a%0Ab%1B%20file.mp4)'}];
    const actions = [];
    await page.route('**/*', route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html', body:html});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name, arguments:args} = req.postDataJSON();
      if (name==='concile_app_dispatch') {
        actions.push(args);
        if (actions.length===1) return route.fulfill({json:{isError:true, structuredContent:{error:'Denied'}}});
        return route.fulfill({json:{structuredContent:{action:args.action, room_id:'r'}}});
      }
      return route.fulfill({json:{structuredContent:name==='concile_app_catalog' ? {providers:{}, workspaces:[]}
        : {room, rooms:[room], events, runs:[], active_runs:[], locale:'en'}}});
    });
    await page.addInitScript(() => {
      window.copies = [];
      Object.defineProperty(navigator, 'clipboard', {value:{writeText:async text => {
        window.copies.push(text);
        if (window.blocked) throw new DOMException('Denied', 'NotAllowedError');
      }}});
      document.execCommand = () => false;
    });
    await page.goto(url);
    const chip = page.locator('.md-file-chip').first(), dialog = page.locator('dialog.file-dialog');
    const closed = () => dialog.waitFor({state:'detached'});
    const selection = () => page.evaluate(() => String(getSelection()));
    await chip.scrollIntoViewIfNeeded();
    const {x,y,width,height} = await chip.boundingBox();
    for (const blocked of [true, false]) {
      await page.evaluate(b => {window.blocked=b; getSelection().removeAllRanges()}, blocked);
      await page.mouse.move(x+8,y+height/2);
      await page.mouse.down();
      await page.mouse.move(x+width-8,y+height/2,{steps:8});
      const text = await selection();
      assert.ok(text.length>1);
      await page.mouse.up();
      assert.equal(await selection(),text);
      assert.equal(await dialog.count(),0);
    }
    assert.equal(await chip.getAttribute('role'),'button');
    await chip.click();
    await dialog.getByText(path,{exact:true}).waitFor();
    await page.keyboard.press('Escape');
    await closed();
    assert.deepEqual(await page.evaluate(() => window.copies),[]);
    assert.deepEqual(actions,[]);

    await chip.press('Space');
    const copy = dialog.getByRole('button',{name:'Copy',exact:true});
    await page.evaluate(() => window.blocked=true);
    await copy.click();
    await dialog.getByText('Clipboard access blocked').waitFor();
    await page.evaluate(() => window.blocked=false);
    await copy.click();
    await closed();
    assert.deepEqual(await page.evaluate(() => window.copies),[path,path]);
    assert.deepEqual(actions,[]);

    await chip.press('Enter');
    const open = dialog.getByRole('button',{name:'Open',exact:true});
    await open.click();
    await dialog.getByText('Denied').waitFor();
    await open.click();
    await closed();
    assert.equal(actions.length,2);
    for (const a of actions) assert.deepEqual([a.action,a.room_id,a.seq,a.file_uri],['open_chat_file','r',1,uri]);
    await page.locator('.md-file-chip').last().click();
    await copy.click();
    await closed();
    assert.equal(await page.evaluate(() => window.copies.at(-1)), '/project/a%0Ab%1B file.mp4');
    """)
