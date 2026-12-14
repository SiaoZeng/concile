import { openWork, syncReview } from './work';
import { turnUsage } from './costs';
import { localizedSeatStatus, t } from './i18n';
import { escapeHtml, renderMarkdownHtml } from './markdown';
import { D, H, hasRunningRun, S, ST, updateEmptyStateFlag } from './state';
import type { ConcileEvent, Room, SeatConfig } from './types';
import { accessLabel, formatTime, mk, providerBadgeMeta, providerClass, showToast, stripModelPath } from './utils';

export function tokenHint(input: number, output: number, cached?: number): string {
  const hint = t('telemetry.inOutTokens', { in: input.toLocaleString(), out: output.toLocaleString() });
  if (cached == null || !Number.isSafeInteger(cached) || cached < 0 || cached > input) return hint;
  return hint + '\n' + t('telemetry.cache', {
    cached: cached.toLocaleString(), fresh: (input - cached).toLocaleString(),
  });
}

function createCommittedNode(ev: ConcileEvent, seatByHandle: Map<string, SeatConfig>): HTMLElement {
  if (ev.author_seat === 'user' && ev.kind === 'question') {
    const isLongDoc =
      ev.content.length > 1000 ||
      /(?:^|\n)(?:#{1,4}\s|\|[^|\n]+\|[ \t]*\n[ \t]*\|[\s:-]+\|)/m.test(ev.content);
    const u = mk('div', isLongDoc ? 'user-msg long-doc' : 'user-msg');
    const meta = mk('div', 'user-msg-meta');
    const targetText = ev.target_seats.length > 0 ? ev.target_seats.map((t) => `@${t}`).join(', ') : t('msg.allTargets');
    const slashMeta = ev.metadata?.slash as { name?: string; subcommand?: string } | undefined;
    const slashTag = slashMeta?.name
      ? `<span class="pill slash-pill">/${escapeHtml(slashMeta.name)}${slashMeta.subcommand ? ' ' + escapeHtml(slashMeta.subcommand) : ''}</span>`
      : '';
    const lenTag =
      ev.content.length > 2000
        ? `<span class="pill">${escapeHtml(t('msg.charsK', { k: (ev.content.length / 1000).toFixed(1) }))}</span>`
        : '';
    meta.innerHTML = `<strong>${escapeHtml(t('msg.you'))}</strong><span class="target-badge">→ ${escapeHtml(targetText)}</span>${slashTag}${lenTag}<span>${formatTime(ev.created_at)}</span>`;

    const bodyWrap = mk('div', 'user-msg-body-wrap');
    const body = mk('div', 'md-root');
    body.innerHTML = renderMarkdownHtml(ev.content, false);
    bodyWrap.appendChild(body);
    u.append(meta, bodyWrap);

    if (ev.content.length > 2600) {
      bodyWrap.classList.add('collapsed');
      const toggleBtn = mk('button', 'expand-doc-btn', t('msg.expand'));
      toggleBtn.onclick = () => {
        const isCollapsed = bodyWrap.classList.toggle('collapsed');
        toggleBtn.textContent = isCollapsed ? t('msg.expand') : t('msg.collapse');
      };
      u.appendChild(toggleBtn);
    }
    return u;
  }

  if (ev.kind === 'system_note') {
    if (ev.metadata?.queued_guidance) {
      const u = mk('div', 'user-msg queued-note');
      const meta = mk('div', 'user-msg-meta');
      const tag = mk('strong', undefined, t('msg.queuedNoteTag'));
      const recips = Array.isArray(ev.target_seats) && ev.target_seats.length
        ? ev.target_seats.map((h) => `@${h}`).join(', ')
        : '';
      const tm = mk('span', 'msg-time', `${recips ? `→ ${recips} · ` : ''}${formatTime(ev.created_at)}`);
      meta.append(tag, tm);
      const body = mk('div', 'queued-note-body');
      body.textContent =
        typeof ev.metadata?.note_body === 'string' && ev.metadata.note_body.trim()
          ? ev.metadata.note_body
          : ev.content;
      u.append(meta, body);
      return u;
    }
    if (ev.metadata?.partial_checkpoint || ev.metadata?.terminal_notice) {
      const hasPartial = ev.metadata?.partial_checkpoint === true && ev.metadata?.has_partial_text !== false;
      const cfg = seatByHandle.get(ev.author_seat);
      const prov = String(ev.metadata?.provider || cfg?.provider || ev.author_seat);
      const card = mk('div', `msg-card partial-checkpoint ${providerClass(prov, ev.author_seat)}`);

      const head = mk('div', 'msg-head');

      const dot = mk('span', `dot ${providerClass(prov, ev.author_seat)}`);
      const sp = mk('span', 'speaker', `@${ev.author_seat}`);
      const pMeta = providerBadgeMeta(prov);
      const pb = mk('span', `provider-badge ${pMeta.cls}`, `${pMeta.icon} ${pMeta.short}`);
      head.append(dot, sp, pb);

      const badge = mk('span', 'pill warn', hasPartial ? t('msg.partialCheckpoint') : t('msg.terminalErrorNotice'));
      head.appendChild(badge);

      const model = stripModelPath(String(ev.metadata?.model || cfg?.model || ''));
      if (model && model.toLowerCase() !== ev.author_seat.toLowerCase()) {
        const mp = mk('span', 'pill', model);
        head.appendChild(mp);
      }
      const rawTermStatus = String(ev.metadata?.terminal_status || '').trim().toLowerCase();
      const errNote = String(ev.metadata?.error || '').trim();
      const termStatus =
        rawTermStatus && !['streaming', 'running', 'queued'].includes(rawTermStatus)
          ? rawTermStatus
          : rawTermStatus
            ? errNote
              ? 'error'
              : 'interrupted'
            : '';
      if (termStatus) {
        const stPill = mk('span', 'pill', localizedSeatStatus(termStatus));
        head.appendChild(stPill);
      }

      const timeEl = mk('span', 'msg-time', formatTime(ev.created_at));
      head.appendChild(timeEl);
      card.appendChild(head);

      if (errNote) {
        const errDiv = mk('div', 'partial-checkpoint-err', errNote);
        card.appendChild(errDiv);
      }

      if (hasPartial || !errNote) {
        const body = mk('div', 'md-root');
        body.innerHTML = renderMarkdownHtml(ev.content, false);
        card.appendChild(body);
      }
      return card;
    }
    if (ev.metadata?.autopilot && ev.metadata?.autopilot_event === 'stop_andon' && ev.metadata?.reason_code !== 'auto_off') {
      const reasonCode = String(ev.metadata?.reason_code || '');
      const eventRoomId = ev.room_id;
      const pauseAutoMode = String(ev.metadata?.auto_mode || '');
      const note = mk('div', 'sys-note autopilot-paused');
      note.dataset.pauseSeq = String(ev.seq);
      note.dataset.pauseRoom = eventRoomId;
      note.dataset.pauseReason = reasonCode;
      const txt = mk('span', undefined, ev.display_content ?? ev.content);
      note.appendChild(txt);
      if (reasonCode === 'work_pending') {
        // Even legacy notes with resumable=true must never submit a generic prompt.
        const work = mk('button', 'btn autopilot-pause-btn', t('work.view'));
        work.dataset.pauseAction = 'work';
        work.setAttribute('aria-haspopup', 'dialog');
        work.onclick = () => { if (ST.currentRoom?.room_id === eventRoomId) openWork(true); };
        note.append(work);
      } else if (reasonCode === 'need_human') {
        const replyBtn = mk('button', 'btn btn-primary autopilot-pause-btn', t('autopilot.replyBtn'));
        replyBtn.dataset.pauseAction = 'reply';
        replyBtn.onclick = () => {
          D.elComposerTa?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          D.elComposerTa?.focus();
          const len = D.elComposerTa?.value.length || 0;
          try {
            D.elComposerTa?.setSelectionRange(len, len);
          } catch {
            /* ignore unsupported selection APIs */
          }
        };
        note.appendChild(replyBtn);
      } else if (pauseAutoMode !== 'group' && ev.metadata?.resumable !== false) {
        const isPrimary = reasonCode === 'stagnation' || reasonCode === 'max_rounds' || reasonCode === 'seat_timeout';
        const contBtn = mk('button', `btn${isPrimary ? ' btn-primary' : ''} autopilot-pause-btn`, t('autopilot.continueBtn'));
        contBtn.dataset.pauseAction = 'continue';
        contBtn.onclick = () => {
          if (!ST.currentRoom || ST.currentRoom.room_id !== eventRoomId || S.dispatching || hasRunningRun()) return;
          const curMode = ST.currentRoom.auto_mode && ST.currentRoom.auto_mode !== 'off' ? ST.currentRoom.auto_mode : '';
          const modeForPrompt = curMode || pauseAutoMode || 'complete';
          const prompt =
            modeForPrompt === 'consensus'
              ? t('autopilot.continueConsensusPrompt')
              : t('autopilot.continuePrompt');
          void H.sendPrompt(prompt, { expectedRoomId: eventRoomId });
        };
        note.appendChild(contBtn);
      }
      return note;
    }
    return mk('div', ev.metadata?.auto_mode === 'group' ? 'sys-note group-notice' : 'sys-note',
      ev.display_content ?? ev.content);
  }

  const cfg = seatByHandle.get(ev.author_seat);
  const prov = String(ev.metadata?.provider || cfg?.provider || ev.author_seat);
  const card = mk('div', `msg-card ${providerClass(prov, ev.author_seat)}`);

  const head = mk('div', 'msg-head');

  const dot = mk('span', `dot ${providerClass(prov, ev.author_seat)}`);
  const sp = mk('span', 'speaker', `@${ev.author_seat}`);
  const pMeta = providerBadgeMeta(prov);
  const pb = mk('span', `provider-badge ${pMeta.cls}`, `${pMeta.icon} ${pMeta.short}`);
  head.append(dot, sp, pb);

  if (ev.metadata?.slash === 'btw') {
    card.classList.add('btw-reply');
    const btwPill = mk('span', 'pill slash-pill', '/btw');
    head.appendChild(btwPill);
  }

  if (ev.kind === 'decision') {
    const dp = mk('span', 'pill decision', t('msg.decisionBadge'));
    head.appendChild(dp);
  }
  const model = stripModelPath(String(ev.metadata?.model || cfg?.model || ''));
  if (model && model.toLowerCase() !== ev.author_seat.toLowerCase()) {
    const mp = mk('span', 'pill', model);
    head.appendChild(mp);
  }
  const eff = String(ev.metadata?.effort || '');
  if (eff) {
    const ep = mk('span', 'pill', t('msg.thinkingPill', { effort: eff }));
    head.appendChild(ep);
  }
  const am = String(ev.metadata?.access_mode || '');
  if (am) {
    const ap = mk('span', `pill ${am === 'turbo' || am === 'full-access' ? 'warn' : ''}`, accessLabel(prov, am));
    head.appendChild(ap);
  }

  const apMeta = ev.metadata?.autopilot && typeof ev.metadata.autopilot === 'object' ? ev.metadata.autopilot : null;
  if (apMeta?.status) {
    const apPill = mk('span');
    const st = String(apMeta.status);
    apPill.className = `pill${st === 'need_human' || st === 'discuss' ? ' warn' : ''}`;
    const icon = st === 'done' ? '✓' : st === 'discuss' || st === 'handoff' ? '💬' : st === 'need_human' ? '⚠' : '↻';
    const rTag = apMeta.round ? `R${apMeta.round} ` : '';
    apPill.textContent = `${icon} ${rTag}${st}`;
    if (apMeta.reason) apPill.title = String(apMeta.reason);
    head.appendChild(apPill);
  }

  const strippedContent = ev.metadata?.auto_mode === 'group' ? ev.content :
    ev.content.replace(/\s*`?\[CONCILE_STATUS\s+[^\]]+\]`?\s*$/i, '').trimEnd();

  if ((ev.kind === 'proposal' || ev.kind === 'critique') && ev.author_seat !== 'user') {
    const decBtn = mk('button', 'msg-decision-btn', t('msg.recordDecisionBtn'));
    decBtn.title = t('msg.recordDecisionTitle');
    // Extract compact strings up front so the click closure does not pin the full ConcileEvent.
    const decisionRoomId = ev.room_id;
    const compact = (strippedContent || ev.content).slice(0, 600).replace(/\s+/g, ' ').trim();
    const summary = compact.length > 280 ? `${compact.slice(0, 280)}…` : compact;
    const decisionPrompt = `@${ev.author_seat}: ${summary}`;
    decBtn.onclick = () => {
      decBtn.disabled = true;
      void H.dispatch({
        action: 'record_decision',
        room_id: decisionRoomId,
        prompt: decisionPrompt,
      })
        .then(() => showToast(t('msg.decisionRecordedToast')))
        .catch(H.handleActionError)
        .finally(() => {
          decBtn.disabled = false;
        });
    };
    head.appendChild(decBtn);
  }

  const timeEl = mk('span', 'msg-time');
  const dur = ev.metadata?.duration_ms ? `${(Number(ev.metadata.duration_ms) / 1000).toFixed(1)}s · ` : '';
  timeEl.textContent = `${dur}${formatTime(ev.created_at)}`;
  head.appendChild(timeEl);
  card.appendChild(head);

  if (ev.metadata?.thinking) {
    const det = mk('details', 'thinking-box');
    const sum = mk('summary', undefined, t('msg.showThinking'));
    const tc = mk('div', 'thinking-content');
    const thinkText = String(ev.metadata.thinking);
    let loaded = false;
    det.addEventListener('toggle', () => {
      if (det.open && !loaded) {
        tc.textContent = thinkText;
        loaded = true;
      }
    });
    det.append(sum, tc);
    card.appendChild(det);
  }

  const body = mk('div', 'md-root');
  body.innerHTML = renderMarkdownHtml(strippedContent || ev.content, false);
  card.appendChild(body);

  // Compact structured telemetry pills (append-only, safe textContent DOM)
  const metaObj = ev.metadata || {};
  const telemetryPills: HTMLSpanElement[] = [];
  const pill = (label: string) => {
    const span = mk('span', 'telemetry-pill', label);
    telemetryPills.push(span);
  };
  if (Array.isArray(metaObj.delivered_ranges)) {
    for (const item of metaObj.delivered_ranges) {
      if (!Array.isArray(item?.ranges)) continue;
      pill(t('ctx.excerpt', { seat: ev.author_seat, seq: item.seq, count: item.chars,
        ranges: item.ranges.map((pair: number[]) => `[${pair})`).join(', ') }));
    }
  }
  if (metaObj.requested_effort && !metaObj.effort) pill(t('ctx.request', { value: metaObj.requested_effort }));
  if (metaObj.requested_model && metaObj.requested_model !== metaObj.model) pill(`${metaObj.requested_model} → ${metaObj.model}`);
  if (metaObj.forwarded_extra_dirs > 0) pill(t('ctx.dirs', { n: metaObj.forwarded_extra_dirs }));
  if (metaObj.btw_sidecar) pill(t('ctx.isolated'));
  if (metaObj.btw_fork) pill(t('ctx.fork'));
  if (metaObj.transport) pill(String(metaObj.transport));
  if (metaObj.usage?.cost_uncertain) pill(t('ctx.uncertain'));
  const rawUsage = metaObj.usage && typeof metaObj.usage === 'object' ? metaObj.usage : null;
  const usageObj = rawUsage && turnUsage(rawUsage);
  if (usageObj) {
    const inTok = Number(usageObj.input_tokens ?? usageObj.inputTokens ?? 0);
    const outTok = Number(usageObj.output_tokens ?? usageObj.outputTokens ?? 0);
    const totalTok = Number(usageObj.total_tokens ?? usageObj.totalTokens ?? (inTok + outTok));
    if (totalTok > 0 || inTok > 0) {
      const tp = mk('span', 'telemetry-pill');
      tp.textContent =
        totalTok > 0
          ? t('telemetry.tokens', { count: totalTok.toLocaleString() })
          : t('telemetry.inOutTokens', { in: inTok.toLocaleString(), out: outTok.toLocaleString() });
      if (inTok > 0 || outTok > 0) {
        tp.title = tokenHint(inTok, outTok, rawUsage.token_scope === 'thread' ? usageObj.cache_read_tokens : undefined);
      }
      telemetryPills.push(tp);
    }
  }
  const rawCost = metaObj.cost_usd ?? metaObj.costUsd ?? usageObj?.cost_usd;
  if (rawCost !== undefined && rawCost !== null && rawCost !== '' && !Number.isNaN(Number(rawCost))) {
    const cp = mk('span', 'telemetry-pill', `$${Number(rawCost).toFixed(4)}`);
    telemetryPills.push(cp);
  }
  const diffFiles = Array.isArray(metaObj.changed_files)
    ? metaObj.changed_files
    : Array.isArray(metaObj.files_changed)
      ? metaObj.files_changed
      : null;
  if (metaObj.has_diff || metaObj.diff || metaObj.diff_summary || (diffFiles && diffFiles.length > 0)) {
    const dp = mk('span', 'telemetry-pill');
    dp.textContent =
      diffFiles && diffFiles.length > 0 ? t('telemetry.diffFiles', { count: diffFiles.length }) : t('telemetry.diff');
    if (typeof metaObj.diff_summary === 'string' && metaObj.diff_summary) {
      dp.title = metaObj.diff_summary.slice(0, 300);
    } else if (diffFiles && diffFiles.length > 0) {
      dp.title = diffFiles.slice(0, 12).join(', ');
    }
    telemetryPills.push(dp);
  }
  const planSteps = Array.isArray(metaObj.plan_steps)
    ? metaObj.plan_steps
    : Array.isArray(metaObj.plan)
      ? metaObj.plan
      : null;
  if (metaObj.plan || metaObj.has_plan || (planSteps && planSteps.length > 0)) {
    const pp = mk('span', 'telemetry-pill');
    pp.textContent =
      planSteps && planSteps.length > 0 ? t('telemetry.planSteps', { count: planSteps.length }) : t('telemetry.plan');
    telemetryPills.push(pp);
  }
  if (telemetryPills.length > 0) {
    const trow = mk('div', 'telemetry-row');
    trow.append(...telemetryPills);
    card.appendChild(trow);
  }

  return card;
}

export function appendCommittedEvents(newEvents: ConcileEvent[], room: Room): void {
  if (newEvents.length === 0) return;
  const seatByHandle = new Map(room.seat_configs.map((c) => [c.handle, c]));
  const frag = document.createDocumentFragment();
  let fragHasNodes = false;
  for (const ev of newEvents) {
    if (S.renderedEventSeqs.has(ev.seq)) continue;
    S.renderedEventSeqs.add(ev.seq);
    if (ev.author_seat === 'user' && S.pendingUserBubbles.length > 0) {
      const matchText =
        ev.kind === 'question'
          ? ev.content.trim()
          : ev.kind === 'system_note' && ev.metadata?.queued_guidance && typeof ev.metadata?.raw_text === 'string'
            ? ev.metadata.raw_text.trim()
            : '';
      if (matchText) {
        const idx = S.pendingUserBubbles.findIndex((p) => p.text === matchText);
        if (idx >= 0) {
          S.pendingUserBubbles[idx].el.remove();
          S.pendingUserBubbles.splice(idx, 1);
        }
      }
    }
    const node = createCommittedNode(ev, seatByHandle);
    node.dataset.seq = String(ev.seq); // search jump target (`search.revealEvent`)

    if (room.layout === 'split' && ev.round_id && ev.author_seat !== 'user' && ev.kind !== 'system_note') {
      let grid = S.lastSplitRoundId === ev.round_id ? S.splitGridsByRound.get(ev.round_id) : undefined;
      if (!grid) {
        grid = mk('div', 'split-grid');
        S.splitGridsByRound.set(ev.round_id, grid);
        S.lastSplitRoundId = ev.round_id;
        frag.appendChild(grid);
        fragHasNodes = true;
      }
      grid.appendChild(node);
    } else {
      if (
        (ev.kind === 'question' && ev.round_id && S.lastSplitRoundId !== ev.round_id) ||
        ev.metadata?.autopilot ||
        ev.metadata?.mode === 'discuss'
      ) {
        S.lastSplitRoundId = '';
      }
      frag.appendChild(node);
      fragHasNodes = true;
    }
  }
  if (fragHasNodes) {
    D.elHistoryZone.appendChild(frag);
  }
  syncAutopilotPauseCards();
}

let dueTimer: number | undefined;
export function syncAutopilotPauseCards(): void {
  window.clearTimeout(dueTimer);
  if (!D.elHistoryZone) return;
  const nodes = D.elHistoryZone.querySelectorAll<HTMLElement>('.sys-note.autopilot-paused[data-pause-seq]');
  if (nodes.length === 0) return;

  let latestPauseSeq = -1;
  let workPause = false;
  const btwRoundIds = new Set<string>();
  const roundOriginSeq = new Map<string, number>();
  for (const ev of S.allEvents) {
    const slashMeta = ev.metadata?.slash;
    const slashName = typeof slashMeta === 'string' ? slashMeta : slashMeta?.name;
    if (slashName === 'btw' && ev.round_id) btwRoundIds.add(ev.round_id);
    if (ev.round_id && ev.author_seat === 'user' && !roundOriginSeq.has(ev.round_id)) {
      roundOriginSeq.set(ev.round_id, ev.seq);
    }
    if (
      ev.kind === 'system_note' &&
      ev.metadata?.autopilot &&
      ev.metadata?.autopilot_event === 'stop_andon' &&
      ev.metadata?.reason_code !== 'auto_off'
    ) {
      if (ev.seq > latestPauseSeq) {
        latestPauseSeq = ev.seq;
        workPause = ev.metadata.reason_code === 'work_pending';
      }
    }
  }
  const hasNewerActivity =
    latestPauseSeq >= 0 &&
    S.allEvents.some((ev) => {
      if (ev.seq <= latestPauseSeq) return false;
      // Read-only checks and scoped chat reports add evidence without resuming Autopilot.
      if (workPause && (ev.metadata?.work_check_id ||
        (ev.metadata?.work_review_round && ev.metadata.work_pause_seq === latestPauseSeq))) return false;
      if (ev.metadata?.autopilot_event === 'stop_done') return true;
      const slashMeta = ev.metadata?.slash;
      const slashName = typeof slashMeta === 'string' ? slashMeta : slashMeta?.name;
      if (slashName === 'btw' || (ev.round_id && btwRoundIds.has(ev.round_id))) return false;
      if (ev.kind === 'question') return true;
      if (ev.kind === 'proposal' || ev.kind === 'critique') {
        const origin = ev.round_id ? roundOriginSeq.get(ev.round_id) : undefined;
        return origin === undefined || origin > latestPauseSeq;
      }
      return false;
    });
  const busy = S.dispatching || hasRunningRun();
  const autoOff = (ST.currentRoom?.auto_mode || 'off') === 'off';

  for (const note of Array.from(nodes)) {
    const seq = Number(note.dataset.pauseSeq || -1);
    const isActive = seq === latestPauseSeq && !hasNewerActivity;
    note.classList.toggle('superseded', !isActive);
    const btn = note.querySelector<HTMLButtonElement>('.autopilot-pause-btn');
    if (!btn) continue;
    btn.style.display = isActive && !(btn.dataset.pauseAction === 'continue' && ST.currentRoom?.auto_mode === 'group') ? '' : 'none';
    if (btn.dataset.pauseAction === 'work') {
      syncReview(note, isActive ? seq : -1);
      if (!ST.workBlockers) continue;
      const text = note.querySelector('span')!;
      if (!text.dataset.original) text.dataset.original = text.textContent || '';
      const counts = ST.workBlockers;
      const review = counts.review || 0;
      const observing = counts.observing || 0;
      const other = counts.job - review - observing;
      const parts = [review && t('work.needs') + ' × ' + review,
        counts.running && t('work.running') + ' × ' + counts.running,
        counts.waiting && t('work.waiting') + ' × ' + counts.waiting,
        observing && !counts.running && !counts.waiting && t('work.job') + ' × ' + observing,
        other && t('work.job') + ' × ' + other,
        counts.request && t('work.request') + ' × ' + counts.request,
        counts.decision && t('work.decision') + ' × ' + counts.decision].filter(Boolean);
      if (isActive && observing) {
        const jobs = ST.workItems.filter(w => w.kind === 'job' && ['running', 'waiting'].includes(w.state));
        const scheduled = jobs.filter(w => w.check_status === 'active').length;
        if (scheduled) parts.push(t('work.checkStatus', { state: t('work.scheduled') }) + ' × ' + scheduled);
        const due = jobs.filter(w => w.due_at && !w.check_status).map(w => w.due_at! * 1000 - Date.now());
        const overdue = due.filter(ms => ms <= 0).length;
        if (overdue) parts.push(t('work.overdue') + ' × ' + overdue);
        const next = Math.min(...due.filter(ms => ms > 0));
        if (Number.isFinite(next)) dueTimer = window.setTimeout(syncAutopilotPauseCards, Math.min(2e9, next + 10));
      }
      text.textContent = !isActive ? text.dataset.original : !parts.length ? t('work.cleared')
        : t('work.halt') + ' · ' + parts.join(' · ') + (observing ? '\n' + t(ST.workTeam ? 'work.idle' : 'work.watch') : '');
    }
    if (btn.dataset.pauseAction === 'continue') {
      btn.disabled = !isActive || busy;
      btn.title = autoOff ? t('autopilot.continueOffHint') : '';
    }
  }
}

export function resetHistoryDOM(): void {
  D.elHistoryZone.innerHTML = '';
  S.renderedEventSeqs.clear();
  S.splitGridsByRound.clear();
  S.lastSplitRoundId = '';
  S.pendingUserBubbles.length = 0;
}

// ---- Optimistic UI helpers ----
export function addPendingUserBubble(text: string): HTMLElement {
  const u = mk('div', 'user-msg pending');
  const meta = mk('div', 'user-msg-meta');
  const who = mk('strong', undefined, t('msg.you'));
  const st = mk('span', 'pending-label', t('msg.pendingSending'));
  meta.append(who, st);
  const body = mk('div', 'md-root', text.length > 4000 ? `${text.slice(0, 4000)}…` : text);
  u.append(meta, body);
  D.elHistoryZone.appendChild(u);
  S.pendingUserBubbles.push({ text: text.trim(), el: u });
  updateEmptyStateFlag(true);
  return u;
}

export function removePendingUserBubble(el: HTMLElement): void {
  const idx = S.pendingUserBubbles.findIndex((p) => p.el === el);
  if (idx >= 0) S.pendingUserBubbles.splice(idx, 1);
  el.remove();
}

export function relayoutHistory(room: Room): void {
  S.lastRenderedLayout = room.layout;
  resetHistoryDOM();
  appendCommittedEvents(S.allEvents, room);
  H.reconcileLiveZone(room);
}
