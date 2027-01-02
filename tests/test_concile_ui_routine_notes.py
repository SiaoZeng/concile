"""Progress notes give way to newer messages. Requests, errors and questions stay in the chat."""

from test_concile_ui_work import _browser


def test_only_the_newest_progress_note_stays_visible_and_search_can_reveal_the_rest():
    _browser(r"""
    const room = {room_id:'r', title:'Team', layout:'stream', auto_mode:'complete', auto_max_rounds:0,
      seat_configs:[{handle:'alpha', provider:'claude', enabled:true}]};
    const note = (seq, content, metadata) => ({seq, event_id:`e${seq}`, room_id:'r', round_id:'', author_seat:'user',
      kind:'system_note', target_seats:[], content, metadata:{autopilot:true, ...metadata}, created_at:seq});
    const events = [
      note(1, 'Waiting for alpha', {autopilot_event:'wait_inflight', reason_code:'waiting_inflight'}),
      note(2, 'Handoff: review the patch', {autopilot_event:'live_handoff', live_handoff:'pending'}),
      note(3, 'Handoff delivered', {autopilot_event:'live_handoff', live_handoff:'delivered'}),
      note(4, 'Handoff unconfirmed', {autopilot_event:'live_handoff', live_handoff:'unconfirmed'}),
      note(5, 'Disagreement found', {autopilot_event:'continue_discuss', reason_code:'blocker_discuss'}),
      note(6, 'Deadline passed', {autopilot_event:'peer_wait', reason_code:'peer_wait_expired'}),
      note(7, 'Input needed', {autopilot_event:'stop_andon', reason_code:'need_human'}),
      note(8, 'Continuing with alpha', {autopilot_event:'continue_work', reason_code:'work_remaining'}),
    ];
    const snap = {room, rooms:[room], events, runs:[], locale:'en', active_runs:[]};
    await page.route('**/*', async route => {
      const req = route.request();
      if (req.resourceType()==='document') return route.fulfill({contentType:'text/html',body:fs.readFileSync(file,'utf8')});
      if (!req.url().endsWith('/api/tool')) return route.abort();
      const {name,arguments:args} = req.postDataJSON();
      const result = name==='concile_app_catalog' ? {providers:{}, workspaces:[]}
        : args?.action==='search' || name.includes('search') ? {hits:[]} : snap;
      return route.fulfill({json:{structuredContent:result}});
    });
    await page.goto(url);
    await page.locator('.sys-note[data-seq="8"]').waitFor();
    const shown = () => page.locator('.history-zone > .sys-note:visible').evaluateAll(ns => ns.map(n => Number(n.dataset.seq)));
    assert.deepEqual(await shown(), [2, 4, 5, 6, 7, 8]);
    // `revealEvent` focuses a hit before it scrolls to it.
    await page.locator('.sys-note[data-seq="1"]').evaluate(n => { n.tabIndex = -1; });
    assert.deepEqual(await shown(), [1, 2, 4, 5, 6, 7, 8]);
    """)
