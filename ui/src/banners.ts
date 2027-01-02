import { banner } from './banner';
import {
  diffGitPath,
  gitPath,
  parseUnifiedDiff,
  readDiffMode,
  renderDiffView,
  unopenedLargeFiles,
  type DiffViewState,
} from './diff_view';
import { getLocale, t, type MessageKey } from './i18n';
import { clearStatusError, D, H, S, selectAlert, selectBannerInputs, ST, store } from './state';
import { shallowEqual } from './store';
import type { WorktreePatchPreview } from './types';
import {
  deferPanelRefreshOnBlur,
  formatHandoverStep,
  formatRemainingBudget,
  formatTargetPolicy,
  mk,
  showToast,
} from './utils';

function mkActionBtn(
  label: string,
  cls: string,
  onRun: () => Promise<unknown>,
  opts: { disabled?: boolean; title?: string; toastKey?: MessageKey; onDone?: () => void } = {},
): HTMLButtonElement {
  const btn = mk('button', `btn ${cls}`.trim(), label);
  btn.disabled = Boolean(opts.disabled);
  if (opts.title) btn.title = opts.title;
  btn.onclick = () => {
    if (!ST.currentRoom) return;
    btn.disabled = true;
    void onRun()
      .then(() => {
        if (opts.toastKey) showToast(t(opts.toastKey));
        opts.onDone?.();
      })
      .catch((err) => {
        btn.disabled = false;
        H.handleActionError(err);
      });
  };
  return btn;
}

/** Characters rendered before "Show all"; keeps the banner DOM light for large patches. */
export const PATCH_PREVIEW_CHARS = 8000;

type PreviewWithSize = WorktreePatchPreview & { patch_bytes_len?: number };

export interface PatchFileEntry {
  path: string;
  oldPath?: string;
  /** git status letter: Added, Modified, Deleted, Renamed, Copied. */
  status: 'A' | 'M' | 'D' | 'R' | 'C';
  oldMode?: string;
  newMode?: string;
  binary?: boolean;
  /** false: listed by the server (`changed_files`) but not present in the (truncated) preview text. */
  shown: boolean;
}

export type PatchRisk = 'ci' | 'dotfile' | 'exec' | 'symlink' | 'mode' | 'binary';

// Literal keys (not a template) so the i18n unused-key check and `MessageKey` typing see them; `mode` shows old→new.
const RISK_LABEL_KEYS: Record<Exclude<PatchRisk, 'mode'>, MessageKey> = {
  ci: 'worktree.risk.ci',
  dotfile: 'worktree.risk.dotfile',
  exec: 'worktree.risk.exec',
  symlink: 'worktree.risk.symlink',
  binary: 'worktree.risk.binary',
};

// Paths whose content runs without a further explicit human step: CI pipelines, git-hook
// managers, package-manager/test-runner/build entry points (npm lifecycle scripts, setup.py,
// pyproject build backends, conftest.py, Makefile, Dockerfile), shell/editor auto-exec (direnv,
// VS Code tasks, devcontainers) and git metadata that redirects fetches or filters.
const CI_PATH_RE =
  /(^|\/)(\.(github|gitlab|circleci|buildkite|husky|githooks|devcontainer|vscode)\/|((\.gitlab-ci|\.travis|azure-pipelines|bitbucket-pipelines|\.drone|lefthook|\.yarnrc)\.yml|\.pre-commit-config\.yaml|Jenkinsfile|(GNU)?[Mm]akefile|package\.json|\.npmrc|setup\.py|pyproject\.toml|conftest\.py|Dockerfile|\.envrc|\.gitmodules|\.gitattributes)$)/;
// Appended by the server's `truncate_text` when `diff_text` exceeds its result budget.
const SERVER_TRUNC_RE = /\n\.\.\. \[truncated \d+ chars\]$/;
/**
 * File list from a unified git patch. Extended headers are only read between `diff --git` and the
 * first hunk/binary marker, so patch content lines (always prefixed) can never spoof them.
 * `listed` (server `changed_files`) adds files that a truncated preview does not contain.
 */
export function parsePatchFiles(text: string, listed: readonly string[] = []): PatchFileEntry[] {
  const files: PatchFileEntry[] = [];
  let cur: PatchFileEntry | null = null;
  for (const line of text.split('\n')) {
    if (line.startsWith('diff --git ')) {
      // Renames are corrected by `rename to` / `+++` below.
      files.push((cur = { path: diffGitPath(line), status: 'M', shown: true }));
      continue;
    }
    if (!cur) continue;
    if (line.startsWith('@@') || line === 'GIT binary patch' || line.startsWith('Binary files ')) {
      cur.binary = line[0] !== '@';
      cur = null; // header done: ignore content lines until the next `diff --git`
      continue;
    }
    const m = /^(old mode|new mode|deleted file mode|new file mode|rename from|rename to|copy from|copy to|index|\+\+\+) (.*)$/.exec(line);
    const v = m?.[2] ?? '';
    switch (m?.[1]) {
      case 'old mode': cur.oldMode = v; break;
      case 'new mode': cur.newMode = v; break;
      case 'deleted file mode': cur.status = 'D'; cur.oldMode = v; break;
      case 'new file mode': cur.status = 'A'; cur.newMode = v; break;
      case 'rename from':
      case 'copy from': cur.oldPath = gitPath(v); break;
      case 'rename to': cur.status = 'R'; cur.path = gitPath(v); break;
      case 'copy to': cur.status = 'C'; cur.path = gitPath(v); break;
      case 'index': {
        const mode = /\s(\d{6})$/.exec(v)?.[1];
        cur.oldMode ??= mode;
        cur.newMode ??= mode;
        break;
      }
      case '+++': if (v !== '/dev/null') cur.path = gitPath(v);
    }
  }
  const seen = new Set(files.flatMap((f) => [f.path, f.oldPath]));
  for (const p of listed) if (!seen.has(p)) files.push({ path: p, status: 'M', shown: false });
  return files;
}

export function patchFileRisks(f: PatchFileEntry): PatchRisk[] {
  const risks: PatchRisk[] = [];
  const paths = [f.path, f.oldPath || ''];
  if (paths.some((p) => CI_PATH_RE.test(p))) risks.push('ci');
  else if (paths.some((p) => /(^|\/)\./.test(p))) risks.push('dotfile');
  const nm = f.status === 'D' ? '' : f.newMode;
  if (nm === '120000') risks.push('symlink');
  else if (nm === '100755' && f.oldMode !== nm) risks.push('exec');
  else if (nm && nm !== f.oldMode && (f.oldMode || nm !== '100644')) risks.push('mode');
  if (f.binary) risks.push('binary');
  return risks;
}

export interface PatchReviewGate {
  shown: number;
  total: number;
  /** The full patch text is available client-side (not truncated by the server, not empty). */
  complete: boolean;
  /** Only the first `limit` characters are rendered. */
  clipped: boolean;
  /** The whole patch is on screen: only then is Apply enabled without the unreviewed confirmation. */
  reviewed: boolean;
}

export function patchReviewGate(diffText: string, showFull: boolean, limit = PATCH_PREVIEW_CHARS): PatchReviewGate {
  const total = diffText.length;
  const complete = total > 0 && !SERVER_TRUNC_RE.test(diffText);
  const clipped = total > limit && !showFull;
  return { shown: clipped ? limit : total, total, complete, clipped, reviewed: complete && !clipped };
}

// Review state of the preview object currently on screen; a new preview (new object) starts unreviewed.
let reviewFor: WorktreePatchPreview | null = null;
let reviewFull = false;
let reviewArmed = false;
// View state of the diff viewer; the mode is a stored preference, collapse state belongs to one preview.
const diffState: DiffViewState = { mode: readDiffMode(), toggled: new Set(), opened: new Set() };

// Content memos of the two banner slots (the store notifies on identity; equal content is not re-rendered).
let alertKey = '';
let bannerKey = '';

/** Re-renders the banners even when their content memo is unchanged (local review state changed). */
export function refreshBanners(): void {
  bannerKey = '';
  updateBanners();
}

/** Subscribes the banners to their store selectors; called once by `main.ts` after the hooks are registered. */
export function bindBanners(): () => void {
  const offAlert = store.subscribe(selectAlert, () => updateAlertBanners(), shallowEqual);
  const offBody = store.subscribe(selectBannerInputs, () => updateBanners(), shallowEqual);
  return () => { offAlert(); offBody(); };
}

/** Worktree patch preview: header pills, risk-flagged file list, truncation banner and gated Apply. */
function renderPatchPreview(activePreview: WorktreePatchPreview, wtRoomId: string): HTMLDivElement {
  const prevBox = mk('div', 'worktree-preview');
  const prevHead = mk('div', 'worktree-preview-head');
  prevHead.appendChild(mk('strong', undefined, t('worktree.previewTitle', { seat: activePreview.seat_handle })));
  if (activePreview.base_commit) prevHead.appendChild(mk('span', 'interaction-kv-pill', t('worktree.baseCommit', { commit: activePreview.base_commit.slice(0, 10) })));
  if (activePreview.patch_sha256) prevHead.appendChild(mk('span', 'interaction-kv-pill', `sha256 ${activePreview.patch_sha256.slice(0, 10)}`));
  if (typeof activePreview.can_apply === 'boolean') {
    prevHead.appendChild(mk(
      'span',
      `interaction-kv-pill ${activePreview.can_apply ? 'ok' : 'warn'}`,
      activePreview.can_apply ? t('worktree.canApplyYes') : t('worktree.canApplyNo'),
    ));
  }

  if (reviewFor !== activePreview) {
    reviewFor = activePreview;
    reviewFull = false;
    reviewArmed = false;
    diffState.toggled.clear();
    diffState.opened.clear();
  }
  const diffText = activePreview.diff_text || '';
  const gate = patchReviewGate(diffText, reviewFull);
  const diffFiles = diffText ? parseUnifiedDiff(diffText.slice(0, gate.shown)) : [];
  // Reviewed: the whole patch is rendered and every file the large-diff guard collapsed was opened once.
  const reviewed = gate.reviewed && unopenedLargeFiles(diffFiles, diffState) === 0;
  const applicable = Boolean(activePreview.can_apply && activePreview.changed_files?.length &&
    activePreview.base_commit && activePreview.patch_sha256);
  const applyBtn = (label: string, cls: string, disabled = false): HTMLButtonElement => {
    const btn = mk('button', `btn btn-xs ${cls}`, label);
    btn.disabled = disabled;
    btn.onclick = () => {
      btn.disabled = true;
      void H.dispatch({
        action: 'worktree_action', subaction: 'apply_patch', room_id: wtRoomId,
        seat_handle: activePreview.seat_handle,
        payload: { expected_base_commit: activePreview.base_commit, expected_patch_sha256: activePreview.patch_sha256 },
      }).catch(H.handleActionError).finally(() => {
        store.set({ worktreePatchPreview: null });
      });
    };
    return btn;
  };
  const stateBtn = (label: string, cls: string, onclick: () => void): HTMLButtonElement => {
    const btn = mk('button', `btn btn-xs ${cls}`.trim(), label);
    btn.onclick = () => { onclick(); refreshBanners(); };
    return btn;
  };

  // Enabled only once the whole patch is on screen; otherwise see the truncation banner below.
  if (applicable) prevHead.appendChild(applyBtn(t('worktree.confirmApply'), 'btn-primary', !reviewed));
  const closeBtn = mk('button', 'btn btn-xs', t('worktree.closePreview'));
  closeBtn.onclick = () => store.set({ worktreePatchPreview: null });
  closeBtn.style.marginLeft = 'auto';
  prevHead.appendChild(closeBtn);
  prevBox.appendChild(prevHead);

  const files = parsePatchFiles(diffText, activePreview.changed_files || []);
  if (files.length > 0) {
    // Flagged files first, so a long list cannot bury them.
    const rows = files.map((f) => ({ f, risks: patchFileRisks(f) }))
      .sort((a, b) => Number(b.risks.length > 0) - Number(a.risks.length > 0));
    const list = mk('div', 'recovery-meta', t('worktree.filesHeading', {
      count: files.length,
      flagged: rows.filter((r) => r.risks.length > 0).length,
    }));
    list.style.cssText = 'max-height:120px;overflow:auto';
    for (const { f, risks } of rows) {
      const row = mk('div');
      row.append(
        f.shown ? mk('span', 'interaction-kv-pill', f.status) : mk('span', 'interaction-kv-pill warn', t('worktree.fileNotShown')),
        ' ',
        mk('code', undefined, f.oldPath ? `${f.oldPath} → ${f.path}` : f.path),
      );
      for (const r of risks) {
        row.append(' ', mk('span', 'interaction-kv-pill warn', r === 'mode'
          ? `${f.oldMode || '∅'}→${f.newMode}`
          : t(RISK_LABEL_KEYS[r])));
      }
      list.appendChild(row);
    }
    prevBox.appendChild(list);
  }

  if (!gate.reviewed && (diffText || files.length > 0)) {
    const trunc = banner({ role: 'note' });
    trunc.style.margin = '0';
    const bytes = (activePreview as PreviewWithSize).patch_bytes_len ?? '?';
    trunc.appendChild(mk('div', undefined, gate.complete
      ? t('worktree.truncClient', { shown: gate.shown, total: gate.total })
      : t('worktree.truncServer', { shown: gate.total, bytes })));
    if (gate.clipped) trunc.appendChild(stateBtn(t('worktree.showFull'), '', () => { reviewFull = true; }));
    if (!gate.complete && applicable) {
      // Server-truncated: full review is impossible here, so applying needs two explicit clicks.
      // Cancel takes the arming button's spot, so an accidental double-click never confirms.
      trunc.append(' ', reviewArmed
        ? stateBtn(t('interaction.cancelBtn'), '', () => { reviewArmed = false; })
        : stateBtn(t('worktree.applyUnreviewed'), 'btn-danger', () => { reviewArmed = true; }));
      if (reviewArmed) trunc.append(' ', applyBtn(t('worktree.confirmUnreviewed', { bytes }), 'btn-danger'));
    }
    prevBox.appendChild(trunc);
  }

  prevBox.appendChild(diffText
    ? renderDiffView(diffFiles, diffState, refreshBanners)
    : mk('pre', 'worktree-preview-code', activePreview.diff_stat || files.map((f) => f.path).join('\n') || t('worktree.noChanges')));
  return prevBox;
}

function updateAlertBanners(): void {
  const alertSlot = D.elAlertSlot || D.elBannerSlot;
  if (!alertSlot) return; // not mounted yet: `mountShell` renders the current state
  const key = JSON.stringify([getLocale(), ST.httpAuthRequired, ST.httpAuthError, ST.statusError]);
  if (key === alertKey) return;
  alertKey = key;
  alertSlot.innerHTML = '';

  if (ST.httpAuthRequired) {
    alertSlot.appendChild(banner({
      role: 'alert',
      variant: 'error',
      title: `${t('auth.requiredTitle')}:`,
      detail: ST.httpAuthError || t('auth.requiredBody'),
      separator: ' ',
    }));
    return;
  }
  if (ST.statusError) {
    alertSlot.appendChild(banner({
      role: 'alert',
      variant: 'error',
      body: [mk('span', 'banner-text', ST.statusError)],
      dismiss: { label: t('dialog.close'), onDismiss: () => clearStatusError() },
    }));
  }
}

export function updateBanners(): void {
  // Critical auth & error alerts always render immediately into D.elAlertSlot, never suppressed by form focus.
  updateAlertBanners();
  const bodySlot = D.elInteractiveBannerSlot || D.elBannerSlot;
  if (!bodySlot) return;
  if (ST.httpAuthRequired) {
    if (bannerKey !== '__auth__') {
      bannerKey = '__auth__';
      bodySlot.innerHTML = '';
    }
    return;
  }

  const latestDissent = ST.latestRuns[0]?.dissent;
  const hasActivePreview = Boolean(
    ST.worktreePatchPreview && ST.currentRoom && ST.worktreePatchPreview.room_id === ST.currentRoom.room_id,
  );
  // O(1) fast path for normal rooms with no active interactions, workflows, worktrees, or dissent.
  if (
    !latestDissent?.detected &&
    ST.pendingInteractions.length === 0 &&
    ST.workspaceRecoveryInteractions.length === 0 &&
    ST.roomWorkflows.length === 0 &&
    ST.roomWorktrees.length === 0 &&
    !hasActivePreview
  ) {
    if (bannerKey !== '__empty__') {
      bannerKey = '__empty__';
      bodySlot.innerHTML = '';
    }
    return;
  }
  const seenRec = new Set<string>();
  const recoveryItems = [...ST.pendingInteractions, ...ST.workspaceRecoveryInteractions].filter((it) => {
    if (it.kind !== 'reconcile_confirm' || it.status !== 'pending' || seenRec.has(it.interaction_id)) return false;
    seenRec.add(it.interaction_id);
    return true;
  });
  const interactiveItems = ST.pendingInteractions.filter(
    (it) => (it.kind === 'approval' || it.kind === 'user_input') && it.status === 'pending',
  );
  const rewindItems = ST.pendingInteractions.filter((it) => it.kind === 'rewind_confirm' && it.status === 'pending');
  const handoverItems = ST.pendingInteractions.filter((it) => it.kind === 'handover_confirm' && it.status === 'pending');
  const visibleWorkflows = ST.roomWorkflows.slice(0, 4);
  const activePreview =
    ST.worktreePatchPreview && ST.currentRoom && ST.worktreePatchPreview.room_id === ST.currentRoom.room_id
      ? ST.worktreePatchPreview
      : null;

  const key = JSON.stringify({
    loc: getLocale(),
    roomId: ST.currentRoom?.room_id || '',
    enabledSeats: (ST.currentRoom?.seat_configs || []).filter((s) => s.enabled).map((s) => s.handle),
    latestDissent,
    recoveryItems: recoveryItems.map((it) => [
      it.interaction_id,
      it.room_id,
      it.payload?.source_room_title || '',
      it.scope?.goal_revision,
      it.scope?.workspace_anchor_hash,
    ]),
    interactiveItems: interactiveItems.map((it) => [it.interaction_id, it.kind, it.scope?.policy_hash]),
    rewindItems: rewindItems.map((it) => [
      it.interaction_id,
      it.payload?.target_seq,
      it.payload?.rewind_scope,
      Boolean(it.payload?.git_verified),
      it.scope?.workspace_anchor_hash,
    ]),
    handoverItems: handoverItems.map((it) => [
      it.interaction_id,
      it.scope?.goal_revision,
      it.scope?.policy_hash,
      it.payload?.target_seat,
    ]),
    workflows: visibleWorkflows.map((w) => [
      w.workflow_id,
      w.kind,
      w.status,
      w.current_step_index,
      w.builder_seat || '',
      w.verifier_seat || '',
      ST.activeRuns.some((run) => run.run_id === w.driver_run_id && run.status === 'running'),
      Array.isArray(w.steps) ? w.steps.length : 0,
      w.verifier_result?.verdict || '',
      w.verifier_result?.passed,
    ]),
    worktrees: ST.roomWorktrees.map((wt) => [
      wt.seat_handle,
      Boolean(wt.clean),
      Array.isArray(wt.changed_files) ? wt.changed_files.length : 0,
      wt.patch_sha256 || '',
      wt.test_status?.recorded_at,
      wt.test_status?.passed,
    ]),
    preview: activePreview ? [activePreview.seat_handle, activePreview.patch_sha256, activePreview.can_apply] : null,
  });
  if (key === bannerKey) return;
  if (deferPanelRefreshOnBlur(bodySlot, refreshBanners)) {
    return;
  }
  bannerKey = key;

  bodySlot.innerHTML = '';

  // Compact Workflow status strip (P2-E2)
  if (visibleWorkflows.length > 0) {
    const wfStrip = mk('div', 'workflow-strip');
    for (const wf of visibleWorkflows) {
      const pill = mk('div', 'workflow-pill');
      if (wf.objective) pill.title = wf.objective;
      const stNorm = String(wf.status || 'pending').toLowerCase();
      const totalSteps = Array.isArray(wf.steps) ? wf.steps.length : 0;
      const curStep = Number(wf.current_step_index || 0);
      pill.append(
        mk('span', 'wf-kind', wf.kind ? `${t('workflow.label')}: ${wf.kind}` : t('workflow.label')),
        mk('span', `wf-status ${stNorm}`, stNorm),
        mk('span', 'wf-progress', t('workflow.stepProgress', { current: curStep, total: totalSteps })),
      );

      const vr = wf.verifier_result;
      const rawVerdict =
        vr && typeof vr === 'object'
          ? String(vr.verdict || (typeof vr.passed === 'boolean' ? (vr.passed ? 'pass' : 'fail') : '')).trim()
          : '';
      if (rawVerdict) {
        const vLower = rawVerdict.toLowerCase();
        const isPass = vLower === 'pass' || vLower === 'passed' || vLower === 'approved' || vr?.passed === true;
        const isFail = vLower === 'fail' || vLower === 'failed' || vLower === 'rejected' || vr?.passed === false;
        const vBadge = mk('span', `wf-verdict${isPass ? ' pass' : isFail ? ' fail' : ''}`, t('workflow.verdict', { verdict: rawVerdict }));
        if (vr?.summary) vBadge.title = String(vr.summary);
        pill.appendChild(vBadge);
      }
      if (ST.currentRoom && ['created', 'paused', 'failed', 'rejected', 'verifying', 'running'].includes(stNorm)) {
        const room = ST.currentRoom;
        // Compact snapshots may omit the seat list; a render must never throw on it.
        const seats = room.seat_configs || [];
        const configuredVerifier =
          wf.verifier_seat && seats.some((seat) => seat.enabled && seat.handle === wf.verifier_seat)
            ? wf.verifier_seat
            : undefined;
        const verifier = configuredVerifier || seats.find((seat) =>
          seat.enabled && seat.handle !== wf.builder_seat && !wf.steps?.some((step) => step.seat === seat.handle))?.handle;
        const verify = stNorm === 'verifying';
        pill.appendChild(mkActionBtn(
          verify && verifier ? `${t('workflow.verify')} · @${verifier}` : t(verify ? 'workflow.verify' : 'workflow.resume'),
          '',
          () => H.dispatch({
            action: 'workflow_action', subaction: verify ? 'verify' : 'resume', room_id: room.room_id,
            payload: { workflow_id: wf.workflow_id, verifier_seat: verifier },
          }),
          { disabled: (verify && !verifier) || ST.activeRuns.some((r) => r.status === 'running' && r.run_id === wf.driver_run_id) },
        ));
      }
      wfStrip.appendChild(pill);
    }
    bodySlot.appendChild(wfStrip);
  }

  // Compact Worktree status strip (P2-E2)
  if (ST.roomWorktrees.length > 0 && ST.currentRoom) {
    const wtRoomId = ST.currentRoom.room_id;
    const wtBar = mk('div', 'worktree-bar');
    const row = mk('div', 'worktree-row');
    row.appendChild(mk('span', 'worktree-title', t('worktree.label')));

    for (const wt of ST.roomWorktrees) {
      const item = mk('div', 'worktree-item');
      const changedCount = Array.isArray(wt.changed_files) ? wt.changed_files.length : 0;
      const filesEl = mk('span', undefined, t('worktree.filesCount', { count: changedCount }));
      if (changedCount > 0) filesEl.title = wt.changed_files.slice(0, 12).join('\n');

      const previewBtn = mk('button', 'btn btn-xs', t('worktree.previewPatchBtn'));
      previewBtn.onclick = () => {
        previewBtn.disabled = true;
        void H.dispatch({ action: 'worktree_action', room_id: wtRoomId, subaction: 'preview_patch', seat_handle: wt.seat_handle })
          .then((sc) => {
            const res = sc?.result || {};
            const preview: PreviewWithSize = {
              room_id: wtRoomId,
              seat_handle: wt.seat_handle,
              base_commit: String(res.base_commit || wt.base_commit || ''),
              patch_sha256: String(res.patch_sha256 || wt.patch_sha256 || ''),
              can_apply: typeof res.can_apply === 'boolean' ? res.can_apply : undefined,
              diff_stat: String(res.diff_stat || wt.diff_stat || ''),
              diff_text: String(res.diff_text || wt.diff_text || ''),
              changed_files: Array.isArray(res.changed_files) ? res.changed_files : wt.changed_files,
              patch_bytes_len: typeof res.patch_bytes_len === 'number' ? res.patch_bytes_len : undefined,
            };
            store.set({ worktreePatchPreview: preview });
          })
          .catch(H.handleActionError)
          .finally(() => { previewBtn.disabled = false; });
      };

      const result = wt.test_status;
      const current = result?.base_commit === wt.base_commit && result?.patch_sha256 === wt.patch_sha256;
      const tests = mk(
        'span',
        undefined,
        result?.recorded_at && current ? t(result.passed ? 'worktree.testPassed' : 'worktree.testFailed') : t('worktree.testUnknown'),
      );
      if (result?.recorded_at && current) tests.title = String(result.command || '');
      item.append(
        mk('strong', undefined, `@${wt.seat_handle}`),
        filesEl,
        mk('span', `wt-badge ${wt.clean ? 'clean' : 'dirty'}`, wt.clean ? t('worktree.clean') : t('worktree.dirty')),
        tests,
        previewBtn,
      );
      row.appendChild(item);
    }

    const pruneBtn = mk('button', 'btn btn-xs', t('worktree.pruneCleanBtn'));
    pruneBtn.style.marginLeft = 'auto';
    pruneBtn.onclick = () => {
      pruneBtn.disabled = true;
      void H.dispatch({ action: 'worktree_action', room_id: wtRoomId, subaction: 'prune' })
        .then((sc) => {
          const res = sc?.result || {};
          showToast(t('worktree.prunedToast', {
            pruned: Array.isArray(res.pruned) ? res.pruned.length : 0,
            skipped: Array.isArray(res.skipped_dirty) ? res.skipped_dirty.length : 0,
          }));
        })
        .catch(H.handleActionError)
        .finally(() => { pruneBtn.disabled = false; });
    };
    row.appendChild(pruneBtn);
    wtBar.appendChild(row);

    if (activePreview) wtBar.appendChild(renderPatchPreview(activePreview, wtRoomId));

    bodySlot.appendChild(wtBar);
  }

  for (const inter of interactiveItems) {
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const params = p.params || {};
    const schema = params.requestedSchema;
    // A confirmation is an explicit, empty MCP object form with a visible message.
    // Never infer consent from missing properties, unsupported fields or a different request mode.
    const confirmOnly = inter.kind === 'user_input' && p.method === 'mcpServer/elicitation/request'
      && params.mode === 'form' && typeof params.message === 'string' && params.message.trim().length > 0
      && schema?.type === 'object' && schema.properties !== null && typeof schema.properties === 'object'
      && !Array.isArray(schema.properties) && Object.keys(schema.properties).length === 0
      && (schema.required === undefined || (Array.isArray(schema.required) && schema.required.length === 0))
      && Object.keys(schema).every(key => ['type', 'properties', 'required'].includes(key))
      && Array.isArray(sc.allowed_decisions) && sc.allowed_decisions.includes('submit')
      && sc.allowed_decisions.includes('cancel');
    const titleKey = inter.kind === 'user_input' && !confirmOnly ? 'interaction.userInputTitle' : 'interaction.approvalTitle';
    const methodLabel = String(p.method || params.tool_name || '');
    const meta = mk('div', 'recovery-meta');
    if (confirmOnly) meta.appendChild(mk('p', undefined, params.message));
    meta.appendChild(mk('pre', undefined, JSON.stringify(params, null, 2)));
    const actions: Node[] = [];
    const resolvePayload = (decision: string, extra: Record<string, any> = {}) => ({
      action: 'resolve_interaction',
      room_id: ST.currentRoom?.room_id,
      interaction_id: inter.interaction_id,
      seat_handle: inter.seat_handle,
      decision,
      expected_policy_hash: sc.policy_hash,
      expected_provider_request_id: sc.provider_request_id,
      ...extra,
    });

    if (confirmOnly) {
      actions.push(
        mkActionBtn(t('interaction.approveBtn'), 'primary', () => H.dispatch(resolvePayload('submit', { answers: {} })), { toastKey: 'interaction.resolvedToast' }),
        mkActionBtn(t('interaction.cancelBtn'), '', () => H.dispatch(resolvePayload('cancel')), { toastKey: 'interaction.resolvedToast' }),
      );
    } else if (inter.kind === 'approval') {
      actions.push(
        mkActionBtn(t('interaction.approveBtn'), 'primary', () => H.dispatch(resolvePayload('approve')), { toastKey: 'interaction.resolvedToast' }),
        mkActionBtn(t('interaction.denyBtn'), '', () => H.dispatch(resolvePayload('deny')), { toastKey: 'interaction.resolvedToast' }),
      );
    } else {
      const form = mk('form');
      const answers: Record<string, () => unknown> = Object.create(null);
      const questions = Array.isArray(params.questions) ? params.questions : [];
      const fields: Array<{ id: string; title: string; choices?: string[]; type: string; required?: boolean; custom?: boolean; unsupported?: boolean }> =
        p.method === 'item/tool/requestUserInput'
        ? questions.map((q: any) => ({
            id: q.id, title: q.question, choices: q.options?.map((o: any) => o.label),
            custom: q.isOther, unsupported: q.isSecret, required: true, type: 'question',
          }))
        : Object.entries(schema?.properties || {}).map(([id, spec]: [string, any]) => ({
            id, title: spec.title || spec.description || id, choices: spec.enum,
            type: spec.type, required: schema.required?.includes(id),
            unsupported: !['string', 'number', 'integer', 'boolean'].includes(spec.type),
          }));
      for (const f of fields) {
        const label = mk('label', undefined, String(f.title || f.id));
        const choices: string[] = f.type === 'boolean' ? ['true', 'false'] : (f.choices || []);
        const control = choices.length && !f.custom ? mk('select', 'interaction-input') : mk('input', 'interaction-input');
        control.required = !!f.required;
        if (control instanceof HTMLSelectElement) {
          control.add(new Option('', ''));
          for (const choice of choices) control.add(new Option(String(choice), String(choice)));
        } else if (choices.length) {
          const options = mk('datalist');
          options.id = 'choices-' + inter.interaction_id + '-' + form.children.length;
          for (const choice of choices) options.appendChild(new Option(String(choice)));
          control.setAttribute('list', options.id);
          label.appendChild(options);
        } else if (f.type === 'number' || f.type === 'integer') {
          control.type = 'number';
          control.step = f.type === 'integer' ? '1' : 'any';
        }
        control.disabled = !!f.unsupported;
        if (f.type === 'question' && control instanceof HTMLInputElement) {
          control.oninput = () => control.setCustomValidity('');
        }
        answers[f.id] = () => {
          const rawValue = control.value;
          const value = f.type === 'question' ? rawValue.trim() : rawValue;
          if (!value) return undefined;
          if (f.type === 'question') return { answers: [value] };
          if (f.type === 'number' || f.type === 'integer') return Number(value);
          return f.type === 'boolean' ? value === 'true' : value;
        };
        label.appendChild(control);
        form.appendChild(label);
      }
      const submitBtn = mk('button', 'btn primary', t('interaction.submitBtn'));
      submitBtn.type = 'submit';
      submitBtn.disabled = !fields.length || fields.some((f: any) => f.unsupported || !f.id);
      const cancelBtn = mkActionBtn(t('interaction.cancelBtn'), '', () => H.dispatch(resolvePayload('cancel')), { toastKey: 'interaction.resolvedToast' });
      form.onsubmit = (ev) => {
        ev.preventDefault();
        if (!ST.currentRoom || submitBtn.disabled) return;
        for (const el of Array.from(form.querySelectorAll<HTMLInputElement>('input.interaction-input[required]'))) {
          el.setCustomValidity(el.value.trim() ? '' : 'Required');
        }
        if (!form.reportValidity()) return;
        const result = Object.fromEntries(
          Object.entries(answers)
            .map(([id, value]) => [id, value()])
            .filter(([, value]) => value !== undefined),
        );
        submitBtn.disabled = true;
        if (document.activeElement instanceof HTMLElement && form.contains(document.activeElement)) {
          document.activeElement.blur();
        }
        void H.dispatch(resolvePayload('submit', { answers: result }))
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => { submitBtn.disabled = false; H.handleActionError(err); });
      };
      const btnRow = mk('div', 'recovery-actions');
      btnRow.append(submitBtn, cancelBtn);
      form.appendChild(btnRow);
      actions.push(form);
    }
    bodySlot.appendChild(banner({
      role: 'group',
      variant: `interaction ${inter.kind === 'approval' ? 'approval' : 'user-input'}`,
      title: t(titleKey, { seat: inter.seat_handle || 'agent' }),
      detail: methodLabel,
      body: [meta],
      actions,
    }));
  }

  // Rewind confirmation cards (`rewind_confirm`)
  for (const inter of rewindItems) {
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const targetSeq = p.target_seq ?? sc.target_seq ?? 0;
    const rewindScope = String(p.rewind_scope || sc.rewind_scope || 'chat_only');
    const gitVerified = Boolean(p.git_verified);
    const baseHead = String(p.base_head || '').slice(0, 10);
    const expectedAnchorHash = sc.workspace_anchor_hash || p.workspace_anchor_hash || undefined;

    const kvRow = mk('div', 'interaction-kv-row');
    kvRow.append(
      mk('span', 'interaction-kv-pill', t('interaction.rewindScope', { scope: rewindScope })),
      mk(
        'span',
        `interaction-kv-pill ${gitVerified ? 'ok' : 'warn'}`,
        gitVerified ? t('interaction.rewindGitVerified', { head: baseHead || 'HEAD' }) : t('interaction.rewindGitUnverified'),
      ),
    );

    const changedFiles = Array.isArray(p.changed_files) ? p.changed_files : Array.isArray(p.files) ? p.files : [];
    const metaParts: string[] = [];
    if (p.reason || p.summary) metaParts.push(String(p.reason || p.summary));
    if (changedFiles.length > 0) metaParts.push(t('recovery.changedFiles', { files: changedFiles.join(', ') }));
    const meta = mk('div', 'recovery-meta', metaParts.join(' · '));

    const runRewind = (decision: 'confirm_chat_only' | 'confirm_chat_and_files' | 'cancel') => {
      const payloadArgs: Record<string, any> = {
        action: 'resolve_interaction',
        room_id: ST.currentRoom?.room_id,
        interaction_id: inter.interaction_id,
        decision,
      };
      if (expectedAnchorHash) payloadArgs.expected_workspace_anchor_hash = expectedAnchorHash;
      return H.dispatch(payloadArgs);
    };
    bodySlot.appendChild(banner({
      role: 'group',
      variant: 'interaction rewind',
      title: t('interaction.rewindTitle', { seq: targetSeq }),
      body: meta.textContent ? [kvRow, meta] : [kvRow],
      actions: [
        mkActionBtn(t('interaction.rewindChatOnlyBtn'), 'btn-primary', () => runRewind('confirm_chat_only'), { toastKey: 'interaction.resolvedToast' }),
        mkActionBtn(t('interaction.rewindChatAndFilesBtn'), 'btn-danger', () => runRewind('confirm_chat_and_files'), {
          disabled: !gitVerified,
          title: gitVerified ? undefined : t('interaction.rewindGitUnverified'),
          toastKey: 'interaction.resolvedToast',
        }),
        mkActionBtn(t('interaction.cancelBtn'), '', () => runRewind('cancel'), { toastKey: 'interaction.resolvedToast' }),
      ],
    }));
  }

  // Handover confirmation cards (`handover_confirm`)
  for (const inter of handoverItems) {
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const expectedGoalRevision = sc.goal_revision ?? p.goal_revision;
    const expectedPolicyHash = sc.policy_hash || p.target_policy?.policy_hash || undefined;

    const objEl = mk('div', 'recovery-meta', t('interaction.handoverObjective', { objective: String(p.objective || inter.goal_id || '—') }));
    const kvRow = mk('div', 'interaction-kv-row');
    kvRow.append(
      mk('span', 'interaction-kv-pill', t('interaction.handoverStep', { step: formatHandoverStep(p.open_step) })),
      mk('span', 'interaction-kv-pill', t('interaction.handoverBudget', { budget: formatRemainingBudget(p.remaining_budget) })),
      mk('span', 'interaction-kv-pill', t('interaction.handoverPolicy', { policy: formatTargetPolicy(p.target_policy) })),
    );
    const preview = mk('pre', undefined, t('workflow.handoverEvidence', {
      diff: JSON.stringify(p.diff_ref || {}), tests: JSON.stringify(p.test_evidence || {}),
    }));
    const runHandover = (decision: 'approve' | 'deny') => {
      const payloadArgs: Record<string, any> = {
        action: 'resolve_interaction',
        room_id: ST.currentRoom?.room_id,
        interaction_id: inter.interaction_id,
        seat_handle: inter.seat_handle,
        decision,
      };
      if (expectedGoalRevision !== undefined && expectedGoalRevision !== null) {
        payloadArgs.expected_goal_revision = Number(expectedGoalRevision);
      }
      if (expectedPolicyHash) payloadArgs.expected_policy_hash = String(expectedPolicyHash);
      return H.dispatch(payloadArgs);
    };
    bodySlot.appendChild(banner({
      role: 'group',
      variant: 'interaction handover',
      title: t('interaction.handoverTitle', {
        source: String(p.source_seat || sc.source_seat || 'agent'),
        target: String(p.target_seat || sc.target_seat || inter.seat_handle || 'agent'),
        provider: String(p.target_provider || sc.target_provider || 'provider'),
      }),
      body: [objEl, kvRow, preview],
      actions: [
        mkActionBtn(t('interaction.approveBtn'), 'btn-primary', () => runHandover('approve'), { toastKey: 'interaction.resolvedToast' }),
        mkActionBtn(t('interaction.denyBtn'), 'btn-danger', () => runHandover('deny'), { toastKey: 'interaction.resolvedToast' }),
      ],
    }));
  }

  for (const inter of recoveryItems) {
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const isCrossRoom = Boolean(ST.currentRoom && inter.room_id && inter.room_id !== ST.currentRoom.room_id);
    const srcTag = isCrossRoom ? ` (${String(p.source_room_title || inter.room_id)})` : '';
    const changedFiles = Array.isArray(p.changed_files) ? p.changed_files : [];
    const recParts: string[] = [];
    if (p.reason) recParts.push(String(p.reason));
    if (p.summary && String(p.summary) !== String(p.reason || '')) recParts.push(String(p.summary));
    if (changedFiles.length > 0) recParts.push(t('recovery.changedFiles', { files: changedFiles.slice(0, 6).join(', ') }));
    const meta = mk('div', 'recovery-meta', recParts.join(' · '));
    const curRoomId = ST.currentRoom?.room_id || '';
    const runRecovery = (decision: 'resume_from_checkpoint' | 'discard_goal') => H.dispatch({
      action: 'resolve_interaction',
      room_id: inter.room_id || curRoomId,
      interaction_id: inter.interaction_id,
      decision,
      resume_now: decision === 'resume_from_checkpoint',
      expected_goal_revision: sc.goal_revision,
      expected_attempt_id: sc.attempt_id,
      expected_workspace_anchor_hash: sc.workspace_anchor_hash,
    });
    const onDone = isCrossRoom
      ? () => { void H.fetchState(S.desiredRoomId || ST.currentRoom?.room_id || curRoomId, true); }
      : undefined;
    bodySlot.appendChild(banner({
      role: 'group',
      variant: 'recovery',
      title: `${t('recovery.title', { seat: inter.seat_handle || 'codex' })}${srcTag}`,
      detail: String(p.objective || inter.goal_id || ''),
      body: [meta],
      actions: [
        mkActionBtn(t('recovery.resumeBtn'), 'primary', () => runRecovery('resume_from_checkpoint'), { toastKey: 'recovery.resolvedToast', onDone }),
        mkActionBtn(t('recovery.discardBtn'), '', () => runRecovery('discard_goal'), { toastKey: 'recovery.resolvedToast', onDone }),
      ],
    }));
  }
  if (latestDissent?.detected && Array.isArray(latestDissent.notes) && latestDissent.notes.length > 0) {
    bodySlot.appendChild(banner({ role: 'status', title: t('banner.notice'), detail: latestDissent.notes.join(' · '), separator: ' ' }));
  }
}

