"""Worktree patch preview (P0-4): file list with risk highlighting, truncation banner, Apply gating
(including the 5E diff viewer's large-file guard).

Runs `ui/src/banners.ts` under Node via esbuild with a minimal fake DOM, so the real render path
(`updateBanners`) is exercised: Apply stays disabled until the whole patch is on screen, and a
server-truncated patch can only be applied through the explicit two-click "apply anyway" path.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_DIR = REPO_ROOT / "ui"
NODE_BIN = shutil.which("node")
ESBUILD_DIR = UI_DIR / "node_modules" / "esbuild"

NODE_SCRIPT = r"""
import assert from 'node:assert/strict';
import esbuild from 'esbuild';

const built = await esbuild.build({
  stdin: {
    contents: `
      export * from './src/banners.ts';
      export { D, H, S, ST, store } from './src/state.ts';
      export { setLocale } from './src/i18n.ts';
    `,
    resolveDir: process.cwd(),
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  platform: 'node',
  write: false,
});
const mod = await import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
const { parsePatchFiles, patchFileRisks, patchReviewGate, PATCH_PREVIEW_CHARS } = mod;
const { refreshBanners, D, H, ST, store, setLocale } = mod;

// ---------------------------------------------------------------- parser + risk highlighting
const patch = [
  'diff --git a/run.sh b/run.sh', 'old mode 100644', 'new mode 100755',
  'diff --git a/link b/link', 'new file mode 120000', 'index 0000000..abc', '--- /dev/null', '+++ b/link',
  '@@ -0,0 +1 @@', '+/etc/passwd', '\\ No newline at end of file',
  'diff --git a/.github/workflows/ci.yml b/.github/workflows/release.yml', 'similarity index 90%',
  'rename from .github/workflows/ci.yml', 'rename to .github/workflows/release.yml', 'index 111..222 100644',
  '--- a/.github/workflows/ci.yml', '+++ b/.github/workflows/release.yml', '@@ -1,3 +1,3 @@',
  // Hunk content can never spoof headers: these are a removed and an added content line.
  '--- a/spoof.txt', '+++ b/spoof.txt', ' context',
  'diff --git a/.env b/.env', 'new file mode 100644', 'index 0000000..def', '--- /dev/null', '+++ b/.env',
  '@@ -0,0 +1 @@', '+X=1',
  'diff --git a/gone.sh b/gone.sh', 'deleted file mode 100755', 'index abc..0000000', '--- a/gone.sh',
  '+++ /dev/null', '@@ -1 +0,0 @@', '-x',
  'diff --git a/img.png b/img.png', 'new file mode 100644', 'index 0000000..123',
  'GIT binary patch', 'literal 3', 'zcmZ>',
  'diff --git "a/\\303\\244 x.txt" "b/\\303\\244 x.txt"', 'index 1..2 100644', '--- "a/\\303\\244 x.txt"',
  '+++ "b/\\303\\244 x.txt"', '@@ -1 +1 @@', '-a', '+b',
  'diff --git a/my file.txt b/my file.txt', 'index 1..2 100755', '--- a/my file.txt\t', '+++ b/my file.txt\t',
  '@@ -1 +1 @@', '-a', '+b',
  'diff --git a/pkg/package.json b/pkg/package.json', 'index 1..2 100644', '--- a/pkg/package.json',
  '+++ b/pkg/package.json', '@@ -1 +1 @@', '-a', '+b',
].join('\n');
const files = parsePatchFiles(patch, ['run.sh', 'ä x.txt', 'later/Makefile']);
const summary = Object.fromEntries(files.map((f) => [f.path, [f.status, f.shown, patchFileRisks(f).join(',')]]));
assert.deepEqual(summary, {
  'run.sh': ['M', true, 'exec'],
  'link': ['A', true, 'symlink'],
  '.github/workflows/release.yml': ['R', true, 'ci'],
  '.env': ['A', true, 'dotfile'],
  'gone.sh': ['D', true, ''],
  'img.png': ['A', true, 'binary'],
  'ä x.txt': ['M', true, ''],
  'my file.txt': ['M', true, ''],
  'pkg/package.json': ['M', true, 'ci'],
  'later/Makefile': ['M', false, 'ci'],
});
assert.equal(files.find((f) => f.status === 'R').oldPath, '.github/workflows/ci.yml');
assert.ok(!files.some((f) => f.path === 'spoof.txt'));

const modes = parsePatchFiles([
  'diff --git a/tool b/tool', 'old mode 100755', 'new mode 100644',
  'diff --git a/vendor/lib b/vendor/lib', 'new file mode 160000', 'index 0000000..abc',
  'diff --git a/a.txt b/a.txt', 'old mode 120000', 'new mode 100644',
  'diff --git a/docs/.config/x.toml b/docs/.config/x.toml', 'index 1..2 120000',
].join('\n'));
assert.deepEqual(modes.map((f) => patchFileRisks(f).join(',')), ['mode', 'mode', 'mode', 'dotfile,symlink']);
// A renamed-away CI file (disabling a pipeline) is still flagged via its old path.
assert.deepEqual(patchFileRisks({ path: 'docs/old.yml', oldPath: '.gitlab-ci.yml', status: 'R', shown: true }), ['ci']);
for (const p of ['.circleci/config.yml', 'Jenkinsfile', '.husky/pre-commit', '.pre-commit-config.yaml',
                 'GNUmakefile', 'setup.py', 'pyproject.toml', 'tests/conftest.py', 'Dockerfile', '.envrc',
                 '.gitmodules', '.vscode/tasks.json']) {
  assert.deepEqual(patchFileRisks({ path: p, status: 'M', shown: true }), ['ci'], p);
}
assert.deepEqual(patchFileRisks({ path: 'src/makefile_utils.py', status: 'M', shown: true }), []);

// ---------------------------------------------------------------- review gate
const SERVER_MARK = '\n... [truncated 1234 chars]';
assert.deepEqual(patchReviewGate('x'.repeat(10), false),
  { shown: 10, total: 10, complete: true, clipped: false, reviewed: true });
const long = 'x'.repeat(PATCH_PREVIEW_CHARS + 500);
assert.deepEqual(patchReviewGate(long, false),
  { shown: PATCH_PREVIEW_CHARS, total: long.length, complete: true, clipped: true, reviewed: false });
assert.equal(patchReviewGate(long, true).reviewed, true);
assert.equal(patchReviewGate('x' + SERVER_MARK, true).reviewed, false);
assert.equal(patchReviewGate('x' + SERVER_MARK, true).complete, false);
assert.equal(patchReviewGate('', false).complete, false);

// ---------------------------------------------------------------- render path with fake DOM
class El {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), children: [], _t: '', className: '', style: {}, dataset: {},
                          title: '', disabled: false, type: '', onclick: null });
  }
  append(...xs) {
    for (const x of xs) this.children.push(typeof x === 'string' ? { textContent: x, children: [] } : x);
  }
  appendChild(x) { this.children.push(x); return x; }
  get textContent() { return this._t + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this._t = String(v); this.children = []; }
  set innerHTML(v) { this._t = String(v); this.children = []; }
  setAttribute() {}
  addEventListener(type, fn) { (this.listeners ||= {})[type] = fn; }
  contains(n) { return n === this || this.children.some((c) => c.contains?.(n)); }
}
globalThis.document = { createElement: (tag) => new El(tag), activeElement: null };
const all = (el) => [el, ...(el.children || []).flatMap(all)];
const slot = new El('div');
D.elBannerSlot = slot;
const calls = [];
H.dispatch = async (args) => { calls.push(args); return {}; };
H.handleActionError = (err) => { throw err; };
store.set({ currentRoom: { room_id: 'r1', seat_configs: [] } });
store.set({ roomWorktrees: [{ room_id: 'r1', seat_handle: 'codex', changed_files: ['pkg/package.json'], clean: false }] });

const buttons = () => all(slot).filter((e) => e.tagName === 'BUTTON');
const button = (label) => buttons().find((b) => b.textContent === label);
const pre = () => all(slot).find((e) => e.tagName === 'PRE');
const banner = () => all(slot).find((e) => e.className === 'banner');
const flush = () => new Promise((r) => setTimeout(r, 0));
const show = (diff_text, extra = {}) => {
  store.set({ worktreePatchPreview: {
    room_id: 'r1', seat_handle: 'codex', base_commit: 'a'.repeat(40), patch_sha256: 'b'.repeat(64),
    can_apply: true, changed_files: ['pkg/package.json'], diff_stat: '', diff_text, ...extra,
  } });
  refreshBanners();
};
const header = ['diff --git a/pkg/package.json b/pkg/package.json', 'index 1..2 100644',
  '--- a/pkg/package.json', '+++ b/pkg/package.json', '@@ -1 +1 @@', ''].join('\n');

setLocale('en', false);
// 1. Small complete patch: Apply enabled at once, no truncation banner, CI file highlighted.
show(header + '-a\n+b');
assert.equal(button('Apply this patch').disabled, false);
assert.equal(banner(), undefined);
assert.match(slot.textContent, /1 files, 1 flagged/);
assert.match(slot.textContent, /CI\/automation/);

// 2. Client-clipped patch: banner with sizes, Apply disabled until "Show all".
const big = header + '+' + 'x'.repeat(PATCH_PREVIEW_CHARS + 100);
show(big);
assert.equal(button('Apply this patch').disabled, true);
assert.equal(banner().textContent.includes(`Truncated: ${PATCH_PREVIEW_CHARS} of ${big.length} chars shown.`), true);
assert.equal(pre().textContent.length, PATCH_PREVIEW_CHARS);
assert.equal(button('Apply anyway (not fully reviewed)…'), undefined);
button('Show all').onclick();
assert.equal(pre().textContent.length, big.length);
assert.equal(banner(), undefined);
assert.equal(button('Apply this patch').disabled, false);
button('Apply this patch').onclick();
await flush();
assert.equal(calls.length, 1);
assert.deepEqual(calls[0].payload, { expected_base_commit: 'a'.repeat(40), expected_patch_sha256: 'b'.repeat(64) });
assert.equal(calls[0].subaction, 'apply_patch');
assert.equal(ST.worktreePatchPreview, null);

// 3. Server-truncated patch: never "reviewed"; apply only via arm -> confirm (Cancel in between).
const cut = big + SERVER_MARK;
show(cut, { patch_bytes_len: 50000, changed_files: ['pkg/package.json', 'later/.github/workflows/x.yml'] });
assert.match(banner().textContent, new RegExp(`Server-truncated: ${cut.length} chars of a 50000-byte patch`));
assert.match(slot.textContent, /not in preview/);
assert.equal(button('Apply this patch').disabled, true);
button('Show all').onclick();
assert.equal(button('Apply this patch').disabled, true);
assert.equal(button('Show all'), undefined);
button('Apply anyway (not fully reviewed)…').onclick();
assert.equal(calls.length, 1);
assert.ok(button('Cancel'));
const armIdx = buttons().findIndex((b) => b.textContent === 'Cancel');
assert.equal(buttons()[armIdx + 1].textContent, 'Confirm: apply 50000 unreviewed bytes');
button('Cancel').onclick();
assert.equal(button('Confirm: apply 50000 unreviewed bytes'), undefined);
button('Apply anyway (not fully reviewed)…').onclick();
button('Confirm: apply 50000 unreviewed bytes').onclick();
await flush();
assert.equal(calls.length, 2);
assert.equal(calls[1].subaction, 'apply_patch');

// 4. A fresh preview starts unreviewed and unarmed again.
show(cut, { patch_bytes_len: 50000 });
assert.ok(button('Apply anyway (not fully reviewed)…'));
assert.equal(button('Cancel'), undefined);

// 5. Not applicable (conflict): banner still visible, but no apply path at all.
show(cut, { can_apply: false, patch_bytes_len: 50000 });
assert.ok(banner());
assert.equal(button('Apply this patch'), undefined);
assert.equal(button('Apply anyway (not fully reviewed)…'), undefined);

// 6. Localized banner text.
setLocale('de', false);
show(big);
assert.match(banner().textContent, /Gekürzt: 8000 von/);
setLocale('zh-TW', false);
show(big);
assert.match(banner().textContent, /已截斷/);

// 7. Large-diff guard: a complete patch whose large file is collapsed is not reviewed until it was opened.
setLocale('en', false);
const largeBody = Array.from({ length: 450 }, (_, i) => `+l${i}`).join('\n');
show(header.replace('@@ -1 +1 @@', '@@ -0,0 +1,450 @@') + largeBody);
assert.equal(banner(), undefined);
assert.equal(button('Apply this patch').disabled, true);
assert.match(slot.textContent, /1 large files collapsed/);
const det = all(slot).find((e) => e.tagName === 'DETAILS');
assert.equal(det.open, false);
assert.equal(pre(), undefined);   // collapsed by the guard: no rows built
det.open = true;
det.listeners.toggle();           // first opening re-renders the banners through refreshBanners
assert.equal(button('Apply this patch').disabled, false);
assert.doesNotMatch(slot.textContent, /large files collapsed/);

console.log('PATCH_PREVIEW_OK');
"""


def _run_node_esm(script: str, *, timeout: int = 60) -> subprocess.CompletedProcess:
    if not (NODE_BIN and ESBUILD_DIR.exists()):
        pytest.skip("Node.js or ui/node_modules/esbuild unavailable")
    return subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        cwd=str(UI_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_patch_preview_file_list_truncation_banner_and_apply_gate() -> None:
    proc = _run_node_esm(NODE_SCRIPT)
    assert proc.returncode == 0, f"patch preview UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "PATCH_PREVIEW_OK" in proc.stdout


def test_banners_no_longer_silently_slices_patch_preview() -> None:
    src = (UI_DIR / "src" / "banners.ts").read_text(encoding="utf-8")
    assert "slice(0, 8000)" not in src
