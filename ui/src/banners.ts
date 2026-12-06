import { getLocale, t, type MessageKey } from './i18n';
import { escapeHtml } from './markdown';
import { D, H, S } from './state';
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
    if (!S.currentRoom) return;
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

function updateAlertBanners(): void {
  const alertSlot = D.elAlertSlot || D.elBannerSlot;
  const alertKey = JSON.stringify([getLocale(), S.httpAuthRequired, S.httpAuthError, S.statusError]);
  if (alertKey === S.lastAlertKey) return;
  S.lastAlertKey = alertKey;
  alertSlot.innerHTML = '';

  if (S.httpAuthRequired) {
    const b = mk('div', 'banner error');
    b.innerHTML = `<strong>${escapeHtml(t('auth.requiredTitle'))}:</strong> ${escapeHtml(S.httpAuthError || t('auth.requiredBody'))}`;
    alertSlot.appendChild(b);
    return;
  }
  if (S.statusError) {
    const b = mk('div', 'banner error');
    const closeBtn = mk('button', 'banner-close', '×');
    closeBtn.setAttribute('aria-label', t('worktree.closePreview'));
    closeBtn.onclick = () => {
      S.statusError = '';
      S.statusErrorSource = '';
      updateBanners();
    };
    b.append(mk('span', 'banner-text', S.statusError), closeBtn);
    alertSlot.appendChild(b);
  }
}

export function updateBanners(): void {
  // Critical auth & error alerts always render immediately into D.elAlertSlot, never suppressed by form focus.
  updateAlertBanners();
  const bodySlot = D.elInteractiveBannerSlot || D.elBannerSlot;
  if (S.httpAuthRequired) {
    if (S.lastBannerKey !== '__auth__') {
      S.lastBannerKey = '__auth__';
      bodySlot.innerHTML = '';
    }
    return;
  }

  const latestDissent = S.latestRuns[0]?.dissent;
  const hasActivePreview = Boolean(
    S.worktreePatchPreview && S.currentRoom && S.worktreePatchPreview.room_id === S.currentRoom.room_id,
  );
  // O(1) fast path for normal rooms with no active interactions, workflows, worktrees, or dissent.
  if (
    !latestDissent?.detected &&
    S.pendingInteractions.length === 0 &&
    S.workspaceRecoveryInteractions.length === 0 &&
    S.roomWorkflows.length === 0 &&
    S.roomWorktrees.length === 0 &&
    !hasActivePreview
  ) {
    if (S.lastBannerKey !== '__empty__') {
      S.lastBannerKey = '__empty__';
      bodySlot.innerHTML = '';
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
    enabledSeats: (S.currentRoom?.seat_configs || []).filter((s) => s.enabled).map((s) => s.handle),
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
  if (deferPanelRefreshOnBlur(bodySlot, () => { S.lastBannerKey = ''; updateBanners(); })) {
    return;
  }
  S.lastBannerKey = key;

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
        mk('span', 'wf-kind', `${t('workflow.label')}: ${wf.kind || 'workflow'}`),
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
      if (S.currentRoom && ['created', 'paused', 'failed', 'rejected', 'verifying', 'running'].includes(stNorm)) {
        const room = S.currentRoom;
        const configuredVerifier =
          wf.verifier_seat && room.seat_configs.some((seat) => seat.enabled && seat.handle === wf.verifier_seat)
            ? wf.verifier_seat
            : undefined;
        const verifier = configuredVerifier || room.seat_configs.find((seat) =>
          seat.enabled && seat.handle !== wf.builder_seat && !wf.steps?.some((step) => step.seat === seat.handle))?.handle;
        const verify = stNorm === 'verifying';
        pill.appendChild(mkActionBtn(
          verify && verifier ? `${t('workflow.verify')} · @${verifier}` : t(verify ? 'workflow.verify' : 'workflow.resume'),
          '',
          () => H.dispatch({
            action: 'workflow_action', subaction: verify ? 'verify' : 'resume', room_id: room.room_id,
            payload: { workflow_id: wf.workflow_id, verifier_seat: verifier },
          }),
          { disabled: (verify && !verifier) || S.activeRuns.some((r) => r.status === 'running' && r.run_id === wf.driver_run_id) },
        ));
      }
      wfStrip.appendChild(pill);
    }
    bodySlot.appendChild(wfStrip);
  }

  // Compact Worktree status strip (P2-E2)
  if (S.roomWorktrees.length > 0 && S.currentRoom) {
    const wtRoomId = S.currentRoom.room_id;
    const wtBar = mk('div', 'worktree-bar');
    const row = mk('div', 'worktree-row');
    row.appendChild(mk('span', 'worktree-title', t('worktree.label')));

    for (const wt of S.roomWorktrees) {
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

    if (activePreview) {
      const prevBox = mk('div', 'worktree-preview');
      const prevHead = mk('div', 'worktree-preview-head');
      prevHead.appendChild(mk('strong', undefined, t('worktree.previewTitle', { seat: activePreview.seat_handle })));
      if (activePreview.base_commit) prevHead.appendChild(mk('span', 'interaction-kv-pill', `base ${activePreview.base_commit.slice(0, 10)}`));
      if (activePreview.patch_sha256) prevHead.appendChild(mk('span', 'interaction-kv-pill', `sha256 ${activePreview.patch_sha256.slice(0, 10)}`));
      if (typeof activePreview.can_apply === 'boolean') {
        prevHead.appendChild(mk(
          'span',
          `interaction-kv-pill ${activePreview.can_apply ? 'ok' : 'warn'}`,
          activePreview.can_apply ? t('worktree.canApplyYes') : t('worktree.canApplyNo'),
        ));
      }
      if (activePreview.can_apply && activePreview.changed_files?.length && activePreview.base_commit && activePreview.patch_sha256) {
        const applyBtn = mk('button', 'btn btn-primary btn-xs', t('worktree.confirmApply'));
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
      const closeBtn = mk('button', 'btn btn-xs', t('worktree.closePreview'));
      closeBtn.style.marginLeft = 'auto';
      closeBtn.onclick = () => { S.worktreePatchPreview = null; S.lastBannerKey = ''; updateBanners(); };
      prevHead.appendChild(closeBtn);

      const bodyText = activePreview.diff_text || activePreview.diff_stat ||
        (activePreview.changed_files?.length ? activePreview.changed_files.join('\n') : t('worktree.noChanges'));
      prevBox.append(prevHead, mk('pre', 'worktree-preview-code', bodyText.slice(0, 8000)));
      wtBar.appendChild(prevBox);
    }

    bodySlot.appendChild(wtBar);
  }

  for (const inter of interactiveItems) {
    const card = mk('div', `banner interaction ${inter.kind === 'approval' ? 'approval' : 'user-input'}`);
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const title = mk('div');
    const titleKey = inter.kind === 'user_input' ? 'interaction.userInputTitle' : 'interaction.approvalTitle';
    const methodLabel = String(p.method || p.params?.tool_name || '');
    title.innerHTML = `<strong>${escapeHtml(t(titleKey, { seat: inter.seat_handle || 'agent' }))}</strong>${methodLabel ? ' · ' + escapeHtml(methodLabel) : ''}`;
    const meta = mk('div', 'recovery-meta');
    const params = p.params || {};
    meta.appendChild(mk('pre', undefined, JSON.stringify(params, null, 2)));
    const actions = mk('div', 'recovery-actions');
    const resolvePayload = (decision: string, extra: Record<string, any> = {}) => ({
      action: 'resolve_interaction',
      room_id: S.currentRoom?.room_id,
      interaction_id: inter.interaction_id,
      seat_handle: inter.seat_handle,
      decision,
      expected_policy_hash: sc.policy_hash,
      expected_provider_request_id: sc.provider_request_id,
      ...extra,
    });

    if (inter.kind === 'approval') {
      actions.append(
        mkActionBtn(t('interaction.approveBtn'), 'primary', () => H.dispatch(resolvePayload('approve')), { toastKey: 'interaction.resolvedToast' }),
        mkActionBtn(t('interaction.denyBtn'), '', () => H.dispatch(resolvePayload('deny')), { toastKey: 'interaction.resolvedToast' }),
      );
    } else {
      const form = mk('form');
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
        if (!S.currentRoom || submitBtn.disabled) return;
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
      actions.appendChild(form);
    }
    card.append(title, meta, actions);
    bodySlot.appendChild(card);
  }

  // Rewind confirmation cards (`rewind_confirm`)
  for (const inter of rewindItems) {
    const card = mk('div', 'banner interaction rewind');
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const targetSeq = p.target_seq ?? sc.target_seq ?? 0;
    const rewindScope = String(p.rewind_scope || sc.rewind_scope || 'chat_only');
    const gitVerified = Boolean(p.git_verified);
    const baseHead = String(p.base_head || '').slice(0, 10);
    const expectedAnchorHash = sc.workspace_anchor_hash || p.workspace_anchor_hash || undefined;

    const title = mk('div');
    title.appendChild(mk('strong', undefined, t('interaction.rewindTitle', { seq: targetSeq })));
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

    const actions = mk('div', 'recovery-actions');
    const runRewind = (decision: 'confirm_chat_only' | 'confirm_chat_and_files' | 'cancel') => {
      const payloadArgs: Record<string, any> = {
        action: 'resolve_interaction',
        room_id: S.currentRoom?.room_id,
        interaction_id: inter.interaction_id,
        decision,
      };
      if (expectedAnchorHash) payloadArgs.expected_workspace_anchor_hash = expectedAnchorHash;
      return H.dispatch(payloadArgs);
    };
    actions.append(
      mkActionBtn(t('interaction.rewindChatOnlyBtn'), 'btn-primary', () => runRewind('confirm_chat_only'), { toastKey: 'interaction.resolvedToast' }),
      mkActionBtn(t('interaction.rewindChatAndFilesBtn'), 'btn-danger', () => runRewind('confirm_chat_and_files'), {
        disabled: !gitVerified,
        title: gitVerified ? undefined : t('interaction.rewindGitUnverified'),
        toastKey: 'interaction.resolvedToast',
      }),
      mkActionBtn(t('interaction.cancelBtn'), '', () => runRewind('cancel'), { toastKey: 'interaction.resolvedToast' }),
    );
    card.append(title, kvRow);
    if (meta.textContent) card.appendChild(meta);
    card.appendChild(actions);
    bodySlot.appendChild(card);
  }

  // Handover confirmation cards (`handover_confirm`)
  for (const inter of handoverItems) {
    const card = mk('div', 'banner interaction handover');
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const expectedGoalRevision = sc.goal_revision ?? p.goal_revision;
    const expectedPolicyHash = sc.policy_hash || p.target_policy?.policy_hash || undefined;

    const title = mk('div');
    title.appendChild(mk('strong', undefined, t('interaction.handoverTitle', {
      source: String(p.source_seat || sc.source_seat || 'agent'),
      target: String(p.target_seat || sc.target_seat || inter.seat_handle || 'agent'),
      provider: String(p.target_provider || sc.target_provider || 'provider'),
    })));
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
    const actions = mk('div', 'recovery-actions');
    const runHandover = (decision: 'approve' | 'deny') => {
      const payloadArgs: Record<string, any> = {
        action: 'resolve_interaction',
        room_id: S.currentRoom?.room_id,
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
    actions.append(
      mkActionBtn(t('interaction.approveBtn'), 'btn-primary', () => runHandover('approve'), { toastKey: 'interaction.resolvedToast' }),
      mkActionBtn(t('interaction.denyBtn'), 'btn-danger', () => runHandover('deny'), { toastKey: 'interaction.resolvedToast' }),
    );
    card.append(title, objEl, kvRow, preview, actions);
    bodySlot.appendChild(card);
  }

  for (const inter of recoveryItems) {
    const card = mk('div', 'banner recovery');
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const isCrossRoom = Boolean(S.currentRoom && inter.room_id && inter.room_id !== S.currentRoom.room_id);
    const srcTag = isCrossRoom ? ` (${escapeHtml(String(p.source_room_title || inter.room_id))})` : '';
    const title = mk('div');
    title.innerHTML = `<strong>${escapeHtml(t('recovery.title', { seat: inter.seat_handle || 'codex' }))}${srcTag}</strong> · ${escapeHtml(String(p.objective || inter.goal_id || ''))}`;
    const changedFiles = Array.isArray(p.changed_files) ? p.changed_files : [];
    const recParts: string[] = [];
    if (p.reason) recParts.push(String(p.reason));
    if (p.summary && String(p.summary) !== String(p.reason || '')) recParts.push(String(p.summary));
    if (changedFiles.length > 0) recParts.push(t('recovery.changedFiles', { files: changedFiles.slice(0, 6).join(', ') }));
    const meta = mk('div', 'recovery-meta', recParts.join(' · '));
    const actions = mk('div', 'recovery-actions');
    const curRoomId = S.currentRoom?.room_id || '';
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
      ? () => { void H.fetchState(S.desiredRoomId || S.currentRoom?.room_id || curRoomId, true); }
      : undefined;
    actions.append(
      mkActionBtn(t('recovery.resumeBtn'), 'primary', () => runRecovery('resume_from_checkpoint'), { toastKey: 'recovery.resolvedToast', onDone }),
      mkActionBtn(t('recovery.discardBtn'), '', () => runRecovery('discard_goal'), { toastKey: 'recovery.resolvedToast', onDone }),
    );
    card.append(title, meta, actions);
    bodySlot.appendChild(card);
  }
  if (latestDissent?.detected && Array.isArray(latestDissent.notes) && latestDissent.notes.length > 0) {
    const b = mk('div', 'banner');
    b.innerHTML = `<strong>${escapeHtml(t('banner.notice'))}</strong> ${escapeHtml(latestDissent.notes.join(' · '))}`;
    bodySlot.appendChild(b);
  }
}

