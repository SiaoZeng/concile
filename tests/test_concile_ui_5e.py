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
