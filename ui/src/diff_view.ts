/**
 * Diff viewer of the worktree patch preview (plan 5E): per-file sections that collapse (`<details>`), an
 * inline / side-by-side toggle and a large-diff guard.
 *
 * Guard: a file with more than `LARGE_FILE_LINES` lines or `LARGE_FILE_CHARS` characters starts collapsed
 * and its rows are only built when it is opened; a file beyond `PLAIN_FILE_LINES` lines is shown as plain
 * text even in side-by-side mode (no per-row table). The whole-patch character clip stays the review gate in
 * `banners.ts`; a file collapsed by the guard counts as reviewed only once it was opened.
 *
 * Every line is set as text; the patch is never parsed as HTML.
 */
import { t } from './i18n';
import { mk } from './utils';

export const LARGE_FILE_LINES = 400;
export const LARGE_FILE_CHARS = 64 * 1024;
export const PLAIN_FILE_LINES = 3000;

export type DiffLineKind = 'meta' | 'hunk' | 'ctx' | 'add' | 'del' | 'note';

export interface DiffLine {
  kind: DiffLineKind;
  text: string;
  oldNo?: number;
  newNo?: number;
}

export interface DiffFileView {
  /** `b/` path of the `diff --git` line; empty for text before the first file (a stat or a preamble). */
  path: string;
  lines: DiffLine[];
  adds: number;
  dels: number;
  chars: number;
  large: boolean;
}

export interface SplitRow {
  kind: 'meta' | 'hunk' | 'pair';
  left?: DiffLine;
  right?: DiffLine;
  text?: string;
}

const HUNK_RE = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;
const GIT_ESCAPES: Record<string, string> = { a: '\x07', b: '\b', t: '\t', n: '\n', v: '\v', f: '\f', r: '\r' };

/** Decodes a git path token: C-quoted (`"a/\303\244 x"`) or plain, without `a/`/`b/` prefix or trailing tab. */
export function gitPath(raw: string): string {
  let p = raw.replace(/\t$/, '');
  if (/^".+"$/.test(p)) {
    p = p.slice(1, -1).replace(/\\([0-7]{3}|.)/g, (_m, e: string) =>
      e.length > 1 ? String.fromCharCode(parseInt(e, 8)) : GIT_ESCAPES[e] ?? e);
    try {
      // Octal escapes are UTF-8 bytes; already-decoded non-Latin-1 chars mean quotePath=false.
      if (!/[^\x00-\xff]/.test(p)) {
        p = new TextDecoder('utf-8', { fatal: true }).decode(Uint8Array.from(p, (c) => c.charCodeAt(0)));
      }
    } catch {
      // Not valid UTF-8: keep the byte-per-char form, which still shows every escaped byte.
    }
  }
  return p.replace(/^[ab]\//, '');
}

/** The `b/` path of a `diff --git` line (unquoted `a/X b/X` is symmetric; renames are fixed by `+++`). */
export function diffGitPath(line: string): string {
  const rest = line.slice('diff --git '.length);
  return gitPath(/"(?:[^"\\]|\\.)*"$/.exec(rest)?.[0] ?? rest.slice(Math.floor(rest.length / 2) + 1));
}

/**
 * Splits a unified git patch into files with numbered lines. Joining every file's line texts with `\n`
 * (files with `\n` too) gives `text` back unchanged, so a clipped patch is shown exactly as clipped.
 */
export function parseUnifiedDiff(text: string): DiffFileView[] {
  const files: DiffFileView[] = [];
  let cur: DiffFileView | null = null;
  let inHunk = false;
  let oldNo = 0;
  let newNo = 0;
  const lines = text.split('\n');
  for (const line of lines) {
    if (line.startsWith('diff --git ') || !cur) {
      cur = { path: line.startsWith('diff --git ') ? diffGitPath(line) : '', lines: [], adds: 0, dels: 0, chars: 0, large: false };
      files.push(cur);
      inHunk = false;
    }
    cur.chars += line.length + 1;
    const hunk = HUNK_RE.exec(line);
    if (hunk) {
      inHunk = true;
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[2]);
      cur.lines.push({ kind: 'hunk', text: line });
    } else if (!inHunk) {
      if (cur.path && line.startsWith('+++ ') && line !== '+++ /dev/null') cur.path = gitPath(line.slice(4));
      cur.lines.push({ kind: 'meta', text: line });
    } else if (line.startsWith('+')) {
      cur.adds += 1;
      cur.lines.push({ kind: 'add', text: line, newNo: newNo++ });
    } else if (line.startsWith('-')) {
      cur.dels += 1;
      cur.lines.push({ kind: 'del', text: line, oldNo: oldNo++ });
    } else if (line.startsWith('\\')) {
      cur.lines.push({ kind: 'note', text: line });
    } else {
      cur.lines.push({ kind: 'ctx', text: line, oldNo: oldNo++, newNo: newNo++ });
    }
  }
  for (const f of files) f.large = f.lines.length > LARGE_FILE_LINES || f.chars > LARGE_FILE_CHARS;
  return files;
}

/** Side-by-side rows: context on both sides; a run of removals pairs row by row with the additions after it. */
export function splitRows(lines: readonly DiffLine[]): SplitRow[] {
  const rows: SplitRow[] = [];
  let dels: DiffLine[] = [];
  let adds: DiffLine[] = [];
  const flush = () => {
    for (let i = 0; i < Math.max(dels.length, adds.length); i++) rows.push({ kind: 'pair', left: dels[i], right: adds[i] });
    dels = [];
    adds = [];
  };
  for (const line of lines) {
    if (line.kind === 'del') {
      if (adds.length) flush();
      dels.push(line);
    } else if (line.kind === 'add') {
      adds.push(line);
    } else {
      flush();
      if (line.kind === 'ctx') rows.push({ kind: 'pair', left: line, right: line });
      else if (line.kind === 'note') rows.push({ kind: 'pair', left: line, right: line });
      else rows.push({ kind: line.kind, text: line.text });
    }
  }
  flush();
  return rows;
}

export type DiffMode = 'inline' | 'split';

export interface DiffViewState {
  mode: DiffMode;
  /** Indices of files the user collapsed or expanded against their default (guard: large files start closed). */
  toggled: Set<number>;
  /** Indices of guard-collapsed files that were opened at least once (their content was on screen). */
  opened: Set<number>;
}

const MODE_KEY = 'concile.diffMode';

export function readDiffMode(): DiffMode {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(MODE_KEY) === 'split' ? 'split' : 'inline';
  } catch {
    return 'inline'; // storage blocked (sandboxed iframe): the default mode
  }
}

function writeDiffMode(mode: DiffMode): void {
  try {
    localStorage.setItem(MODE_KEY, mode);
  } catch {
    // Storage blocked: the choice holds for this page only.
  }
}

export function isOpen(file: DiffFileView, index: number, state: DiffViewState): boolean {
  // Default: open, except files the guard collapses; `toggled` marks a deviation from that default.
  return file.large === state.toggled.has(index);
}

/** Guard-collapsed files never opened: the patch is not fully reviewed while any remains. */
export function unopenedLargeFiles(files: readonly DiffFileView[], state: DiffViewState): number {
  return files.filter((f, i) => f.large && !state.opened.has(i)).length;
}

function lineSpan(line: DiffLine): HTMLSpanElement {
  return mk('span', `dl ${line.kind}`, line.text);
}

function renderInline(file: DiffFileView): HTMLPreElement {
  const pre = mk('pre', 'diff-inline');
  file.lines.forEach((line, i) => {
    pre.appendChild(lineSpan(line));
    if (i < file.lines.length - 1) pre.append('\n');
  });
  return pre;
}

function renderSplit(file: DiffFileView): HTMLTableElement {
  const table = mk('table', 'diff-split');
  const body = table.createTBody();
  const no = (n?: number) => mk('td', 'ln', n === undefined ? '' : String(n));
  for (const row of splitRows(file.lines)) {
    const tr = mk('tr', `row ${row.kind}`);
    if (row.kind !== 'pair') {
      const td = mk('td', `code ${row.kind}`, row.text ?? '');
      td.colSpan = 4;
      tr.appendChild(td);
    } else {
      tr.append(
        no(row.left?.oldNo), mk('td', `code ${row.left?.kind ?? 'empty'}`, row.left?.text ?? ''),
        no(row.right?.newNo), mk('td', `code ${row.right?.kind ?? 'empty'}`, row.right?.text ?? ''),
      );
    }
    body.appendChild(tr);
  }
  return table;
}

function renderBody(file: DiffFileView, mode: DiffMode): HTMLElement {
  // Very long files stay plain text: a per-row table of thousands of rows is not reviewable anyway.
  return mode === 'split' && file.lines.length <= PLAIN_FILE_LINES ? renderSplit(file) : renderInline(file);
}

/**
 * Renders `files` (`parseUnifiedDiff` of the text the review gate let through). `onChange` runs after a change that affects the
 * review gate or needs a re-render (mode switch, collapse all, first opening of a guard-collapsed file).
 */
export function renderDiffView(files: readonly DiffFileView[], state: DiffViewState, onChange: () => void): HTMLDivElement {
  const view = mk('div', 'diff-view');
  const bar = mk('div', 'diff-toolbar');
  const modes = mk('div', 'seg');
  modes.setAttribute('role', 'group');
  modes.setAttribute('aria-label', t('diff.mode'));
  for (const [mode, label] of [['inline', t('diff.inline')], ['split', t('diff.split')]] as const) {
    const b = mk('button', state.mode === mode ? 'active' : '', label);
    b.setAttribute('aria-pressed', String(state.mode === mode));
    b.onclick = () => {
      if (state.mode === mode) return;
      state.mode = mode;
      writeDiffMode(mode);
      onChange();
    };
    modes.appendChild(b);
  }
  bar.appendChild(modes);
  const real = files.filter((f) => f.path);
  if (real.length > 1) {
    const anyOpen = files.some((f, i) => f.path && isOpen(f, i, state));
    const all = mk('button', 'btn btn-xs', anyOpen ? t('diff.collapseAll') : t('diff.expandAll'));
    all.onclick = () => {
      files.forEach((f, i) => {
        if (!f.path) return;
        // Target state: everything closed when something is open, else everything open.
        const wantOpen = !anyOpen;
        if (wantOpen === f.large) state.toggled.add(i);
        else state.toggled.delete(i);
        if (wantOpen && f.large) state.opened.add(i);
      });
      onChange();
    };
    bar.appendChild(all);
  }
  const hidden = unopenedLargeFiles(files, state);
  if (hidden) bar.appendChild(mk('span', 'interaction-kv-pill warn', t('diff.largeCollapsed', { count: hidden })));
  view.appendChild(bar);

  files.forEach((file, i) => {
    if (!file.path) {
      // Text before the first file (stat or preamble): always shown, never collapsible.
      view.appendChild(renderInline(file));
      return;
    }
    const details = mk('details', `diff-file${file.large ? ' large' : ''}`);
    const summary = mk('summary', 'diff-file-head');
    summary.append(
      mk('code', 'diff-file-path', file.path),
      mk('span', 'diff-count add', `+${file.adds}`),
      mk('span', 'diff-count del', `−${file.dels}`),
    );
    if (file.large) summary.appendChild(mk('span', 'interaction-kv-pill warn', t('diff.largeFile', { lines: file.lines.length })));
    details.appendChild(summary);
    const open = isOpen(file, i, state);
    details.open = open;
    let built = open;
    if (open) details.appendChild(renderBody(file, state.mode));
    details.addEventListener('toggle', () => {
      if (details.open === isOpen(file, i, state)) return;
      if (details.open === file.large) state.toggled.add(i);
      else state.toggled.delete(i);
      if (!details.open) return;
      // Built on first opening (guard), so a collapsed large file costs no DOM.
      if (!built) {
        built = true;
        details.appendChild(renderBody(file, state.mode));
      }
      if (file.large && !state.opened.has(i)) {
        state.opened.add(i);
        onChange();
      }
    });
    view.appendChild(details);
  });
  return view;
}
