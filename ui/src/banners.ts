import { getLocale, t } from './i18n';
import { escapeHtml } from './markdown';
import { D, H, S } from './state';
import {
  deferPanelRefreshOnBlur,
  formatHandoverStep,
  formatRemainingBudget,
  formatTargetPolicy,
  showToast,
} from './utils';

export function updateBanners(): void {
  const latestDissent = S.latestRuns[0]?.dissent;
  const hasActivePreview = Boolean(
    S.worktreePatchPreview && S.currentRoom && S.worktreePatchPreview.room_id === S.currentRoom.room_id,
  );
  // O(1) fast path for normal rooms with no active errors, interactions, workflows, worktrees, or dissent.
  if (
    !S.httpAuthRequired &&
    !S.statusError &&
    !latestDissent?.detected &&
    S.pendingInteractions.length === 0 &&
    S.workspaceRecoveryInteractions.length === 0 &&
    S.roomWorkflows.length === 0 &&
    S.roomWorktrees.length === 0 &&
    !hasActivePreview
  ) {
    if (S.lastBannerKey !== '__empty__') {
      S.lastBannerKey = '__empty__';
      D.elBannerSlot.innerHTML = '';
    }
    return;
  }
  const seenRec = new Set<string>();
  const recoveryItems = [...S.pendingInteractions, ...S.workspaceRecoveryInteractions].filter((it) => {
    if (it.kind !== 'reconcile_confirm' || it.status !== 'pending' || seenRec.has(it.interaction_id)) return false;
    seenRec.add(it.interaction_id);
    return true;
  });
  const interactiveItems = S.pendingInteractions.filter(
    (it) => (it.kind === 'approval' || it.kind === 'user_input') && it.status === 'pending',
  );
  const rewindItems = S.pendingInteractions.filter((it) => it.kind === 'rewind_confirm' && it.status === 'pending');
  const handoverItems = S.pendingInteractions.filter((it) => it.kind === 'handover_confirm' && it.status === 'pending');
  const visibleWorkflows = S.roomWorkflows.slice(0, 4);
  const activePreview =
    S.worktreePatchPreview && S.currentRoom && S.worktreePatchPreview.room_id === S.currentRoom.room_id
      ? S.worktreePatchPreview
      : null;

  const key = JSON.stringify({
    loc: getLocale(),
    roomId: S.currentRoom?.room_id || '',
    statusError: S.statusError,
    httpAuthRequired: S.httpAuthRequired,
    httpAuthError: S.httpAuthError,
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
      S.activeRuns.some((run) => run.run_id === w.driver_run_id && run.status === 'running'),
      Array.isArray(w.steps) ? w.steps.length : 0,
      w.verifier_result?.verdict || '',
      w.verifier_result?.passed,
    ]),
    worktrees: S.roomWorktrees.map((wt) => [
      wt.seat_handle,
      Boolean(wt.clean),
      Array.isArray(wt.changed_files) ? wt.changed_files.length : 0,
      wt.patch_sha256 || '',
      wt.test_status?.recorded_at,
      wt.test_status?.passed,
    ]),
    preview: activePreview ? [activePreview.seat_handle, activePreview.patch_sha256, activePreview.can_apply] : null,
  });
  if (key === S.lastBannerKey) return;
  if (deferPanelRefreshOnBlur(D.elBannerSlot, () => { S.lastBannerKey = ''; updateBanners(); })) {
    return;
  }
  S.lastBannerKey = key;

  D.elBannerSlot.innerHTML = '';
  if (S.httpAuthRequired) {
    const b = document.createElement('div');
    b.className = 'banner error';
    const body = S.httpAuthError || t('auth.requiredBody');
    b.innerHTML = `<strong>${escapeHtml(t('auth.requiredTitle'))}:</strong> ${escapeHtml(body)}`;
    D.elBannerSlot.appendChild(b);
    return;
  }
  if (S.statusError) {
    const b = document.createElement('div');
    b.className = 'banner error';
    const msgSpan = document.createElement('span');
    msgSpan.className = 'banner-text';
    msgSpan.textContent = S.statusError;
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'banner-close';
    closeBtn.textContent = '×';
    closeBtn.setAttribute('aria-label', t('worktree.closePreview'));
    closeBtn.onclick = () => {
      S.statusError = '';
      S.statusErrorSource = '';
      updateBanners();
    };
    b.append(msgSpan, closeBtn);
    D.elBannerSlot.appendChild(b);
  }

  // Compact Workflow status strip (P2-E2)
  if (visibleWorkflows.length > 0) {
    const wfStrip = document.createElement('div');
    wfStrip.className = 'workflow-strip';
    for (const wf of visibleWorkflows) {
      const pill = document.createElement('div');
      pill.className = 'workflow-pill';
      if (wf.objective) pill.title = wf.objective;

      const kindEl = document.createElement('span');
      kindEl.className = 'wf-kind';
      kindEl.textContent = `${t('workflow.label')}: ${wf.kind || 'workflow'}`;

      const statusEl = document.createElement('span');
      const stNorm = String(wf.status || 'pending').toLowerCase();
      statusEl.className = `wf-status ${stNorm}`;
      statusEl.textContent = stNorm;

      const totalSteps = Array.isArray(wf.steps) ? wf.steps.length : 0;
      const curStep = Number(wf.current_step_index || 0);
      const progEl = document.createElement('span');
      progEl.className = 'wf-progress';
      progEl.textContent = t('workflow.stepProgress', { current: curStep, total: totalSteps });

      pill.append(kindEl, statusEl, progEl);

      const vr = wf.verifier_result;
      const rawVerdict =
        vr && typeof vr === 'object'
          ? String(vr.verdict || (typeof vr.passed === 'boolean' ? (vr.passed ? 'pass' : 'fail') : '')).trim()
          : '';
      if (rawVerdict) {
        const vBadge = document.createElement('span');
        const vLower = rawVerdict.toLowerCase();
        const isPass = vLower === 'pass' || vLower === 'passed' || vLower === 'approved' || vr?.passed === true;
        const isFail = vLower === 'fail' || vLower === 'failed' || vLower === 'rejected' || vr?.passed === false;
        vBadge.className = `wf-verdict${isPass ? ' pass' : isFail ? ' fail' : ''}`;
        vBadge.textContent = t('workflow.verdict', { verdict: rawVerdict });
        if (vr?.summary) vBadge.title = String(vr.summary);
        pill.appendChild(vBadge);
      }
      if (S.currentRoom && ['created', 'paused', 'failed', 'rejected', 'verifying', 'running'].includes(stNorm)) {
        const room = S.currentRoom;
        const verifier = wf.verifier_seat || room.seat_configs.find((seat) =>
          seat.enabled && seat.handle !== wf.builder_seat && !wf.steps?.some((step) => step.seat === seat.handle))?.handle;
        const verify = stNorm === 'verifying';
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn';
        button.textContent = verify && verifier ? `${t('workflow.verify')} · @${verifier}` : t(verify ? 'workflow.verify' : 'workflow.resume');
        button.disabled = (verify && !verifier) || S.activeRuns.some((r) => r.status === 'running' && r.run_id === wf.driver_run_id);
        button.onclick = () => {
          button.disabled = true;
          void H.dispatch({action: 'workflow_action', subaction: verify ? 'verify' : 'resume', room_id: room.room_id,
            payload: {workflow_id: wf.workflow_id, verifier_seat: verifier}}).catch((err) => {
            button.disabled = false;
            H.handleActionError(err);
          });
        };
        pill.appendChild(button);
      }
      wfStrip.appendChild(pill);
    }
    D.elBannerSlot.appendChild(wfStrip);
  }

  // Compact Worktree status strip (P2-E2)
  if (S.roomWorktrees.length > 0 && S.currentRoom) {
    const wtRoomId = S.currentRoom.room_id;
    const wtBar = document.createElement('div');
    wtBar.className = 'worktree-bar';

    const row = document.createElement('div');
    row.className = 'worktree-row';

    const label = document.createElement('span');
    label.className = 'worktree-title';
    label.textContent = t('worktree.label');
    row.appendChild(label);

    for (const wt of S.roomWorktrees) {
      const item = document.createElement('div');
      item.className = 'worktree-item';

      const handleEl = document.createElement('strong');
      handleEl.textContent = `@${wt.seat_handle}`;

      const changedCount = Array.isArray(wt.changed_files) ? wt.changed_files.length : 0;
      const filesEl = document.createElement('span');
      filesEl.textContent = t('worktree.filesCount', { count: changedCount });
      if (changedCount > 0) filesEl.title = wt.changed_files.slice(0, 12).join('\n');

      const stateBadge = document.createElement('span');
      stateBadge.className = `wt-badge ${wt.clean ? 'clean' : 'dirty'}`;
      stateBadge.textContent = wt.clean ? t('worktree.clean') : t('worktree.dirty');

      const previewBtn = document.createElement('button');
      previewBtn.type = 'button';
      previewBtn.className = 'btn btn-xs';
      previewBtn.textContent = t('worktree.previewPatchBtn');
      previewBtn.onclick = () => {
        previewBtn.disabled = true;
        void H.dispatch({
          action: 'worktree_action',
          room_id: wtRoomId,
          subaction: 'preview_patch',
          seat_handle: wt.seat_handle,
        })
          .then((sc) => {
            const res = sc?.result || {};
            S.worktreePatchPreview = {
              room_id: wtRoomId,
              seat_handle: wt.seat_handle,
              base_commit: String(res.base_commit || wt.base_commit || ''),
              patch_sha256: String(res.patch_sha256 || wt.patch_sha256 || ''),
              can_apply: typeof res.can_apply === 'boolean' ? res.can_apply : undefined,
              diff_stat: String(res.diff_stat || wt.diff_stat || ''),
              diff_text: String(res.diff_text || wt.diff_text || ''),
              changed_files: Array.isArray(res.changed_files) ? res.changed_files : wt.changed_files,
            };
            S.lastBannerKey = '';
            updateBanners();
          })
          .catch(H.handleActionError)
          .finally(() => {
            previewBtn.disabled = false;
          });
      };

      const tests = document.createElement('span');
      const result = wt.test_status;
      const current = result?.base_commit === wt.base_commit && result?.patch_sha256 === wt.patch_sha256;
      tests.textContent = result?.recorded_at && current
        ? t(result.passed ? 'worktree.testPassed' : 'worktree.testFailed')
        : t('worktree.testUnknown');
      if (result?.recorded_at && current) tests.title = String(result.command || '');
      item.append(handleEl, filesEl, stateBadge, tests, previewBtn);
      row.appendChild(item);
    }

    const pruneBtn = document.createElement('button');
    pruneBtn.type = 'button';
    pruneBtn.className = 'btn btn-xs';
    pruneBtn.style.marginLeft = 'auto';
    pruneBtn.textContent = t('worktree.pruneCleanBtn');
    pruneBtn.onclick = () => {
      pruneBtn.disabled = true;
      void H.dispatch({
        action: 'worktree_action',
        room_id: wtRoomId,
        subaction: 'prune',
      })
        .then((sc) => {
          const res = sc?.result || {};
          const prunedCount = Array.isArray(res.pruned) ? res.pruned.length : 0;
          const skippedCount = Array.isArray(res.skipped_dirty) ? res.skipped_dirty.length : 0;
          showToast(t('worktree.prunedToast', { pruned: prunedCount, skipped: skippedCount }));
        })
        .catch(H.handleActionError)
        .finally(() => {
          pruneBtn.disabled = false;
        });
    };
    row.appendChild(pruneBtn);
    wtBar.appendChild(row);

    if (activePreview) {
      const prevBox = document.createElement('div');
      prevBox.className = 'worktree-preview';

      const prevHead = document.createElement('div');
      prevHead.className = 'worktree-preview-head';

      const prevTitle = document.createElement('strong');
      prevTitle.textContent = t('worktree.previewTitle', { seat: activePreview.seat_handle });
      prevHead.appendChild(prevTitle);

      if (activePreview.base_commit) {
        const basePill = document.createElement('span');
        basePill.className = 'interaction-kv-pill';
        basePill.textContent = `base ${activePreview.base_commit.slice(0, 10)}`;
        prevHead.appendChild(basePill);
      }
      if (activePreview.patch_sha256) {
        const shaPill = document.createElement('span');
        shaPill.className = 'interaction-kv-pill';
        shaPill.textContent = `sha256 ${activePreview.patch_sha256.slice(0, 10)}`;
        prevHead.appendChild(shaPill);
      }
      if (typeof activePreview.can_apply === 'boolean') {
        const applyPill = document.createElement('span');
        applyPill.className = `interaction-kv-pill ${activePreview.can_apply ? 'ok' : 'warn'}`;
        applyPill.textContent = activePreview.can_apply ? t('worktree.canApplyYes') : t('worktree.canApplyNo');
        prevHead.appendChild(applyPill);
      }

      if (activePreview.can_apply && activePreview.changed_files?.length &&
          activePreview.base_commit && activePreview.patch_sha256) {
        const applyBtn = document.createElement('button');
        applyBtn.type = 'button';
        applyBtn.className = 'btn btn-primary btn-xs';
        applyBtn.textContent = t('worktree.confirmApply');
        applyBtn.onclick = () => {
          applyBtn.disabled = true;
          void H.dispatch({
            action: 'worktree_action', subaction: 'apply_patch', room_id: wtRoomId,
            seat_handle: activePreview.seat_handle,
            payload: { expected_base_commit: activePreview.base_commit, expected_patch_sha256: activePreview.patch_sha256 },
          }).catch(H.handleActionError).finally(() => {
            S.worktreePatchPreview = null;
            S.lastBannerKey = '';
            updateBanners();
          });
        };
        prevHead.appendChild(applyBtn);
      }

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'btn btn-xs';
      closeBtn.style.marginLeft = 'auto';
      closeBtn.textContent = t('worktree.closePreview');
      closeBtn.onclick = () => {
        S.worktreePatchPreview = null;
        S.lastBannerKey = '';
        updateBanners();
      };
      prevHead.appendChild(closeBtn);

      const pre = document.createElement('pre');
      pre.className = 'worktree-preview-code';
      const bodyText =
        activePreview.diff_text ||
        activePreview.diff_stat ||
        (activePreview.changed_files && activePreview.changed_files.length > 0
          ? activePreview.changed_files.join('\n')
          : t('worktree.noChanges'));
      pre.textContent = bodyText.slice(0, 8000);

      prevBox.append(prevHead, pre);
      wtBar.appendChild(prevBox);
    }

    D.elBannerSlot.appendChild(wtBar);
  }

  for (const inter of interactiveItems) {
    const card = document.createElement('div');
    card.className = `banner interaction ${inter.kind === 'approval' ? 'approval' : 'user-input'}`;
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const title = document.createElement('div');
    const titleKey = inter.kind === 'user_input' ? 'interaction.userInputTitle' : 'interaction.approvalTitle';
    const methodLabel = String(p.method || p.params?.tool_name || '');
    title.innerHTML = `<strong>${escapeHtml(t(titleKey, { seat: inter.seat_handle || 'agent' }))}</strong>${methodLabel ? ' · ' + escapeHtml(methodLabel) : ''}`;
    const meta = document.createElement('div');
    meta.className = 'recovery-meta';
    const params = p.params || {};
    const details = document.createElement('pre');
    details.textContent = JSON.stringify(params, null, 2);
    meta.appendChild(details);
    const actions = document.createElement('div');
    actions.className = 'recovery-actions';

    if (inter.kind === 'approval') {
      const makeBtn = (decision: 'approve' | 'deny', label: string, cls = '') => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `btn ${cls}`.trim();
        btn.textContent = label;
        btn.onclick = () => {
          if (!S.currentRoom) return;
          btn.disabled = true;
          void H.dispatch({
            action: 'resolve_interaction',
            room_id: S.currentRoom.room_id,
            interaction_id: inter.interaction_id,
            seat_handle: inter.seat_handle,
            decision,
            expected_policy_hash: sc.policy_hash,
            expected_provider_request_id: sc.provider_request_id,
          })
            .then(() => showToast(t('interaction.resolvedToast')))
            .catch((err) => {
              btn.disabled = false;
              H.handleActionError(err);
            });
        };
        return btn;
      };
      actions.append(
        makeBtn('approve', t('interaction.approveBtn'), 'primary'),
        makeBtn('deny', t('interaction.denyBtn')),
      );
    } else {
      const form = document.createElement('form');
      const answers: Record<string, () => unknown> = Object.create(null);
      const questions = Array.isArray(params.questions) ? params.questions : [];
      const schema = params.requestedSchema || {};
      const fields: Array<{ id: string; title: string; choices?: string[]; type: string; required?: boolean; custom?: boolean; unsupported?: boolean }> =
        p.method === 'item/tool/requestUserInput'
        ? questions.map((q: any) => ({
            id: q.id, title: q.question, choices: q.options?.map((o: any) => o.label),
            custom: q.isOther, unsupported: q.isSecret, required: true, type: 'question',
          }))
        : Object.entries(schema.properties || {}).map(([id, spec]: [string, any]) => ({
            id, title: spec.title || spec.description || id, choices: spec.enum,
            type: spec.type, required: schema.required?.includes(id),
            unsupported: !['string', 'number', 'integer', 'boolean'].includes(spec.type),
          }));
      for (const f of fields) {
        const label = document.createElement('label');
        label.textContent = String(f.title || f.id);
        const choices: string[] = f.type === 'boolean' ? ['true', 'false'] : (f.choices || []);
        const control = choices.length && !f.custom ? document.createElement('select') : document.createElement('input');
        control.className = 'interaction-input';
        control.required = !!f.required;
        if (control instanceof HTMLSelectElement) {
          control.add(new Option('', ''));
          for (const choice of choices) control.add(new Option(String(choice), String(choice)));
        } else if (choices.length) {
          const options = document.createElement('datalist');
          options.id = 'choices-' + inter.interaction_id + '-' + form.children.length;
          for (const choice of choices) options.appendChild(new Option(String(choice)));
          control.setAttribute('list', options.id);
          label.appendChild(options);
        } else if (f.type === 'number' || f.type === 'integer') {
          control.type = 'number';
          control.step = f.type === 'integer' ? '1' : 'any';
        }
        control.disabled = !!f.unsupported;
        answers[f.id] = () => {
          const value = control.value;
          if (!value) return undefined;
          if (f.type === 'question') return { answers: [value] };
          if (f.type === 'number' || f.type === 'integer') return Number(value);
          return f.type === 'boolean' ? value === 'true' : value;
        };
        label.appendChild(control);
        form.appendChild(label);
      }
      const submitBtn = document.createElement('button');
      submitBtn.type = 'button';
      submitBtn.className = 'btn primary';
      submitBtn.textContent = t('interaction.submitBtn');
      submitBtn.disabled = !fields.length || fields.some((f: any) => f.unsupported || !f.id);
      submitBtn.onclick = () => {
        if (!S.currentRoom || !form.reportValidity()) return;
        const result = Object.fromEntries(Object.entries(answers).map(([id, value]) => [id, value()]).filter(([, value]) => value !== undefined));
        submitBtn.disabled = true;
        void H.dispatch({
          action: 'resolve_interaction',
          room_id: S.currentRoom.room_id,
          interaction_id: inter.interaction_id,
          seat_handle: inter.seat_handle,
          decision: 'submit',
          answers: result,
          expected_policy_hash: sc.policy_hash,
          expected_provider_request_id: sc.provider_request_id,
        })
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => { submitBtn.disabled = false; H.handleActionError(err); });
      };
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'btn';
      cancelBtn.textContent = t('interaction.cancelBtn');
      cancelBtn.onclick = () => {
        if (!S.currentRoom) return;
        cancelBtn.disabled = true;
        void H.dispatch({
          action: 'resolve_interaction',
          room_id: S.currentRoom.room_id,
          interaction_id: inter.interaction_id,
          seat_handle: inter.seat_handle,
          decision: 'cancel',
          expected_policy_hash: sc.policy_hash,
        })
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => {
            cancelBtn.disabled = false;
            H.handleActionError(err);
          });
      };
      form.onsubmit = (ev) => { ev.preventDefault(); submitBtn.click(); };
      actions.append(form, submitBtn, cancelBtn);
    }
    card.append(title, meta, actions);
    D.elBannerSlot.appendChild(card);
  }

  // Rewind confirmation cards (`rewind_confirm`)
  for (const inter of rewindItems) {
    const card = document.createElement('div');
    card.className = 'banner interaction rewind';
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const targetSeq = p.target_seq ?? sc.target_seq ?? 0;
    const rewindScope = String(p.rewind_scope || sc.rewind_scope || 'chat_only');
    const gitVerified = Boolean(p.git_verified);
    const baseHead = String(p.base_head || '').slice(0, 10);
    const expectedAnchorHash = sc.workspace_anchor_hash || p.workspace_anchor_hash || undefined;

    const title = document.createElement('div');
    const strong = document.createElement('strong');
    strong.textContent = t('interaction.rewindTitle', { seq: targetSeq });
    title.appendChild(strong);

    const kvRow = document.createElement('div');
    kvRow.className = 'interaction-kv-row';

    const scopePill = document.createElement('span');
    scopePill.className = 'interaction-kv-pill';
    scopePill.textContent = t('interaction.rewindScope', { scope: rewindScope });
    kvRow.appendChild(scopePill);

    const gitPill = document.createElement('span');
    gitPill.className = `interaction-kv-pill ${gitVerified ? 'ok' : 'warn'}`;
    gitPill.textContent = gitVerified
      ? t('interaction.rewindGitVerified', { head: baseHead || 'HEAD' })
      : t('interaction.rewindGitUnverified');
    kvRow.appendChild(gitPill);

    const changedFiles = Array.isArray(p.changed_files)
      ? p.changed_files
      : Array.isArray(p.files)
        ? p.files
        : [];
    const meta = document.createElement('div');
    meta.className = 'recovery-meta';
    const metaParts: string[] = [];
    if (p.reason || p.summary) metaParts.push(String(p.reason || p.summary));
    if (changedFiles.length > 0) {
      metaParts.push(t('recovery.changedFiles', { files: changedFiles.join(', ') }));
    }
    meta.textContent = metaParts.join(' · ');

    const actions = document.createElement('div');
    actions.className = 'recovery-actions';

    const makeRewindBtn = (
      decision: 'confirm_chat_only' | 'confirm_chat_and_files' | 'cancel',
      label: string,
      opts: { cls?: string; disabled?: boolean; title?: string } = {},
    ) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `btn ${opts.cls || ''}`.trim();
      btn.textContent = label;
      btn.disabled = Boolean(opts.disabled);
      if (opts.title) btn.title = opts.title;
      btn.onclick = () => {
        if (!S.currentRoom) return;
        btn.disabled = true;
        const payloadArgs: Record<string, any> = {
          action: 'resolve_interaction',
          room_id: S.currentRoom.room_id,
          interaction_id: inter.interaction_id,
          decision,
        };
        if (expectedAnchorHash) payloadArgs.expected_workspace_anchor_hash = expectedAnchorHash;
        void H.dispatch(payloadArgs)
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => {
            btn.disabled = false;
            H.handleActionError(err);
          });
      };
      return btn;
    };

    actions.append(
      makeRewindBtn('confirm_chat_only', t('interaction.rewindChatOnlyBtn'), { cls: 'btn-primary' }),
      makeRewindBtn('confirm_chat_and_files', t('interaction.rewindChatAndFilesBtn'), {
        cls: 'btn-danger',
        disabled: !gitVerified,
        title: gitVerified ? undefined : t('interaction.rewindGitUnverified'),
      }),
      makeRewindBtn('cancel', t('interaction.cancelBtn')),
    );

    card.append(title, kvRow);
    if (meta.textContent) card.appendChild(meta);
    card.appendChild(actions);
    D.elBannerSlot.appendChild(card);
  }

  // Handover confirmation cards (`handover_confirm`)
  for (const inter of handoverItems) {
    const card = document.createElement('div');
    card.className = 'banner interaction handover';
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const sourceSeat = String(p.source_seat || sc.source_seat || 'agent');
    const targetSeat = String(p.target_seat || sc.target_seat || inter.seat_handle || 'agent');
    const targetProvider = String(p.target_provider || sc.target_provider || 'provider');
    const expectedGoalRevision = sc.goal_revision ?? p.goal_revision;
    const expectedPolicyHash = sc.policy_hash || p.target_policy?.policy_hash || undefined;

    const title = document.createElement('div');
    const strong = document.createElement('strong');
    strong.textContent = t('interaction.handoverTitle', {
      source: sourceSeat,
      target: targetSeat,
      provider: targetProvider,
    });
    title.appendChild(strong);

    const objEl = document.createElement('div');
    objEl.className = 'recovery-meta';
    objEl.textContent = t('interaction.handoverObjective', {
      objective: String(p.objective || inter.goal_id || '—'),
    });

    const kvRow = document.createElement('div');
    kvRow.className = 'interaction-kv-row';

    const stepPill = document.createElement('span');
    stepPill.className = 'interaction-kv-pill';
    stepPill.textContent = t('interaction.handoverStep', { step: formatHandoverStep(p.open_step) });

    const budgetPill = document.createElement('span');
    budgetPill.className = 'interaction-kv-pill';
    budgetPill.textContent = t('interaction.handoverBudget', {
      budget: formatRemainingBudget(p.remaining_budget),
    });

    const polPill = document.createElement('span');
    polPill.className = 'interaction-kv-pill';
    polPill.textContent = t('interaction.handoverPolicy', {
      policy: formatTargetPolicy(p.target_policy),
    });

    kvRow.append(stepPill, budgetPill, polPill);
    const preview = document.createElement('pre');
    preview.textContent = t('workflow.handoverEvidence', {
      diff: JSON.stringify(p.diff_ref || {}), tests: JSON.stringify(p.test_evidence || {}),
    });

    const actions = document.createElement('div');
    actions.className = 'recovery-actions';

    const makeHandoverBtn = (decision: 'approve' | 'deny', label: string, cls = '') => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `btn ${cls}`.trim();
      btn.textContent = label;
      btn.onclick = () => {
        if (!S.currentRoom) return;
        btn.disabled = true;
        const payloadArgs: Record<string, any> = {
          action: 'resolve_interaction',
          room_id: S.currentRoom.room_id,
          interaction_id: inter.interaction_id,
          seat_handle: inter.seat_handle,
          decision,
        };
        if (expectedGoalRevision !== undefined && expectedGoalRevision !== null) {
          payloadArgs.expected_goal_revision = Number(expectedGoalRevision);
        }
        if (expectedPolicyHash) payloadArgs.expected_policy_hash = String(expectedPolicyHash);
        void H.dispatch(payloadArgs)
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => {
            btn.disabled = false;
            H.handleActionError(err);
          });
      };
      return btn;
    };

    actions.append(
      makeHandoverBtn('approve', t('interaction.approveBtn'), 'btn-primary'),
      makeHandoverBtn('deny', t('interaction.denyBtn'), 'btn-danger'),
    );

    card.append(title, objEl, kvRow, preview, actions);
    D.elBannerSlot.appendChild(card);
  }

  for (const inter of recoveryItems) {
    const card = document.createElement('div');
    card.className = 'banner recovery';
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const isCrossRoom = Boolean(S.currentRoom && inter.room_id && inter.room_id !== S.currentRoom.room_id);
    const srcTag = isCrossRoom ? ` (${escapeHtml(String(p.source_room_title || inter.room_id))})` : '';
    const title = document.createElement('div');
    title.innerHTML = `<strong>${escapeHtml(t('recovery.title', { seat: inter.seat_handle || 'codex' }))}${srcTag}</strong> · ${escapeHtml(String(p.objective || inter.goal_id || ''))}`;
    const meta = document.createElement('div');
    meta.className = 'recovery-meta';
    const changedFiles = Array.isArray(p.changed_files) ? p.changed_files : [];
    const recParts: string[] = [];
    if (p.reason) recParts.push(String(p.reason));
    if (p.summary && String(p.summary) !== String(p.reason || '')) recParts.push(String(p.summary));
    if (changedFiles.length > 0) recParts.push(t('recovery.changedFiles', { files: changedFiles.slice(0, 6).join(', ') }));
    meta.textContent = recParts.join(' · ');
    const actions = document.createElement('div');
    actions.className = 'recovery-actions';

    const makeDecisionBtn = (decision: 'resume_from_checkpoint' | 'discard_goal', label: string, extraCls = '') => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `btn ${extraCls}`.trim();
      btn.textContent = label;
      btn.onclick = () => {
        if (!S.currentRoom) return;
        const curRoomId = S.currentRoom.room_id;
        btn.disabled = true;
        void H.dispatch({
          action: 'resolve_interaction',
          room_id: inter.room_id || curRoomId,
          interaction_id: inter.interaction_id,
          decision,
          resume_now: decision === 'resume_from_checkpoint',
          expected_goal_revision: sc.goal_revision,
          expected_attempt_id: sc.attempt_id,
          expected_workspace_anchor_hash: sc.workspace_anchor_hash,
        })
          .then(() => {
            showToast(t('recovery.resolvedToast'));
            if (isCrossRoom) void H.fetchState(S.desiredRoomId || S.currentRoom?.room_id || curRoomId, true);
          })
          .catch((err) => {
            btn.disabled = false;
            H.handleActionError(err);
          });
      };
      return btn;
    };

    actions.append(
      makeDecisionBtn('resume_from_checkpoint', t('recovery.resumeBtn'), 'primary'),
      makeDecisionBtn('discard_goal', t('recovery.discardBtn')),
    );
    card.append(title, meta, actions);
    D.elBannerSlot.appendChild(card);
  }
  if (latestDissent?.detected && Array.isArray(latestDissent.notes) && latestDissent.notes.length > 0) {
    const b = document.createElement('div');
    b.className = 'banner';
    b.innerHTML = `<strong>${escapeHtml(t('banner.notice'))}</strong> ${escapeHtml(latestDissent.notes.join(' · '))}`;
    D.elBannerSlot.appendChild(b);
  }
}

