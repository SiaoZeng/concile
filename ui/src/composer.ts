import type { Room } from './types';
import { getLocale, t } from './i18n';
import { icon } from './visual';
import { composerQueuedNoteRun, D, editDraft, getBusySeats, H, pruneStoppingRoom, reportDraftError, roomDraft, S, ST } from './state';
import {
  confirmDialog,
  decodeHtmlEntities,
  detectActiveSlash,
  formatBytes,
  mk,
  parseLeadingSlashQuery,
  providerBadgeMeta,
  resolvePreviewTargets,
  seatSupportsLiveSteer,
  showToast,
  stripModelPath,
  turnReadyForLiveSteer,
} from './utils';

const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

export async function handleAttachmentFileSelected(file: File): Promise<void> {
  if (!ST.currentRoom) return;
  if (file.size > MAX_ATTACHMENT_BYTES) {
    showToast(t('attachment.tooLarge'));
    return;
  }
  const roomId = ST.currentRoom.room_id;
  const draft = roomDraft(roomId);
  try {
    const base64Data = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const res = typeof reader.result === 'string' ? reader.result : '';
        const commaIdx = res.indexOf(',');
        resolve(commaIdx >= 0 ? res.slice(commaIdx + 1) : res);
      };
      reader.onerror = () => reject(new Error(t('attachment.readError')));
      reader.readAsDataURL(file);
    });
    const uploaded = await H.dispatch({
      action: 'upload_attachment',
      room_id: roomId,
      filename: file.name || undefined,
      mime_type: file.type || undefined,
      base64_data: base64Data,
    });
    const uploadedId = uploaded?.attachment?.attachment_id || uploaded?.attachment_id;
    if (S.drafts.get(roomId) !== draft) return;
    if (uploadedId) {
      draft.attachments.add(uploadedId);
      draft.revision++;
    }
    if (ST.currentRoom?.room_id !== roomId) return;
    updateAttachmentBar();
    updateRoutePreview();
    showToast(t('attachment.uploadedToast', { name: file.name || uploaded?.attachment?.filename || t('attachment.defaultName') }));
  } catch (err: any) {
    reportDraftError(roomId, err);
  }
}

export function updateAttachmentBar(): void {
  if (!D.elAttachmentBar) return;
  const roomId = ST.currentRoom?.room_id || '';
  const key = JSON.stringify({
    loc: getLocale(),
    roomId,
    selected: Array.from(S.drafts.get(roomId)?.attachments || []),
    items: ST.roomAttachments.map((a) => [a.attachment_id, a.filename, a.size_bytes, (a.preview || '').length]),
  });
  if (key === S.lastAttachmentKey) return;
  S.lastAttachmentKey = key;

  D.elAttachmentBar.innerHTML = '';
  if (ST.roomAttachments.length === 0 || !roomId) {
    D.elAttachmentBar.style.display = 'none';
    return;
  }
  D.elAttachmentBar.style.display = 'flex';

  for (const att of ST.roomAttachments) {
    const chip = document.createElement('div');
    chip.className = 'attachment-chip';

    const nameEl = document.createElement('span');
    nameEl.className = 'attachment-name';
    nameEl.textContent = att.filename;
    nameEl.title = `${att.filename} (${att.mime_type || t('attachment.unknownType')})`;

    const sizeEl = document.createElement('span');
    sizeEl.className = 'attachment-size';
    sizeEl.textContent = formatBytes(att.size_bytes);

    const include = document.createElement('input');
    include.type = 'checkbox';
    include.checked = roomDraft(roomId).attachments.has(att.attachment_id);
    include.title = t('attachment.include', { name: att.filename });
    include.setAttribute('aria-label', include.title);
    include.onchange = () => {
      const draft = roomDraft(roomId);
      if (include.checked) draft.attachments.add(att.attachment_id);
      else draft.attachments.delete(att.attachment_id);
      draft.revision++;
      S.lastAttachmentKey = ''; // The browser toggled the DOM outside updateAttachmentBar.
      updateRoutePreview();
    };
    chip.append(include, nameEl, sizeEl);

    const previewStr = decodeHtmlEntities(String(att.preview || '')).replace(/\s+/g, ' ').trim();
    if (previewStr) {
      const prevEl = document.createElement('span');
      prevEl.className = 'attachment-preview';
      prevEl.textContent = previewStr.length > 48 ? `${previewStr.slice(0, 48)}…` : previewStr;
      prevEl.title = previewStr.slice(0, 400);
      chip.appendChild(prevEl);
    }

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'attachment-del-btn';
    delBtn.textContent = '×';
    delBtn.title = t('attachment.deleteTitle');
    delBtn.setAttribute('aria-label', t('attachment.deleteTitle'));
    delBtn.onclick = () => {
      delBtn.disabled = true;
      void H.dispatch({
        action: 'delete_attachment',
        room_id: roomId,
        attachment_id: att.attachment_id,
      })
        .then(() => {
          S.drafts.get(roomId)?.attachments.delete(att.attachment_id);
          if (ST.currentRoom?.room_id !== roomId) return;
          showToast(t('attachment.deletedToast'));
        })
        .catch((err) => {
          delBtn.disabled = false;
          reportDraftError(roomId, err);
        });
    };
    chip.appendChild(delBtn);

    D.elAttachmentBar.appendChild(chip);
  }
}

// A hint drafted against a running or waiting seat must not silently turn into a
// fresh request when the seat finishes, starts, or moves to a different turn.
const bindings = new WeakMap<ReturnType<typeof roomDraft>, { names: string; key: string }>();
let submitLabel = '';
let reviewRoute = false;

export function submitComposer(): void {
  if (!ST.currentRoom || S.dispatching) return;
  updateRoutePreview();
  if (!reviewRoute) {
    void H.handleSend();
    return;
  }
  const roomId = ST.currentRoom.room_id;
  const draft = roomDraft(roomId);
  const revision = draft.revision;
  const preview = S.lastRoutePreviewText;
  void confirmDialog({
    title: t('composer.recheck'),
    body: D.elRoutePreview.textContent || '',
    confirmLabel: t('composer.recheck'),
  }).then(ok => {
    if (ok && ST.currentRoom?.room_id === roomId && S.drafts.get(roomId) === draft &&
      draft.revision === revision && preview === S.lastRoutePreviewText) {
      bindings.delete(draft);
      updateRoutePreview();
      D.elComposerTa.focus();
    }
  });
}

export function updateRoutePreview(): void {
  if (!ST.currentRoom) return;
  const raw = D.elComposerTa.value;
  const activeSlash = detectActiveSlash(raw);
  const isGoal = activeSlash?.cmd === 'goal';
  const group = !activeSlash && ST.currentRoom.auto_mode === 'group';
  const { targets, isMention } = resolvePreviewTargets(raw, ST.currentRoom.seat_configs, activeSlash?.cmd, group);
  const names = targets.map((t) => `@${t.handle}`).join(', ') || t('composer.noOneActive');
  const busy = getBusySeats();
  const busyTargets = targets.filter((t) => busy.has(t.handle)).map((t) => `@${t.handle}`);
  let slashTag = '';
  if (activeSlash) {
    if (activeSlash.cmd === 'goal' && activeSlash.sub === 'clear') {
      slashTag = t('composer.slashGoalClear');
    } else if (activeSlash.cmd === 'goal') {
      slashTag = t('composer.slashGoal');
    } else if (activeSlash.cmd === 'compact') {
      slashTag = t('composer.slashCompact');
    } else if (activeSlash.cmd === 'review') {
      slashTag = t('composer.slashReview');
    } else if (activeSlash.cmd === 'btw') {
      const autoOn = ST.currentRoom.auto_mode === 'consensus' || ST.currentRoom.auto_mode === 'complete';
      slashTag = t(autoOn ? 'composer.slashBtw' : 'composer.slashBtwIdle');
    } else {
      slashTag = `⚡ /${activeSlash.cmd} · `;
    }
  }
  const isUnmatchedMention = isMention && targets.length === 0;
  const limit = clampMaxRounds(ST.currentRoom.auto_max_rounds);
  const groupNames = group && targets.length > 1
    ? `${t(ST.currentRoom.serial_writers ? 'provider.groupSerial' : 'provider.roomModeParallel')} · ${names}`
    : names;
  const base = group
    ? (isUnmatchedMention ? t('composer.groupInvalid') : t('composer.groupHint', { names: groupNames, rounds: limit === 0 ? '∞' : limit }))
    : isMention
    ? `${isUnmatchedMention ? '⚠ ' : ''}${t('composer.routeTargeted', { slashTag, names })}`
    : t('composer.routeGroup', { slashTag, names });
  const matchedSlash = activeSlash
    ? H.getSlashCatalog().find((c) => c.name === `${activeSlash.cmd} ${activeSlash.sub}`) ||
      H.getSlashCatalog().find((c) => c.name === activeSlash.cmd)
    : undefined;
  let singleSeatHint = '';
  if (activeSlash && matchedSlash?.requires_single_seat && targets.length !== 1) {
    const afterSlash = raw.includes('/') ? raw.slice(raw.indexOf('/')) : '';
    const trailingMention = afterSlash.match(/@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})/);
    const seatHint = trailingMention ? `@${trailingMention[1]}` : '@seat';
    singleSeatHint = ` · ⚠ ${seatHint} /${activeSlash.cmd} …`;
  }
  const isGoalControl = isGoal && ['status', 'pause', 'clear', 'budget'].includes(activeSlash?.sub || '');
  const isGoalResume = isGoal && activeSlash?.sub === 'resume';
  const writerTargets = targets.filter((cfg) => {
    const pol = ST.effectiveSeatPolicies[cfg.handle];
    if (pol) return !pol.blocked && !pol.blocks_file_writes;
    if (cfg.plan_mode) return false;
    const mode = cfg.access_mode || ST.currentRoom?.default_access_mode || 'read-only';
    return mode !== 'read-only';
  });
  let effectiveGoalWriters = writerTargets.length;
  if (isGoalResume) {
    const resumeArg = raw.replace(/^.*\/goal\s+resume\b/i, '').trim();
    if (resumeArg) {
      effectiveGoalWriters = 1;
    } else if (ST.roomGoals.length > 0) {
      const openGoalSeats = new Set(
        ST.roomGoals
          .filter((g) => !['completed', 'cancelled', 'failed'].includes(g.status))
          .map((g) => g.seat_handle),
      );
      effectiveGoalWriters = writerTargets.filter((cfg) => openGoalSeats.has(cfg.handle)).length;
    }
  }
  const isSerialGoalWarn =
    isGoal && !isGoalControl && !ST.currentRoom.worktree_enabled && effectiveGoalWriters > 1;
  const goalSerialHint = isSerialGoalWarn ? t('composer.routeGoalSerialWarn') : '';
  const draftIds = S.drafts.get(ST.currentRoom.room_id)?.attachments;
  const hasDraftAttachments = Boolean(
    draftIds && draftIds.size > 0 && ST.roomAttachments.some((a) => draftIds.has(a.attachment_id)),
  );
  const canGuide = isMention && !activeSlash && !hasDraftAttachments;
  const queuedRun = canGuide && composerQueuedNoteRun(targets.map((cfg) => cfg.handle));
  const allTargetsQueued = Boolean(queuedRun);
  const guidanceRun = queuedRun || (
    canGuide && targets.length === 1 && seatSupportsLiveSteer(targets[0].handle, targets[0].provider) &&
    ST.activeRuns.find((r) => {
      const status = r.seat_states?.[targets[0].handle]?.status;
      return r.status === 'running' && (status === 'running' || status === 'streaming');
    })
  );
  const liveCandidate = guidanceRun && !allTargetsQueued;
  const willLiveSteer = liveCandidate && turnReadyForLiveSteer(targets[0].handle, guidanceRun.seat_states[targets[0].handle]);
  const draft = roomDraft(ST.currentRoom.room_id);
  const bound = bindings.get(draft);
  const key = guidanceRun ? JSON.stringify([guidanceRun.run_id, allTargetsQueued,
    targets.map(({ handle }) => guidanceRun.seat_states[handle]?.turn_id)]) : '';
  reviewRoute = !activeSlash && isMention && bound?.names === names && bound.key !== key;
  if (!reviewRoute) {
    if (key) bindings.set(draft, { names, key });
    else bindings.delete(draft);
  }
  const skipBusy = Boolean(activeSlash && (activeSlash.cmd === 'steer' || activeSlash.cmd === 'stop' || activeSlash.cmd === 'btw'));
  const groupQueued = group && targets.length > 0 && ST.activeRuns.some((r) =>
    r.status === 'running' && Object.values(r.seat_states || {}).some((st) => st.auto_mode === 'group'));
  const statusSuffix = allTargetsQueued
    ? t('composer.routeQueuedNoteSuffix', { queued: names })
    : liveCandidate
      ? t(willLiveSteer ? 'composer.routeLiveSteerSuffix' : 'composer.routeSteerPending', { seat: names })
      : groupQueued
        ? t('composer.groupQueued')
        : !skipBusy && busyTargets.length > 0
          ? t('composer.routeBusySuffix', { busy: busyTargets.join(', ') })
          : '';
  const until = !activeSlash && !statusSuffix && ST.currentRoom.auto_mode === 'complete';
  const nextText = `${base}${singleSeatHint}${goalSerialHint}${statusSuffix}`
    + (until ? ' · ' + t('composer.untilHint') : '');
  const tone = reviewRoute || isUnmatchedMention || isSerialGoalWarn ? 'warn' : allTargetsQueued || willLiveSteer ? 'info' : 'normal';
  submitLabel = reviewRoute ? t('composer.recheck')
    : allTargetsQueued ? t('msg.queuedNoteBtn')
    : willLiveSteer ? t('msg.steerBtn')
    : liveCandidate ? t('composer.send')
    : !activeSlash && (groupQueued || busyTargets.length) ? t('composer.enqueue') : t('composer.send');
  const button = D.elComposerActions.querySelector('.btn-primary');
  if (button && !S.dispatching && button.textContent !== submitLabel) button.textContent = submitLabel;
  const cacheKey = `${tone}|${reviewRoute}|${nextText}`;
  if (cacheKey !== S.lastRoutePreviewText) {
    S.lastRoutePreviewText = cacheKey;
    D.elRoutePreview.textContent = reviewRoute ? `${t('composer.turnChanged')} ${nextText}` : nextText;
    D.elRoutePreview.style.color =
      tone === 'warn'
        ? 'var(--color-text-warning, #9a6700)'
        : tone === 'info'
          ? 'var(--color-text-info, #0969da)'
          : '';
  }
}

function formatCompactTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${Math.round(n / 1_000)}k`;
  return String(Math.round(n));
}

export function summarizeSeatContext(usage: Record<string, any> | undefined, ctxWin: number): { label: string; level: 'ok' | 'warn' | 'danger'; percent?: number } | null {
  if (!usage || typeof usage !== 'object') return null;
  const context = (value: string) => t('composer.context', { value });
  const lastObj = usage.last && typeof usage.last === 'object' ? usage.last : null;
  const lastTok = Number(lastObj?.totalTokens ?? lastObj?.inputTokens ?? 0);
  if (ctxWin > 0 && lastTok <= 0) {
    const prefix = lastObj?.compacted ? t('composer.ctxCompacted') : '–';
    return { label: context(`${prefix} / ${formatCompactTokens(ctxWin)}`), level: 'ok' };
  }
  if (ctxWin > 0 && lastTok > 0) {
    const pct = Math.min(999, Math.round((lastTok / ctxWin) * 100));
    const level = pct >= 80 ? 'danger' : pct >= 65 ? 'warn' : 'ok';
    return { label: context(`${formatCompactTokens(lastTok)}/${formatCompactTokens(ctxWin)} · ${pct}%`), level, percent: pct };
  }
  if (usage.token_scope === 'thread') {
    return lastTok > 0 ? { label: context(formatCompactTokens(lastTok)), level: 'ok' } : null;
  }
  const totalTok = Number(usage.total_tokens ?? usage.totalTokens ?? 0);
  const cacheTok = Number(usage.cache_read_tokens ?? 0);
  const base = usage.compact_baseline && typeof usage.compact_baseline === 'object' ? usage.compact_baseline : null;
  const baseTotal = Number(base?.total_tokens ?? 0);
  const baseCache = Number(base?.cache_read_tokens ?? 0);
  const deltaTok = base && totalTok >= baseTotal ? totalTok - baseTotal : totalTok;
  const deltaCache = base && cacheTok >= baseCache ? cacheTok - baseCache : cacheTok;
  if (totalTok > 0) {
    if (base && deltaTok === 0 && deltaCache === 0) {
      return { label: t('composer.ctxCompacted'), level: 'ok' };
    }
    const level = deltaTok >= 3_500_000 || deltaCache >= 45_000_000 ? 'danger' : deltaTok >= 1_500_000 ? 'warn' : 'ok';
    return { label: `${base ? 'Δ' : ''}${formatCompactTokens(deltaTok)} tok`, level };
  }
  return null;
}

const DEFAULT_AUTO_MAX_ROUNDS = 12;
const MAX_AUTO_MAX_ROUNDS = 120;
export const AUTO_ROUND_CHOICES: readonly number[] = [0, 3, 6, 12, 30, 60, 120];

export function clampMaxRounds(raw: unknown): number {
  // Avoid implicit conversions such as Number(false) and truncating 0.5 to an unlimited cap.
  const n = typeof raw === 'string' && /^[+-]?\d+$/.test(raw) ? Number(raw) : raw;
  if (typeof n !== 'number' || !Number.isInteger(n)) return DEFAULT_AUTO_MAX_ROUNDS;
  return n === 0 ? 0 : Math.max(1, Math.min(MAX_AUTO_MAX_ROUNDS, n));
}

function saveNextRun(room_id: string, patch: { auto_max_rounds: number } | { auto_mode: NonNullable<Room['auto_mode']> }) {
  H.optimisticRoomPatch(room_id, patch);
  void H.dispatch({ action: 'update_room', room_id, ...patch }).catch(H.handleActionError);
}

function nextRunSelect(room: Room) {
  const curMaxRounds = clampMaxRounds(room.auto_max_rounds);
  const rSel = mk('select', 'effort-quick-sel rounds-quick-sel');
  const group = room.auto_mode === 'group';
  rSel.title = t(group ? 'provider.groupRounds' : 'provider.autoRoundsTitle');
  rSel.setAttribute('aria-label', rSel.title);
  const roundChoices = group ? [1, ...AUTO_ROUND_CHOICES] : [...AUTO_ROUND_CHOICES];
  if (!roundChoices.includes(curMaxRounds)) roundChoices.push(curMaxRounds);
  // Keep nonstandard saved limits visible until the user changes them.
  roundChoices.sort((a, b) => a - b);
  for (const n of roundChoices) {
    const opt = mk('option');
    opt.value = String(n);
    opt.textContent = n === 0 ? t('provider.autoRoundsUnlimited') : t('provider.autoRoundsOption', { n });
    if (n === curMaxRounds) opt.selected = true;
    rSel.appendChild(opt);
  }
  rSel.onchange = () => {
    const curRoom = ST.currentRoom;
    const nextR = clampMaxRounds(rSel.value);
    if (curRoom?.room_id !== room.room_id || nextR === clampMaxRounds(curRoom.auto_max_rounds)) return;
    saveNextRun(curRoom.room_id, { auto_max_rounds: nextR });
  };
  return rSel;
}

export function updateMentionBar(): void {
  if (!ST.currentRoom) return;
  const room = ST.currentRoom;
  const sessSummary = ST.seatSessions.map((ss) => [ss.seat_handle, ss.external_thread_id || '', ss.last_usage || null, ss.context_gaps]);
  const busy = getBusySeats();
  const compact = H.getSlashCatalog().find((c) => c.name === 'compact');
  const key = JSON.stringify({
    loc: getLocale(),
    roomId: room.room_id,
    rounds: room.auto_max_rounds,
    autoMode: room.auto_mode || 'off',
    seats: room.seat_configs.map((c) => [c.handle, c.provider, c.model, c.effort, c.access_mode, Boolean(c.plan_mode), c.label, c.profile, c.hermes_provider || '', c.enabled]),
    sessSummary, busy: [...busy], compact: compact?.seat_capabilities,
    goals: ST.roomGoals.map(g => [g.goal_id, g.revision, g.status]),
  });
  if (key === S.lastMentionKey) {
    updateRoutePreview();
    return;
  }
  S.lastMentionKey = key;

  D.elMentionBar.innerHTML = '';
  D.elRunMode.replaceChildren();
  const insertMention = (token: string) => {
    const cur = D.elComposerTa.value.replace(/^\s*@all[:,]?(?:\s+|$)/i, '');
    const activeSlash = detectActiveSlash(cur);
    const matchedSlash = activeSlash
      ? H.getSlashCatalog().find((c) => c.name === `${activeSlash.cmd} ${activeSlash.sub}`) ||
        H.getSlashCatalog().find((c) => c.name === activeSlash.cmd)
      : undefined;
    if (matchedSlash?.requires_single_seat) {
      const stripped = cur.replace(/^(@[A-Za-z0-9\u4e00-\u9fff._-]+\s+)+/, '');
      editDraft(`${token} ${stripped}`);
    } else if (!cur.trimStart().toLowerCase().startsWith(`${token.toLowerCase()} `)) {
      editDraft(`${token} ${cur}`);
    }
    D.elComposerTa.focus();
    updateRoutePreview();
  };

  const slashChip = mk('button', 'mention-chip slash-chip');
  slashChip.append(icon('cmd'), mk('span', '', t('composer.commandsChip')));
  slashChip.setAttribute('aria-label', t('composer.commandsChip'));
  slashChip.title = t('composer.commandsTitle');
  slashChip.onclick = () => {
    if (S.slashPopupOpen) {
      H.closeSlashPopup();
    } else {
      const cur = D.elComposerTa.value;
      if (!parseLeadingSlashQuery(cur)) {
        const prefix =
          cur.match(/^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/)?.[1] || '';
        const rest = cur.slice(prefix.length);
        if (!rest.startsWith('/')) {
          editDraft(rest.trim() ? `${prefix}/ ${rest}` : `${prefix}/`);
        }
      }
      D.elComposerTa.focus();
      H.updateSlashPopup(true);
    }
  };

  const attachChip = mk('button', 'mention-chip attach-chip');
  attachChip.append(icon('clip'));
  attachChip.setAttribute('aria-label', t('composer.attachChip'));
  attachChip.title = t('composer.attachTitle');
  attachChip.onclick = () => D.elAttachInput.click();

  const recipients = mk('select', 'recipient-select');
  recipients.title = t('composer.recipients');
  recipients.setAttribute('aria-label', recipients.title);
  recipients.add(new Option('@', ''));
  recipients.add(new Option(t('composer.allChip'), '@all'));
  for (const cfg of room.seat_configs) {
    if (!cfg.enabled) continue;
    const token = '@' + cfg.handle;
    const tag = stripModelPath(cfg.model || '') || cfg.label || providerBadgeMeta(cfg.provider).short;
    recipients.add(new Option(`${token} · ${tag}`, token));
  }
  recipients.onchange = () => {
    const token = recipients.value;
    recipients.value = '';
    if (token === '@all') {
      editDraft(D.elComposerTa.value.replace(/^\s*(@[A-Za-z0-9\u4e00-\u9fff._-]+[:,]?(?:\s+|$))+/, ''));
      D.elComposerTa.focus();
      updateRoutePreview();
    } else if (token) insertMention(token);
  };
  const route = mk('div', 'route-line');
  route.append(recipients, D.elRoutePreview);
  const tools = mk('div', 'compose-tools');
  tools.append(attachChip, slashChip);
  const settings = mk('div', 'compose-settings');
  D.elMentionBar.append(route, tools, settings);

  // Quick room-wide thinking effort switcher
  const enabledSeats = room.seat_configs.filter((c) => c.enabled);
  if (enabledSeats.length > 0) {
    const efforts = new Set(enabledSeats.map((c) => (c.effort || 'medium').toLowerCase()));
    let commonEffort = efforts.size === 1 ? Array.from(efforts)[0] : '';
    let effortLevels = ['low', 'medium', 'high', 'xhigh', 'max'];
    if (commonEffort && !effortLevels.includes(commonEffort)) {
      effortLevels.push(commonEffort);
    }
    // A room-wide choice must work on every enabled Claude seat, even when the list is empty.
    const cat = ST.catalog?.providers?.claude;
    for (const seat of enabledSeats) {
      if (seat.provider !== 'claude' || !cat) continue;
      const model = cat.models?.find(m => m.id === (seat.model || 'opus'));
      const levels = model && model.verification !== 'incompatible' && (model.efforts ?? cat.defaultEfforts);
      effortLevels = effortLevels.filter(e => levels && levels.includes(e));
    }
    if (!effortLevels.includes(commonEffort)) commonEffort = '';
    const effSel = document.createElement('select');
    const isHeavy = commonEffort === 'xhigh' || commonEffort === 'max' || commonEffort === 'ultra';
    effSel.className = `effort-quick-sel${isHeavy ? ' effort-heavy' : ''}`;
    effSel.title = t('composer.effortTitle');
    effSel.setAttribute('aria-label', t('composer.effortTitle'));
    if (!commonEffort) {
      const mixedOpt = mk('option');
      mixedOpt.value = '';
      mixedOpt.textContent = `⚡ ${t('composer.effortMixed')}`;
      mixedOpt.selected = true;
      effSel.appendChild(mixedOpt);
    }
    for (const lvl of effortLevels) {
      const opt = mk('option');
      opt.value = lvl;
      opt.textContent = `⚡ ${lvl}`;
      if (lvl === commonEffort) opt.selected = true;
      effSel.appendChild(opt);
    }
    effSel.onchange = () => {
      const curRoom = ST.currentRoom;
      if (!curRoom || !effSel.value) return;
      const nextEffort = effSel.value;
      const next = curRoom.seat_configs.map((s) => (s.enabled ? { ...s, effort: nextEffort } : s));
      void H.saveSeats(next);
    };
    if (effortLevels.length) settings.appendChild(effSel);
  }

  // Only show the conversation mode when the server provides it.
  if (room.auto_mode !== undefined) {
    const curAuto = room.auto_mode;
    const autoSel = mk('select', `effort-quick-sel auto-quick-sel${curAuto !== 'off' ? ' auto-active' : ''}`);
    autoSel.title = t('composer.autoTitle');
    autoSel.setAttribute('aria-label', t('composer.autoTitle'));
    for (const [val, labelKey] of [
      ['group', 'composer.autoGroup'],
      ['off', 'composer.autoOff'],
      ['consensus', 'composer.autoConsensus'],
      ['complete', 'composer.autoComplete'],
    ] as const) {
      if (val === 'consensus' && curAuto !== val) continue;
      const opt = mk('option');
      opt.value = val;
      opt.textContent = t(labelKey);
      if (val === curAuto) opt.selected = true;
      autoSel.appendChild(opt);
    }
    autoSel.onchange = () => {
      const curRoom = ST.currentRoom;
      const nextAuto = autoSel.value as typeof curAuto;
      if (curRoom?.room_id !== room.room_id || (curRoom.auto_mode || 'off') === nextAuto) return;
      saveNextRun(curRoom.room_id, { auto_mode: nextAuto });
    };
    D.elRunMode.appendChild(autoSel);
    if (curAuto !== 'off') D.elRunMode.appendChild(nextRunSelect(room));
  }

  // Compact context-usage chips with 1-click `/compact`
  const enabledSet = new Set(enabledSeats.map((c) => c.handle));
  for (const ss of ST.seatSessions) {
    if (!enabledSet.has(ss.seat_handle) || !ss.external_thread_id) continue;
    const ctxWin = Number(ss.last_usage?.modelContextWindow ?? ss.last_usage?.context_window ?? 0);
    const summary = summarizeSeatContext(ss.last_usage, ctxWin);
    if (!summary) continue;
    const seatHandle = ss.seat_handle;
    const ctxBtn = document.createElement('button');
    ctxBtn.type = 'button';
    ctxBtn.className = `ctx-chip${summary.level !== 'ok' ? ` ${summary.level}` : ''}`;
    ctxBtn.textContent = `${seatHandle}: ${summary.label}`;
    ctxBtn.title = t('composer.compactTooltip', { seat: seatHandle });
    if (ctxWin > 0) {
      ctxBtn.title = t('composer.ctxReported', { tokens: ctxWin }) + '\n' + ctxBtn.title;
      ctxBtn.setAttribute('aria-description', ctxBtn.title);
    }
    const cap = compact?.seat_capabilities?.[seatHandle];
    if (cap?.available === false) {
      ctxBtn.disabled = true;
      ctxBtn.title = cap.reason || summary.label;
      ctxBtn.setAttribute('aria-description', ctxBtn.title);
    }
    ctxBtn.onclick = () => {
      const curRoom = ST.currentRoom;
      if (!curRoom) return;
      void H.dispatch({
        action: 'send',
        room_id: curRoom.room_id,
        prompt: `@${seatHandle} /compact`,
      }).catch(H.handleActionError);
    };
    settings.appendChild(ctxBtn);
  }

  const review = (seat: string, label: string, body: () => string, submit: () => Promise<unknown>, disabled = false) => {
    const button = document.createElement('button');
    button.className = 'ctx-chip warn';
    button.type = 'button';
    button.textContent = label;
    button.disabled = disabled || busy.has(seat);
    button.onclick = async () => {
      button.disabled = true;
      try {
        if (await confirmDialog({ title: label, body: body(), confirmLabel: label })
            && button.isConnected && room.room_id === ST.currentRoom?.room_id && !getBusySeats().has(seat)) {
          await submit();
        }
      } catch (error) {
        H.handleActionError(error);
      } finally {
        button.disabled = disabled || getBusySeats().has(seat);
      }
    };
    settings.appendChild(button);
  };
  for (const ss of ST.seatSessions) {
    const seat = ss.seat_handle;
    if (!enabledSet.has(seat)) continue;
    for (const gap of ss.context_gaps || []) {
      const label = t(gap.requested ? 'ctx.queued' : 'ctx.fetch', { seat, seq: gap.seq });
      review(seat, label, () => t('ctx.next', { ranges: gap.missing.map(([a,b]) => `[${a},${b})`).join(', '), count: gap.chars }),
        () => H.dispatch({ action: 'request_context_gap', room_id: room.room_id, seat_handle: seat, seq: gap.seq, revision: gap.revision }),
        gap.requested || busy.size > 0);
    }
  }
  for (const goal of ST.roomGoals) {
    const seat = goal.seat_handle;
    const id = goal.checkpoint?.review_event_id;
    if (!id || !goal.revision || !['blocked', 'paused', 'budget_limited'].includes(goal.status)) continue;
    review(seat, t('ctx.accept', { seat }), () => [
      goal.objective, S.allEvents.find(ev => ev.event_id === id)?.content || t('ctx.unloaded'),
    ].join('\n\n'), () => H.dispatch({ action: 'confirm_goal', room_id: room.room_id, goal_id: goal.goal_id,
      expected_goal_revision: goal.revision }));
  }
  updateRoutePreview();
}

export function updateComposerActions(): void {
  if (!ST.currentRoom) return;
  const isRunning = ST.activeRuns.some((r) => r.status === 'running');
  pruneStoppingRoom(ST.currentRoom.room_id);
  const canDiscuss = S.allEvents.length > 0 && ST.currentRoom.auto_mode !== 'group';
  const stopping = S.stoppingRooms.has(ST.currentRoom.room_id);
  const key = `${getLocale()}:${S.dispatching}:${isRunning}:${canDiscuss}:${ST.currentRoom.room_id}:${stopping}`;
  if (key === S.lastActionKey) return;
  S.lastActionKey = key;
  H.syncAutopilotPauseCards?.();

  const roomId = ST.currentRoom.room_id;
  D.elComposerActions.innerHTML = '';

  const sendBtn = document.createElement('button');
  sendBtn.className = 'btn btn-primary';
  sendBtn.disabled = S.dispatching;
  sendBtn.textContent = S.dispatching ? t('composer.sending') : submitLabel || t('composer.send');
  sendBtn.onclick = submitComposer;
  D.elComposerActions.appendChild(sendBtn);

  if (isRunning) {
    const stopBtn = document.createElement('button');
    stopBtn.className = 'btn btn-danger';
    stopBtn.textContent = stopping ? t('composer.stopping') : t('composer.stop');
    stopBtn.disabled = stopping;
    stopBtn.onclick = () => void H.requestStop(roomId);
    D.elComposerActions.appendChild(stopBtn);
  } else if (canDiscuss) {
    const discBtn = document.createElement('button');
    discBtn.className = 'btn';
    discBtn.title = t('composer.discussTitle');
    discBtn.textContent = t('composer.discuss');
    discBtn.onclick = () => void H.handleDiscuss();
    D.elComposerActions.appendChild(discBtn);
  }
}

