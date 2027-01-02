"""UI features of plan task 5E, run under Node via esbuild (pure helpers with a minimal fake DOM where needed):
store and selectors, search snippets, chunked export assembly, notifications, cost aggregation, diff viewer.

The browser-level checks (roles, keyboard, dialogs) are in `test_concile_ui_a11y.py`.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

UI_DIR = Path(__file__).resolve().parents[1] / "ui"
NODE_BIN = shutil.which("node")

_BUNDLE = r"""
import esbuild from 'esbuild';
import assert from 'node:assert/strict';
const built = await esbuild.build({
  stdin: { contents: %(exports)s, resolveDir: process.cwd(), loader: 'ts' },
  bundle: true, format: 'esm', platform: 'node', write: false,
});
const ui = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
"""


def _run(exports: str, body: str) -> None:
    if not (NODE_BIN and (UI_DIR / "node_modules" / "esbuild").exists()):
        pytest.skip("Node.js or ui/node_modules/esbuild unavailable")
    script = _BUNDLE % {"exports": repr(exports)} + body
    proc = subprocess.run([NODE_BIN, "--input-type=module", "-e", script], cwd=str(UI_DIR),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_store_notifies_selector_subscribers_once_per_change_and_batch():
    _run("export { Store, shallowEqual } from './src/store.ts';", r"""
const store = new ui.Store({ a: 1, b: [1], c: 'x' });
const seen = [];
store.subscribe((s) => s.a, (next, prev) => seen.push(['a', next, prev]));
store.subscribe((s) => [s.a, s.c], (next) => seen.push(['ac', ...next]), ui.shallowEqual);
store.set({ b: [2] });                      // no selected slice changed
assert.deepEqual(seen, []);
store.set({ a: 2 });
assert.deepEqual(seen, [['a', 2, 1], ['ac', 2, 'x']]);
seen.length = 0;
store.batch(() => { store.set({ a: 3 }); store.set({ c: 'y' }); store.set({ a: 4 }); });
assert.deepEqual(seen, [['a', 4, 2], ['ac', 4, 'y']]);   // one notification per subscriber
seen.length = 0;
store.set({ a: 4, c: 'y' });                 // identical values: nothing
assert.deepEqual(seen, []);
// A listener that writes triggers one more pass, not a nested flush.
store.subscribe((s) => s.a, (a) => { if (a === 5) store.set({ c: 'from-listener' }); });
store.set({ a: 5 });
assert.equal(store.state.c, 'from-listener');
assert.deepEqual(seen.at(-1), ['ac', 5, 'from-listener']);
""")


def test_search_snippets_split_at_markers_without_html():
    _run("export { splitSnippet } from './src/search.ts';", r"""
const parts = ui.splitSnippet('…a <b>\u0002Hit\u0003</b> and \u0002<img src=x onerror=alert(1)>\u0003 tail\u0003');
assert.deepEqual(parts, [
  { text: '…a <b>', hit: false },
  { text: 'Hit', hit: true },
  { text: '</b> and ', hit: false },
  { text: '<img src=x onerror=alert(1)>', hit: true },
  { text: ' tail', hit: false },
]);
// Markers never leak into the text, unbalanced ones included.
assert.ok(ui.splitSnippet('\u0003x\u0002y').every((p) => !/[\u0002\u0003]/.test(p.text)));
assert.deepEqual(ui.splitSnippet('', '\u0002', '\u0003'), []);
""")


def test_chunked_export_assembly_round_trip_against_the_server(tmp_path):
    """Real `export_room_chunk` replies (chunk boundaries inside multi-byte characters) assembled by the UI's
    `assembleExport` give the server's document byte for byte, and the result imports again."""
    import json
    import sys

    sys.path.insert(0, str(UI_DIR.parent))
    import concile_server
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator
    from concile.room_io import MIN_CHUNK_BYTES, export_room, import_room

    log = EventLog(tmp_path / "concile.db")
    try:
        rid = log.create_room(title="Export 你好", workspace_path=str(tmp_path))["room_id"]
        for i in range(30):
            log.append_event(rid, author_seat="user", kind="question", content=f"{i} 你好 🧪 Grüße " * 700)
        srv = concile_server.ConcileServer(ConcileOrchestrator(event_log=log))
        chunks, offset, stamp = [], 0, None
        while offset is not None:
            args = {"action": "export_room_chunk", "room_id": rid, "byte_offset": offset, "chunk_bytes": MIN_CHUNK_BYTES}
            if stamp is not None:
                args["exported_at"] = stamp
            reply = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "concile_app_dispatch", "arguments": args}})["result"]
            chunk = reply["structuredContent"]
            chunks.append(chunk)
            stamp, offset = chunk["exported_at"], chunk["next_offset"]
        assert len(chunks) >= 3
        expected = export_room(log, rid, exported_at=stamp)[0].encode("utf-8")
        (tmp_path / "5e_chunks.json").write_text(json.dumps(chunks), encoding="utf-8")
        out = tmp_path / "5e_assembled.json"
        _run("export { assembleExport } from './src/room_io_ui.ts';", f"""
import fs from 'node:fs';
const chunks = JSON.parse(fs.readFileSync({json.dumps(str(tmp_path / "5e_chunks.json"))}, 'utf8'));
const byOffset = new Map(chunks.map((c) => [c.byte_offset, c]));
const calls = [];
const progress = [];
const result = await ui.assembleExport(async (offset, exportedAt) => {{
  calls.push([offset, exportedAt]);
  return byOffset.get(offset);
}}, (done, total) => progress.push([done, total]));
assert.equal(calls[0][1], undefined);
assert.ok(calls.slice(1).every(([, at]) => at === chunks[0].exported_at), 'later chunks pin exported_at');
assert.equal(progress.at(-1)[0], progress.at(-1)[1]);
fs.writeFileSync({json.dumps(str(out))}, result.bytes);
assert.equal(result.filename, chunks[0].filename);
""")
        assembled = out.read_bytes()
        assert assembled == expected
        assert import_room(log, assembled.decode("utf-8"))["counts"]["events"] == 30
    finally:
        log.close()


def test_chunked_export_assembly_refuses_changed_rooms_bad_sequences_and_hash_mismatches():
    _run("export { assembleExport, bytesToBase64, base64ToBytes } from './src/room_io_ui.ts';", r"""
import { createHash } from 'node:crypto';
const doc = new TextEncoder().encode('{"x":"' + '你好🧪'.repeat(5000) + '"}');
const sha = createHash('sha256').update(doc).digest('hex');
assert.deepEqual(ui.base64ToBytes(ui.bytesToBase64(doc)), doc);
const SIZE = 7000;
const chunk = (offset, over = {}) => {
  const part = doc.subarray(offset, offset + SIZE);
  const end = offset + part.length;
  return { exported_at: 1.5, byte_offset: offset, chunk_length: part.length, total_bytes: doc.length, sha256: sha,
           chunk_base64: Buffer.from(part).toString('base64'), next_offset: end < doc.length ? end : null,
           filename: 'concile-room-r.json', ...over };
};
const ok = await ui.assembleExport(async (o) => chunk(o));
assert.deepEqual(ok.bytes, doc);
const reason = async (fetchChunk) => {
  try { await ui.assembleExport(fetchChunk); } catch (e) { return e.reason; }
  return 'accepted';
};
// The room changed between two chunks: another document hash.
assert.equal(await reason(async (o) => chunk(o, o > 0 ? { sha256: 'f'.repeat(64) } : {})), 'changed');
// The joined bytes do not hash to the reported SHA-256 (one byte flipped in transit).
assert.equal(await reason(async (o) => {
  const c = chunk(o);
  if (o !== SIZE) return c;
  const bytes = Buffer.from(c.chunk_base64, 'base64'); bytes[3] ^= 1;
  return { ...c, chunk_base64: bytes.toString('base64') };
}), 'hash');
// A gap or overlap in the byte ranges.
assert.equal(await reason(async (o) => chunk(o, o > 0 ? { byte_offset: o + 1 } : {})), 'sequence');
assert.equal(await reason(async (o) => chunk(o, { chunk_length: 1 })), 'sequence');
""")


def test_notifications_turn_end_and_waiting_input_from_store_transitions():
    _run("export { selectNotifyState, diffNotifications, notifyStateEqual, noticeText } from './src/notify.ts';"
         " export { setLocale } from './src/i18n.ts';", r"""
ui.setLocale('en', false);
const room = (id, title, extra = {}) => ({ room_id: id, title, seat_configs: [], ...extra });
const base = (over) => ({
  currentRoom: room('r1', 'Alpha'), allRooms: [room('r1', 'Alpha'), room('r2', 'Beta', { has_running: true })],
  activeRuns: [{ run_id: 'run1', status: 'running', seat_states: {} }], pendingInteractions: [], ...over,
});
const s0 = ui.selectNotifyState(base({}));
assert.deepEqual([...s0.running.keys()].sort(), ['r1', 'r2']);
// Unrelated change: equal state, no notice.
assert.equal(ui.notifyStateEqual(s0, ui.selectNotifyState(base({}))), true);
// The current room's turn ends and an approval appears; the other room keeps running.
const s1 = ui.selectNotifyState(base({
  activeRuns: [{ run_id: 'run1', status: 'completed', seat_states: {} }],
  pendingInteractions: [
    { interaction_id: 'i1', kind: 'approval', status: 'pending', seat_handle: 'codex' },
    { interaction_id: 'i2', kind: 'reconcile_confirm', status: 'pending', seat_handle: 'pi' },
    { interaction_id: 'i3', kind: 'approval', status: 'resolved', seat_handle: 'pi' },
  ],
}));
const n1 = ui.diffNotifications(s0, s1);
assert.deepEqual(n1.map((n) => [n.kind, n.roomId, n.seat || '']), [['turnEnd', 'r1', ''], ['waiting', 'r1', 'codex']]);
assert.equal(ui.noticeText(n1[0]), 'Turn finished: Alpha');
assert.equal(ui.noticeText(n1[1]), '@codex is waiting for your decision in Alpha');
// The same approval on the next poll is not announced again; another room's turn ending is.
const s2 = ui.selectNotifyState(base({
  activeRuns: [], allRooms: [room('r1', 'Alpha'), room('r2', 'Beta')],
  pendingInteractions: [{ interaction_id: 'i1', kind: 'approval', status: 'pending', seat_handle: 'codex' }],
}));
assert.deepEqual(ui.diffNotifications(s1, s2).map((n) => [n.kind, n.roomId, n.room]), [['turnEnd', 'r2', 'Beta']]);
// A room switch only re-baselines.
const s3 = ui.selectNotifyState(base({ currentRoom: room('r2', 'Beta'), activeRuns: [] }));
assert.deepEqual(ui.diffNotifications(s2, s3), []);
""")


def test_cost_aggregation_per_seat_and_instance_from_normalized_usage():
    _run("export { aggregateUsage } from './src/costs.ts';", r"""
const reply = (seq, seat, provider, usage, cost, extra = {}) => ({
  seq, event_id: `e${seq}`, room_id: 'r', round_id: 'x', author_seat: seat, kind: 'proposal', target_seats: [],
  content: '', created_at: seq,
  metadata: { run_id: 'run', provider, ...(usage ? { usage } : {}), cost_reported: cost !== null,
              ...(cost !== null ? { cost_usd: cost } : {}), ...extra },
});
const events = [
  { seq: 1, author_seat: 'user', kind: 'question', metadata: {}, content: '' },
  reply(2, 'opus', 'claude', { input_tokens: 100, output_tokens: 20, total_tokens: 120 }, 0.5, { instance: 'claude-work' }),
  reply(3, 'opus', 'claude', { input_tokens: 10, output_tokens: 5 }, 0.25, { instance: 'claude-home' }),          // total derived
  reply(4, 'astra', 'codex', { input_tokens: 1000, output_tokens: 200, total_tokens: 1200 }, null, { instance: 'codex' }),  // unpriced
  reply(5, 'gone', 'pi', { total_tokens: 7 }, 0.01, { instance: 'pi-removed' }),                                 // removed seat
  { ...reply(6, 'opus', 'claude', { total_tokens: 99 }, 9), metadata: { usage: { total_tokens: 99 } } },  // no run
  { ...reply(7, 'opus', 'claude', null, 1), kind: 'system_note' },
  reply(8, 'astra', 'codex', { input_tokens: -5, output_tokens: 'NaN' }, -3, {}),     // legacy, garbage clamps to 0
];
const failed = { ...reply(9, 'opus', 'claude', { total_tokens: 21 }, 0.20,
  { terminal_notice: true, run_id: 'failed' }), kind: 'system_note' };
const deltas = ui.aggregateUsage([events[1], failed, failed, reply(10, 'astra', 'codex',
  { token_scope: 'thread', total_tokens: 9000, turn_tokens: 300, input_tokens: 5500 }, null)]);
assert.equal(deltas.total.totalTokens, 441);
assert.equal(deltas.total.costUsd, 0.70);
assert.equal(deltas.total.turns, 3);
const s = ui.aggregateUsage(events);
const row = (rows, key) => rows.find((r) => r.key === key);
assert.deepEqual(row(s.bySeat, 'opus'),
  { key: 'opus', turns: 2, inputTokens: 110, outputTokens: 25, totalTokens: 135, costUsd: 0.75, unpricedTurns: 0 });
assert.deepEqual(row(s.bySeat, 'astra'),
  { key: 'astra', turns: 2, inputTokens: 1000, outputTokens: 200, totalTokens: 1200, costUsd: 0, unpricedTurns: 1 });
assert.equal(row(s.bySeat, 'gone').costUsd, 0.01);
assert.deepEqual(s.byInstance.map((r) => r.key), ['claude-work', 'claude-home', 'pi-removed', 'codex', '']);
assert.equal(row(s.byInstance, 'codex').turns, 1);
assert.equal(row(s.byInstance, '').turns, 1); // no guessing from the provider or current seat
assert.equal(row(s.byInstance, 'claude-work').costUsd, 0.5);
assert.equal(row(s.byInstance, 'claude-home').costUsd, 0.25);
assert.equal(s.total.turns, 5);
assert.equal(s.total.totalTokens, 135 + 1200 + 7);
assert.equal(Math.round(s.total.costUsd * 100), 76);
assert.equal(s.total.unpricedTurns, 1);
assert.equal(s.eventsScanned, events.length);
""")


def test_thread_token_usage_distinguishes_input_cache_and_context():
    _run("export { turnUsage, aggregateUsage } from './src/costs.ts';"
         "export { tokenHint } from './src/transcript.ts';"
         "export { setLocale } from './src/i18n.ts';"
         "export { summarizeSeatContext } from './src/composer.ts';", r"""
ui.setLocale('en', false);
const raw = { token_scope: 'thread', total_tokens: 70000000, input_tokens: 0, output_tokens: 0,
  last: { totalTokens: 550000 }, turn_tokens: 116,
  turn_usage: { input_tokens: 110, output_tokens: 6, cache_read_tokens: 99 } };
const reply = usage => ({ author_seat: 'x', kind: 'proposal', metadata: { run_id: 'run', usage } });
const summary = ui.aggregateUsage([reply(raw)]);
for (const row of [summary.bySeat[0], summary.byInstance[0], summary.total]) {
  assert.equal(row.inputTokens, 110);
  assert.equal(row.outputTokens, 6);
  assert.equal(row.totalTokens, 116);
  assert.ok(!row.missingSplit && !row.missingTotal);
}
const turn = ui.turnUsage(raw);
assert.equal(ui.tokenHint(turn.input_tokens, turn.output_tokens, turn.cache_read_tokens),
  'in 110 / out 6 tok\nInput includes 99 cached and 11 uncached tokens');
assert.equal(ui.tokenHint(110, 6), 'in 110 / out 6 tok');
assert.equal(ui.tokenHint(110, 6, 111), 'in 110 / out 6 tok');
const legacy = { ...raw, turn_usage: undefined };
assert.deepEqual(ui.turnUsage(legacy), { total_tokens: 116 });
const mixed = ui.aggregateUsage([reply(raw), reply(legacy)]).total;
assert.equal(mixed.inputTokens, 110);
assert.equal(mixed.totalTokens, 232);
assert.equal(mixed.missingSplit, true);
assert.equal(ui.aggregateUsage([reply({ ...legacy, turn_tokens: null })]).total.missingTotal, true);
assert.equal(ui.summarizeSeatContext(raw, 1000000).label, 'Context 550k/1.0M · 55%');
assert.equal(ui.summarizeSeatContext(raw, 0).label, 'Context 550k');
assert.equal(ui.summarizeSeatContext({ ...raw, last: null }, 0), null);
ui.setLocale('de', false);
assert.equal(ui.summarizeSeatContext(raw, 0).label, 'Kontext 550k');
""")


_FAKE_DOM = r"""
class El {
  constructor(tag) { Object.assign(this, { tagName: tag.toUpperCase(), children: [], attrs: {}, _t: '', className: '', id: '', type: '' }); }
  append(...xs) { for (const x of xs) this.children.push(typeof x === 'string' ? { textContent: x, children: [] } : x); }
  appendChild(x) { this.children.push(x); return x; }
  get textContent() { return this._t + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this._t = String(v); this.children = []; }
  set innerHTML(_v) { throw new Error('innerHTML must not be used'); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
}
globalThis.document = { createElement: (tag) => new El(tag) };
const all = (el) => [el, ...(el.children || []).flatMap(all)];
"""


def test_banner_component_structure_roles_and_text_only_rendering():
    _run("export { banner } from './src/banner.ts';", _FAKE_DOM + r"""
let dismissed = 0;
const action = document.createElement('button');
const b = ui.banner({ role: 'group', variant: 'interaction approval', title: '<img src=x onerror=alert(1)>',
                      detail: 'tool <b>x</b>', body: ['plain body'], actions: [action],
                      dismiss: { label: 'Close', onDismiss: () => { dismissed += 1; } } });
assert.equal(b.className, 'banner interaction approval');
assert.equal(b.getAttribute('role'), 'group');
const title = all(b).find((e) => e.className === 'banner-title');
assert.equal(b.getAttribute('aria-labelledby'), title.id);
assert.equal(title.textContent, '<img src=x onerror=alert(1)>');          // text, never markup
assert.equal(all(b).find((e) => e.className === 'banner-head').textContent, '<img src=x onerror=alert(1)> · tool <b>x</b>');
assert.ok(all(b).find((e) => e.className === 'recovery-actions').children.includes(action));
const close = all(b).find((e) => e.className === 'banner-close');
assert.equal(close.getAttribute('aria-label'), 'Close');
close.onclick();
assert.equal(dismissed, 1);
// Alerts carry role=alert and no name; a bare note is exactly `banner` (the patch preview relies on it).
const alert = ui.banner({ role: 'alert', variant: 'error', body: ['Boom'] });
assert.deepEqual([alert.className, alert.getAttribute('role'), alert.getAttribute('aria-labelledby')], ['banner error', 'alert', null]);
assert.equal(ui.banner({ role: 'note' }).className, 'banner');
const notice = ui.banner({ role: 'status', title: 'Notice', detail: 'a · b', separator: ' ' });
assert.equal(notice.textContent, 'Notice a · b');
assert.notEqual(all(notice).find((e) => e.className === 'banner-title').id, title.id);
""")


def test_diff_viewer_parsing_side_by_side_pairing_collapse_and_large_file_guard():
    _run("export * from './src/diff_view.ts'; export { setLocale } from './src/i18n.ts';", _FAKE_DOM + r"""
El.prototype.addEventListener = function (type, fn) { (this.listeners ||= {})[type] = fn; };
El.prototype.createTBody = function () { const b = document.createElement('tbody'); this.appendChild(b); return b; };
El.prototype.querySelector = function (sel) {
  const classes = sel.split(',').map((s) => s.trim().replace(/^\./, ''));
  return all(this).slice(1).find((e) => classes.some((c) => (e.className || '').split(' ').includes(c))) || null;
};
ui.setLocale('en', false);
const file = (name, body) => [`diff --git a/${name} b/${name}`, 'index 1..2 100644', `--- a/${name}`, `+++ b/${name}`, ...body].join('\n');
const small = file('src/a.ts', ['@@ -10,4 +10,4 @@ fn', ' keep', '-old1', '-old2', '+new1', ' tail', '\\ No newline at end of file']);
const renamed = ['diff --git a/old.txt b/new.txt', 'similarity index 90%', 'rename from old.txt', 'rename to new.txt',
                 '--- a/old.txt', '+++ b/new.txt', '@@ -1 +1,2 @@', '+added', ' same'].join('\n');
const quoted = file('x', []).replace(/a\/x b\/x/, '"a/\\303\\244 x" "b/\\303\\244 x"').replace(/--- a\/x\n\+\+\+ b\/x/, '');
const large = file('big.txt', ['@@ -1,0 +1,450 @@', ...Array.from({ length: 450 }, (_, i) => `+line ${i}`)]);
const text = ['stat line', small, renamed, quoted, large].join('\n');

// Parsing: lines join back to the input, numbering follows the hunk headers, paths are decoded.
const files = ui.parseUnifiedDiff(text);
assert.equal(files.map((f) => f.lines.map((l) => l.text).join('\n')).join('\n'), text);
assert.deepEqual(files.map((f) => f.path), ['', 'src/a.ts', 'new.txt', 'ä x', 'big.txt']);
assert.deepEqual(files.map((f) => f.large), [false, false, false, false, true]);
const a = files[1];
assert.deepEqual([a.adds, a.dels], [1, 2]);
assert.deepEqual(a.lines.filter((l) => l.kind !== 'meta' && l.kind !== 'hunk').map((l) => [l.kind, l.oldNo ?? null, l.newNo ?? null]),
  [['ctx', 10, 10], ['del', 11, null], ['del', 12, null], ['add', null, 11], ['ctx', 13, 12], ['note', null, null]]);

// Side by side: removals pair row by row with the following additions; context on both sides.
const rows = ui.splitRows(a.lines).filter((r) => r.kind === 'pair');
assert.deepEqual(rows.map((r) => [r.left?.text ?? null, r.right?.text ?? null]),
  [[' keep', ' keep'], ['-old1', '+new1'], ['-old2', null], [' tail', ' tail'], ['\\ No newline at end of file', '\\ No newline at end of file']]);
assert.deepEqual(ui.splitRows([{ kind: 'add', text: '+x', newNo: 1 }]).map((r) => [r.left, r.right.text]), [[undefined, '+x']]);

// Render: large file collapsed with no body built; opening it builds it once and reports the review change.
const state = { mode: 'inline', toggled: new Set(), opened: new Set() };
let changes = 0;
const view = ui.renderDiffView(files, state, () => { changes += 1; });
const details = all(view).filter((e) => e.tagName === 'DETAILS');
assert.deepEqual(details.map((d) => d.open), [true, true, true, false]);
const bigDetails = details[3];
assert.equal(bigDetails.querySelector('.diff-inline, .diff-split'), null);
assert.equal(ui.unopenedLargeFiles(files, state), 1);
assert.match(view.textContent, /1 large files collapsed/);
bigDetails.open = true;
bigDetails.listeners.toggle();
assert.ok(bigDetails.querySelector('.diff-inline'));
assert.equal(changes, 1);
assert.equal(ui.unopenedLargeFiles(files, state), 0);
assert.equal(ui.isOpen(files[4], 4, state), true);
// Closing a normal file is remembered as a deviation from its default.
details[0].open = false;
details[0].listeners.toggle();
assert.equal(ui.isOpen(files[1], 1, state), false);
assert.equal(changes, 1);

// Mode toggle (pressed state), side-by-side table with line numbers, collapse/expand all.
const btn = (v, label) => all(v).find((e) => e.tagName === 'BUTTON' && e.textContent === label);
assert.equal(btn(view, 'Inline').getAttribute('aria-pressed'), 'true');
btn(view, 'Side by side').onclick();
assert.equal(state.mode, 'split');
const split = ui.renderDiffView(files, state, () => { changes += 1; });
// src/a.ts stays collapsed (closed above, not rendered); the renamed file's table numbers both sides.
const pairs = all(split).filter((e) => e.tagName === 'TR' && e.className === 'row pair').map((tr) => tr.children.map((c) => c.textContent));
assert.deepEqual(pairs.slice(0, 2), [['', '', '1', '+added'], ['1', ' same', '2', ' same']]);
assert.ok(!pairs.some((r) => r.includes('-old1')));
details[0].open = true;
details[0].listeners.toggle();
const reopened = all(ui.renderDiffView(files, state, () => {})).filter((e) => e.tagName === 'TR' && e.className === 'row pair');
assert.deepEqual(reopened[1].children.map((c) => c.textContent), ['11', '-old1', '11', '+new1']);
btn(split, 'Collapse all').onclick();
assert.ok(files.every((f, i) => !f.path || !ui.isOpen(f, i, state)));
const collapsed = ui.renderDiffView(files, state, () => {});
btn(collapsed, 'Expand all').onclick();
assert.ok(files.every((f, i) => !f.path || ui.isOpen(f, i, state)));
""")


# --------------------------------------------------------------------------- UI review fixes (store, search, a11y)

_BROWSER_FAKE = r"""
class ClassList {
  constructor() { this.set = new Set(); }
  add(...c) { c.forEach((x) => this.set.add(x)); }
  remove(...c) { c.forEach((x) => this.set.delete(x)); }
  contains(c) { return this.set.has(c); }
  toggle(c, on) { (on ?? !this.set.has(c)) ? this.set.add(c) : this.set.delete(c); }
}
class El {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), children: [], parent: null, _t: '', className: '', dataset: {},
                          style: {}, attrs: {}, classList: new ClassList(), type: '' });
  }
  appendChild(x) { x.parent?.removeChild?.(x); x.parent = this; this.children.push(x); return x; }
  append(...xs) { xs.forEach((x) => this.appendChild(typeof x === 'string' ? Object.assign(new El('#text'), { _t: x }) : x)); }
  replaceChildren(...xs) { this.children.forEach((c) => { c.parent = null; }); this.children = []; this.append(...xs); }
  removeChild(x) { this.children = this.children.filter((c) => c !== x); x.parent = null; }
  remove() { this.parent?.removeChild(this); }
  get textContent() { return this._t + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this._t = String(v); this.children = []; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  contains(n) { return n === this || this.children.some((c) => c.contains(n)); }
  focus() { globalThis.document.activeElement = this; }
  scrollIntoView() {}
  querySelector() { return null; }
}
globalThis.window = globalThis;
globalThis.requestAnimationFrame = (fn) => { fn(); return 0; };
globalThis.document = {
  createElement: (tag) => new El(tag), body: new El('body'), activeElement: null, hidden: false,
  hasFocus: () => true, documentElement: new El('html'), querySelector: () => null,
};
const lines = (el) => el.children.map((c) => c.textContent);
const tick = () => new Promise((r) => setTimeout(r, 0));
"""


def test_store_isolates_a_throwing_listener_and_reports_it():
    """One listener that throws (a render bug) neither starves the other subscribers nor aborts the caller after
    `set` (snapshot application renders the transcript after it); the error is reported on the console."""
    _run("export { Store } from './src/store.ts';", r"""
const reported = [];
console.error = (...args) => reported.push(args);
const store = new ui.Store({ a: 1 });
const seen = [];
store.subscribe((s) => s.a, () => { throw new Error('listener boom'); });
store.subscribe((s) => s.a, (a) => seen.push(a));
store.set({ a: 2 });                         // does not throw
assert.deepEqual(seen, [2]);
assert.equal(reported.length, 1);
assert.match(String(reported[0].at(-1)), /listener boom/);
store.batch(() => store.set({ a: 3 }));
assert.deepEqual(seen, [2, 3]);
assert.equal(reported.length, 2);
""")


def test_search_jump_waits_for_one_room_change_and_never_jumps_later():
    """A cross-room jump waits only for its own switch: a newer jump, a switch elsewhere or a failed load
    cancels it (no subscription left), so opening that room by hand later never steals scroll and focus."""
    _run("export { jumpTo } from './src/search.ts'; export { D, H, S, ST, store, setStatusError } from './src/state.ts';",
         _BROWSER_FAKE + r"""
const msgs = new Map([7, 9, 10].map((seq) => [seq, new El('div')]));
ui.D.elHistoryZone = { querySelector: (sel) => msgs.get(Number(/data-seq="(\d+)"/.exec(sel)[1])) || null };
const follow = [];
ui.S.scrollCtrl = { setFollowing: (f) => follow.push(f) };
const switches = [];
ui.H.switchRoom = (id) => { switches.push(id); ui.S.desiredRoomId = id; };
const open = (id) => { ui.S.desiredRoomId = id; ui.store.set({ currentRoom: { room_id: id, title: id, seat_configs: [] } }); };
const hit = (room_id, seq) => ({ room_id, seq, room_title: room_id, author_seat: 'codex', created_at: 0, snippet: '' });
const subs = () => ui.store.subs.size;
open('A');
const base = subs();
const focused = () => document.activeElement === null ? null : [...msgs].find(([, el]) => el === document.activeElement)?.[0];

// Same room: revealed at once, no subscription.
ui.jumpTo(hit('A', 10));
assert.equal(focused(), 10);
assert.deepEqual(follow, [false]);
assert.equal(subs(), base);
document.activeElement = null;
follow.length = 0;

// 1. The switch fails (load error): the jump is dropped; opening B by hand later does not jump.
ui.jumpTo(hit('B', 7));
assert.deepEqual(switches, ['B']);
assert.equal(subs(), base + 1);
ui.setStatusError('network down', 'poll');
assert.equal(subs(), base);
ui.store.set({ statusError: '', statusErrorSource: '' });
open('B');
assert.equal(focused(), null);
assert.deepEqual(follow, []);

// 2. The user moves on to another room before the switch lands.
open('A');
ui.jumpTo(hit('B', 7));
open('C');
assert.equal(subs(), base);
open('B');
assert.equal(focused(), null);

// 3. Several jumps: only the latest waits (one subscription), and it jumps once.
open('A');
ui.jumpTo(hit('B', 7));
ui.jumpTo(hit('D', 9));
assert.equal(subs(), base + 1);
open('D');
assert.equal(focused(), 9);
assert.deepEqual(follow, [false]);
assert.equal(subs(), base);
document.activeElement = null;
open('B');
assert.equal(focused(), null);

// 4. A snapshot of the target room that is no longer the desired one (user clicked elsewhere) does not jump.
open('A');
ui.jumpTo(hit('B', 7));
ui.S.desiredRoomId = 'C';
ui.store.set({ currentRoom: { room_id: 'B', title: 'B', seat_configs: [] } });
assert.equal(focused(), null);
assert.equal(subs(), base);
""")


def test_live_region_and_toasts_coalesce_the_notices_of_one_snapshot():
    """One applied snapshot announces its notices, replies and seat transitions together: the screen reader hears
    all of them in one update, "waiting for your decision" first; two approvals show two toasts."""
    _run("export { applySnapshot } from './src/actions.ts'; export { bindNotifications } from './src/notify.ts';"
         " export { announce } from './src/utils.ts'; export { D, H, S } from './src/state.ts';"
         " export { setLocale } from './src/i18n.ts';", _BROWSER_FAKE + r"""
ui.setLocale('en', false);
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ structuredContent: {} }) });
ui.S.transportMode = 'http';
const live = new El('div');
ui.D.elLiveRegion = live;
ui.D.elComposerTa = new El('textarea');
for (const k of ['elCanvas', 'elProviderSlot', 'elHeader', 'elEmptyZone']) ui.D[k] = new El('div');
for (const k of ['mountShell', 'updateShellLocale', 'relayoutHistory', 'closeSlashPopup', 'resetHistoryDOM',
                 'appendCommittedEvents', 'updateSidebar', 'updateHeader', 'updateProviderPanel', 'updateMentionBar',
                 'updateAttachmentBar', 'updateComposerActions', 'syncAutopilotPauseCards']) ui.H[k] = () => {};
// The live zone announces seat transitions after the transcript (same `announce`, same order as the real one).
let transitions = [];
ui.H.reconcileLiveZone = () => transitions.forEach((text) => ui.announce(text, 'seatStatus'));
ui.bindNotifications();
const room = { room_id: 'A', title: 'Room A', layout: 'stream', seat_configs: [] };
const run = (seats) => ({ run_id: 'r1', status: 'running', seat_states: seats });
const ev = (seq, seat) => ({ seq, event_id: `e${seq}`, author_seat: seat, kind: 'proposal', content: 'hi', created_at: 0, metadata: {} });
const approval = (id, seat) => ({ interaction_id: id, kind: 'approval', status: 'pending', seat_handle: seat, room_id: 'A' });
const apply = (snap) => ui.applySnapshot({ room: { ...room }, rooms: [room], ...snap }, 'poll');

apply({ events: [ev(1, 'user')], active_runs: [run({ codex: { status: 'running' } })] });
await tick();
// A reply lands, claude starts, two approvals wait: everything is read, the decisions first.
transitions = ['@claude: Running'];
apply({ incremental: true, events: [ev(2, 'codex')], active_runs: [run({ claude: { status: 'running' } })],
        pending_interactions: [approval('i1', 'claude'), approval('i2', 'gemini')] });
assert.deepEqual(lines(live), []);           // coalesced: one update after the snapshot
await tick();
assert.deepEqual(lines(live), ['@claude is waiting for your decision in Room A',
                               '@gemini is waiting for your decision in Room A',
                               'New reply from @codex', '@claude: Running']);
assert.deepEqual(lines(ui.D.elToast), ['@claude is waiting for your decision in Room A',
                                       '@gemini is waiting for your decision in Room A']);
// The turn ends with the last reply: "turn finished" before the reply; the same toasts are not repeated.
transitions = [];
apply({ incremental: true, events: [ev(3, 'claude')], active_runs: [],
        pending_interactions: [approval('i1', 'claude'), approval('i2', 'gemini')] });
await tick();
assert.deepEqual(lines(live), ['Turn finished: Room A', 'New reply from @claude']);
assert.equal(lines(ui.D.elToast).length, 2);
// The same text again is still announced (changed by a no-break space).
ui.announce('Turn finished: Room A', 'turnEnd');
ui.announce('New reply from @claude', 'reply');
await tick();
assert.deepEqual(lines(live), ['Turn finished: Room A\u00a0', 'New reply from @claude']);
// A question can arrive with its reply or on the next poll. Keep the decision audible in either case.
const prefix = 'x'.repeat(240);
const pause = { ...ev(5, 'user'), kind: 'system_note', content: prefix,
                metadata: { autopilot: true, autopilot_event: 'stop_andon', reason_code: 'need_human' } };
apply({ incremental: true, events: [ev(4, 'codex'), { ...pause, display_content: prefix + ' Choose A or B?' }], active_runs: [] });
await tick();
assert.ok(lines(live)[0].includes('Choose A or B?'));
assert.ok(lines(live).includes('New reply from @codex'));
apply({ incremental: true, events: [{ ...pause, seq: 6, event_id: 'e6', content: prefix + ' Approve the export?' }], active_runs: [] });
await tick();
assert.ok(lines(live)[0].includes('Approve the export?'));
apply({ incremental: true, events: [{ ...pause, seq: 7, event_id: 'e7', content: 'start ' + 'x'.repeat(4000) + ' Final decision?' }], active_runs: [] });
await tick();
assert.ok(lines(live)[0].includes('start ') && lines(live)[0].includes('Final decision?'));
assert.ok(lines(live)[0].length < 1100);
process.exit(0);   // the applied snapshots scheduled the next poll
""")


def test_toasts_stack_by_key_and_expire_one_by_one():
    _run("export { showToast } from './src/utils.ts'; export { D } from './src/state.ts';", _BROWSER_FAKE + r"""
const timers = [];
globalThis.setTimeout = (fn, ms) => timers.push({ fn, ms }) - 1;
globalThis.clearTimeout = (id) => { if (timers[id]) timers[id].fn = () => {}; };
ui.showToast('Exporting… 0%', 'roomio');
ui.showToast('Exporting… 50%', 'roomio');    // progress updates its own line
ui.showToast('@a is waiting');
ui.showToast('@b is waiting');
assert.deepEqual(lines(ui.D.elToast), ['Exporting… 50%', '@a is waiting', '@b is waiting']);
assert.ok(ui.D.elToast.classList.contains('visible'));
ui.showToast('@c is waiting');               // at most three: the oldest goes
assert.deepEqual(lines(ui.D.elToast), ['@a is waiting', '@b is waiting', '@c is waiting']);
timers.forEach((t) => t.fn());
assert.ok(!ui.D.elToast.classList.contains('visible'));
""")


def test_system_notifications_only_when_the_page_is_hidden():
    """A visible page without focus (the app in an MCP host's iframe while the user types in the host) gets the
    in-app notice only; a hidden page also gets the system notification."""
    _run("export { bindNotifications, toggleBrowserNotifications } from './src/notify.ts';"
         " export { store } from './src/state.ts'; export { setLocale } from './src/i18n.ts';", _BROWSER_FAKE + r"""
ui.setLocale('en', false);
const shown = [];
globalThis.Notification = class { static permission = 'granted'; constructor(title, opts) { shown.push(opts.body); } };
assert.equal(await ui.toggleBrowserNotifications(), true);
ui.bindNotifications();
const room = { room_id: 'A', title: 'Room A', seat_configs: [] };
const waiting = (id) => ({ interaction_id: id, kind: 'approval', status: 'pending', seat_handle: 'codex', room_id: 'A' });
ui.store.set({ currentRoom: room, pendingInteractions: [] });
document.hasFocus = () => false;
ui.store.set({ pendingInteractions: [waiting('i1')] });
assert.deepEqual(shown, []);
document.hidden = true;
ui.store.set({ pendingInteractions: [waiting('i1'), waiting('i2')] });
assert.deepEqual(shown, ['@codex is waiting for your decision in Room A']);
""")


def test_read_only_dispatch_keeps_the_action_error_and_sends_no_retry_identity():
    """`search` and `export_room_chunk` are queries: no client request id or retry key, no `request_status`
    recovery, and an action error on screen survives them; a real action still clears it."""
    _run("export { dispatch } from './src/actions.ts'; export { S, ST, store, setStatusError } from './src/state.ts';",
         _BROWSER_FAKE + r"""
const sent = [];
let reply = { structuredContent: { hits: [], has_more: false } };
globalThis.fetch = async (_url, init) => { sent.push(JSON.parse(init.body)); return { ok: true, status: 200, json: async () => reply }; };
const stored = [];
globalThis.sessionStorage = { getItem: () => null, setItem: (k) => stored.push(k), removeItem: () => {} };
ui.S.transportMode = 'http';
ui.store.set({ currentRoom: { room_id: 'A', title: 'A', seat_configs: [] } });
ui.setStatusError('Send failed', 'action');
const page = await ui.dispatch({ action: 'search', query: 'needle', limit: 20, offset: 0 });
assert.deepEqual(page, { hits: [], has_more: false });
await ui.dispatch({ action: 'export_room_chunk', room_id: 'A', byte_offset: 0, chunk_bytes: 1024 });
assert.equal(ui.ST.statusError, 'Send failed');
assert.deepEqual(sent.map((b) => [b.arguments.action, 'client_request_id' in b.arguments]),
                 [['search', false], ['export_room_chunk', false]]);
assert.deepEqual(stored, []);
// A refused query throws its error; no request_status follow-up.
reply = { structuredContent: { error: 'bad query' } };
await assert.rejects(ui.dispatch({ action: 'search', query: '"' }), /bad query/);
assert.equal(sent.length, 3);
assert.equal(ui.ST.statusError, 'Send failed');
// A state-changing action keeps its journal identity and clears the action error.
reply = { structuredContent: { ok: true } };
await ui.dispatch({ action: 'set_locale', locale: 'en' });
assert.ok(sent.at(-1).arguments.client_request_id);
assert.equal(ui.ST.statusError, '');
""")


def test_export_reports_a_download_the_host_refused_or_cancelled():
    _run("export { exportRoom } from './src/room_io_ui.ts'; export { app, D, H, S, ST, store } from './src/state.ts';"
         " export { setLocale } from './src/i18n.ts';", _BROWSER_FAKE + r"""
import { createHash } from 'node:crypto';
ui.setLocale('en', false);
const doc = Buffer.from('{"format":"concile.room"}');
ui.H.dispatch = async () => ({ exported_at: 1, byte_offset: 0, chunk_length: doc.length, total_bytes: doc.length,
  sha256: createHash('sha256').update(doc).digest('hex'), chunk_base64: doc.toString('base64'), next_offset: null,
  filename: 'concile-room-A.json' });
ui.S.transportMode = 'mcp';
ui.app.getHostCapabilities = () => ({ downloadFile: {} });
const toast = () => lines(ui.D.elToast).join(' | ');
for (const [answer, error] of [
  [async () => ({ isError: true }), 'Export not saved: the host refused or cancelled the download.'],
  [async () => { throw new Error('User cancelled the save dialog'); }, 'User cancelled the save dialog'],
]) {
  ui.store.set({ statusError: '', statusErrorSource: '' });
  ui.app.downloadFile = answer;
  await ui.exportRoom('A');
  assert.equal(ui.ST.statusError, error);
  assert.doesNotMatch(toast(), /exported/);
}
ui.app.downloadFile = async () => ({});
ui.store.set({ statusError: '', statusErrorSource: '' });
await ui.exportRoom('A');
assert.equal(ui.ST.statusError, '');
assert.match(toast(), /Chat exported \(1 KiB\)/);

const sent = [];
ui.H.dispatch = async (args) => {
  sent.push(args);
  return { exported_at: 2, byte_offset: 0, chunk_length: doc.length, total_bytes: doc.length,
    sha256: createHash('sha256').update(doc).digest('hex'), chunk_base64: doc.toString('base64'), next_offset: null,
    filename: 'concile-team-A.json' };
};
const downloaded = [];
ui.app.downloadFile = async (req) => { downloaded.push(req); return {}; };
await ui.exportRoom('A', false);
assert.equal(sent.at(-1).include_history, false);
assert.equal(downloaded.at(-1).contents[0].resource.uri, 'file:///concile-team-A.json');
""")


def test_search_shortcut_leaves_ctrl_k_to_text_fields_on_apple_platforms():
    _run("export { isSearchShortcut } from './src/search.ts';", r"""
const key = (over) => ({ key: 'k', ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...over });
assert.equal(ui.isSearchShortcut(key({ metaKey: true }), true), true);
assert.equal(ui.isSearchShortcut(key({ ctrlKey: true }), true), false);   // Emacs kill-line in the composer
assert.equal(ui.isSearchShortcut(key({ ctrlKey: true }), false), true);
assert.equal(ui.isSearchShortcut(key({ metaKey: true }), false), false);
assert.equal(ui.isSearchShortcut(key({ key: 'K', metaKey: true }), true), true);
assert.equal(ui.isSearchShortcut(key({ metaKey: true, shiftKey: true }), true), false);
""")


def test_room_stop_cancels_only_unsent_work_in_that_room():
    _run("export { dispatch } from './src/actions.ts'; export { S, store } from './src/state.ts';",
         _BROWSER_FAKE + r"""
const sent = [];
let release;
const saving = new Promise(resolve => { release = resolve; });
globalThis.fetch = async (_url, init) => {
  const { action, room_id, prompt } = JSON.parse(init.body).arguments;
  sent.push([action, room_id, prompt]);
  if (action === 'update_seats') await saving;
  return {ok: true, status: 200, json: async () => ({structuredContent: {ok: true}})};
};
ui.S.transportMode = 'http';
ui.store.set({currentRoom: {room_id: 'A', seat_configs: []}});
const send = (room_id, prompt) => ui.dispatch({action: 'send', room_id, prompt});
const edit = ui.dispatch({action: 'update_seats', room_id: 'A', seat_configs: []});
const first = send('A', 'cancel me');
const discuss = ui.dispatch({action: 'discuss', room_id: 'A'});
const other = send('B', 'other room');
await ui.dispatch({action: 'stop_run', room_id: 'A', run_id: 'old', seat_handle: 's'});
const cancelled = Promise.all([assert.rejects(first), assert.rejects(discuss)]);
await ui.dispatch({action: 'stop_run', room_id: 'A'});
release();
await Promise.all([edit, other, cancelled]);
await send('A', 'fresh');
assert.deepEqual(sent.filter(([a]) => ['send', 'discuss'].includes(a)), [
  ['send', 'B', 'other room'], ['send', 'A', 'fresh'],
]);
const again = send('A', 'after seat stop');
await ui.dispatch({action: 'stop_run', room_id: 'A', run_id: 'old', seat_handle: 's'});
await again;
assert.ok(sent.some(([, , prompt]) => prompt === 'after seat stop'));
const superseded = assert.rejects(send('A', 'before slash stop'));
await send('A', '/stop');
await superseded;
assert.equal(sent.at(-1)[2], '/stop');
const preserved = send('A', 'before targeted stop');
await send('A', '/stop @s');
await preserved;
assert.ok(sent.some(([, , prompt]) => prompt === 'before targeted stop'));
""")
