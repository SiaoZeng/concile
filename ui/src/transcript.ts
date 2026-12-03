import { localizedSeatStatus, t } from './i18n';
import { escapeHtml, renderMarkdownHtml } from './markdown';
import { D, H, S, updateEmptyStateFlag } from './state';
import type { ConcileEvent, Room, SeatConfig } from './types';
import { accessLabel, formatTime, providerBadgeMeta, providerClass, showToast, stripModelPath } from './utils';

function createCommittedNode(ev: ConcileEvent, seatByHandle: Map<string, SeatConfig>): HTMLElement {
  if (ev.author_seat === 'user' && ev.kind === 'question') {
    const isLongDoc =
      ev.content.length > 1000 ||
      /(?:^|\n)(?:#{1,4}\s|\|[^|\n]+\|[ \t]*\n[ \t]*\|[\s:-]+\|)/m.test(ev.content);
    const u = document.createElement('div');
    u.className = isLongDoc ? 'user-msg long-doc' : 'user-msg';
    const meta = document.createElement('div');
    meta.className = 'user-msg-meta';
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

    const bodyWrap = document.createElement('div');
    bodyWrap.className = 'user-msg-body-wrap';
    const body = document.createElement('div');
    body.className = 'md-root';
    body.innerHTML = renderMarkdownHtml(ev.content, false);
    bodyWrap.appendChild(body);
    u.append(meta, bodyWrap);

    if (ev.content.length > 2600) {
      bodyWrap.classList.add('collapsed');
      const toggleBtn = document.createElement('button');
      toggleBtn.type = 'button';
      toggleBtn.className = 'expand-doc-btn';
      toggleBtn.textContent = t('msg.expand');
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
      const u = document.createElement('div');
      u.className = 'user-msg queued-note';
      const meta = document.createElement('div');
      meta.className = 'user-msg-meta';
      const tag = document.createElement('strong');
      tag.textContent = t('msg.queuedNoteTag');
      const recips = Array.isArray(ev.target_seats) && ev.target_seats.length
        ? ev.target_seats.map((h) => `@${h}`).join(', ')
        : '';
      const tm = document.createElement('span');
      tm.className = 'msg-time';
      tm.textContent = `${recips ? `→ ${recips} · ` : ''}${formatTime(ev.created_at)}`;
      meta.append(tag, tm);
      const body = document.createElement('div');
      body.className = 'queued-note-body';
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
      const card = document.createElement('div');
      card.className = `msg-card partial-checkpoint ${providerClass(prov, ev.author_seat)}`;

      const head = document.createElement('div');
      head.className = 'msg-head';

      const dot = document.createElement('span');
      dot.className = `dot ${providerClass(prov, ev.author_seat)}`;
      const sp = document.createElement('span');
      sp.className = 'speaker';
      sp.textContent = `@${ev.author_seat}`;
      const pMeta = providerBadgeMeta(prov);
      const pb = document.createElement('span');
      pb.className = `provider-badge ${pMeta.cls}`;
      pb.textContent = `${pMeta.icon} ${pMeta.short}`;
      head.append(dot, sp, pb);

      const badge = document.createElement('span');
      badge.className = 'pill warn';
      badge.textContent = hasPartial ? t('msg.partialCheckpoint') : t('msg.terminalErrorNotice');
      head.appendChild(badge);

      const model = stripModelPath(String(ev.metadata?.model || cfg?.model || ''));
      if (model && model.toLowerCase() !== ev.author_seat.toLowerCase()) {
        const mp = document.createElement('span');
        mp.className = 'pill';
        mp.textContent = model;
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
        const stPill = document.createElement('span');
        stPill.className = 'pill';
        stPill.textContent = localizedSeatStatus(termStatus);
        head.appendChild(stPill);
      }

      const timeEl = document.createElement('span');
      timeEl.className = 'msg-time';
      timeEl.textContent = formatTime(ev.created_at);
      head.appendChild(timeEl);
      card.appendChild(head);

      if (errNote) {
        const errDiv = document.createElement('div');
        errDiv.className = 'partial-checkpoint-err';
        errDiv.textContent = errNote;
        card.appendChild(errDiv);
      }

      if (hasPartial || !errNote) {
        const body = document.createElement('div');
        body.className = 'md-root';
        body.innerHTML = renderMarkdownHtml(ev.content, false);
        card.appendChild(body);
      }
      return card;
    }
    const note = document.createElement('div');
    note.className = 'sys-note';
    note.textContent = ev.content;
    return note;
  }

  const cfg = seatByHandle.get(ev.author_seat);
  const prov = String(ev.metadata?.provider || cfg?.provider || ev.author_seat);
  const card = document.createElement('div');
  card.className = `msg-card ${providerClass(prov, ev.author_seat)}`;

  const head = document.createElement('div');
  head.className = 'msg-head';

  const dot = document.createElement('span');
  dot.className = `dot ${providerClass(prov, ev.author_seat)}`;
  const sp = document.createElement('span');
  sp.className = 'speaker';
  sp.textContent = `@${ev.author_seat}`;
  const pMeta = providerBadgeMeta(prov);
  const pb = document.createElement('span');
  pb.className = `provider-badge ${pMeta.cls}`;
  pb.textContent = `${pMeta.icon} ${pMeta.short}`;
  head.append(dot, sp, pb);

  if (ev.kind === 'decision') {
    const dp = document.createElement('span');
    dp.className = 'pill decision';
    dp.textContent = t('msg.decisionBadge');
    head.appendChild(dp);
  }
  const model = stripModelPath(String(ev.metadata?.model || cfg?.model || ''));
  if (model && model.toLowerCase() !== ev.author_seat.toLowerCase()) {
    const mp = document.createElement('span');
    mp.className = 'pill';
    mp.textContent = model;
    head.appendChild(mp);
  }
  const eff = String(ev.metadata?.effort || '');
  if (eff) {
    const ep = document.createElement('span');
    ep.className = 'pill';
    ep.textContent = t('msg.thinkingPill', { effort: eff });
    head.appendChild(ep);
  }
  const am = String(ev.metadata?.access_mode || '');
  if (am) {
    const ap = document.createElement('span');
    ap.className = `pill ${am === 'turbo' || am === 'full-access' ? 'warn' : ''}`;
    ap.textContent = accessLabel(prov, am);
    head.appendChild(ap);
  }

  const apMeta = ev.metadata?.autopilot && typeof ev.metadata.autopilot === 'object' ? ev.metadata.autopilot : null;
  if (apMeta?.status) {
    const apPill = document.createElement('span');
    const st = String(apMeta.status);
    apPill.className = `pill${st === 'need_human' || st === 'discuss' ? ' warn' : ''}`;
    const icon = st === 'done' ? '✓' : st === 'discuss' || st === 'handoff' ? '💬' : st === 'need_human' ? '⚠' : '↻';
    const rTag = apMeta.round ? `R${apMeta.round} ` : '';
    apPill.textContent = `${icon} ${rTag}${st}`;
    if (apMeta.reason) apPill.title = String(apMeta.reason);
    head.appendChild(apPill);
  }

  const strippedContent = ev.content.replace(/\s*`?\[CONCILE_STATUS\s+[^\]]+\]`?\s*$/i, '').trimEnd();

  if ((ev.kind === 'proposal' || ev.kind === 'critique') && ev.author_seat !== 'user') {
    const decBtn = document.createElement('button');
    decBtn.type = 'button';
    decBtn.className = 'msg-decision-btn';
    decBtn.textContent = t('msg.recordDecisionBtn');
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

  const timeEl = document.createElement('span');
  timeEl.className = 'msg-time';
  const dur = ev.metadata?.duration_ms ? `${(Number(ev.metadata.duration_ms) / 1000).toFixed(1)}s · ` : '';
  timeEl.textContent = `${dur}${formatTime(ev.created_at)}`;
  head.appendChild(timeEl);
  card.appendChild(head);

  if (ev.metadata?.thinking) {
    const det = document.createElement('details');
    det.className = 'thinking-box';
    const sum = document.createElement('summary');
    sum.textContent = t('msg.showThinking');
    const tc = document.createElement('div');
    tc.className = 'thinking-content';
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

  const body = document.createElement('div');
  body.className = 'md-root';
  body.innerHTML = renderMarkdownHtml(strippedContent || ev.content, false);
  card.appendChild(body);

  // Compact structured telemetry pills (append-only, safe textContent DOM)
  const metaObj = ev.metadata || {};
  const telemetryPills: HTMLSpanElement[] = [];
  const usageObj = metaObj.usage && typeof metaObj.usage === 'object' ? metaObj.usage : null;
  if (usageObj) {
    const inTok = Number(usageObj.input_tokens ?? usageObj.inputTokens ?? 0);
    const outTok = Number(usageObj.output_tokens ?? usageObj.outputTokens ?? 0);
    const totalTok = Number(usageObj.total_tokens ?? usageObj.totalTokens ?? (inTok + outTok));
    if (totalTok > 0 || inTok > 0) {
      const tp = document.createElement('span');
      tp.className = 'telemetry-pill';
      tp.textContent =
        totalTok > 0
          ? t('telemetry.tokens', { count: totalTok.toLocaleString() })
          : t('telemetry.inOutTokens', { in: inTok.toLocaleString(), out: outTok.toLocaleString() });
      if (inTok > 0 || outTok > 0) {
        tp.title = t('telemetry.inOutTokens', { in: inTok.toLocaleString(), out: outTok.toLocaleString() });
      }
      telemetryPills.push(tp);
    }
  }
  const rawCost = metaObj.cost_usd ?? metaObj.costUsd ?? usageObj?.cost_usd;
  if (rawCost !== undefined && rawCost !== null && rawCost !== '' && !Number.isNaN(Number(rawCost))) {
    const cp = document.createElement('span');
    cp.className = 'telemetry-pill';
    cp.textContent = `$${Number(rawCost).toFixed(4)}`;
    telemetryPills.push(cp);
  }
  const diffFiles = Array.isArray(metaObj.changed_files)
    ? metaObj.changed_files
    : Array.isArray(metaObj.files_changed)
      ? metaObj.files_changed
      : null;
  if (metaObj.has_diff || metaObj.diff || metaObj.diff_summary || (diffFiles && diffFiles.length > 0)) {
    const dp = document.createElement('span');
    dp.className = 'telemetry-pill';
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
    const pp = document.createElement('span');
    pp.className = 'telemetry-pill';
    pp.textContent =
      planSteps && planSteps.length > 0 ? t('telemetry.planSteps', { count: planSteps.length }) : t('telemetry.plan');
    telemetryPills.push(pp);
  }
  if (telemetryPills.length > 0) {
    const trow = document.createElement('div');
    trow.className = 'telemetry-row';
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

    if (room.layout === 'split' && ev.round_id && ev.author_seat !== 'user' && ev.kind !== 'system_note') {
      let grid = S.splitGridsByRound.get(ev.round_id);
      if (!grid) {
        grid = document.createElement('div');
        grid.className = 'split-grid';
        S.splitGridsByRound.set(ev.round_id, grid);
        frag.appendChild(grid);
        fragHasNodes = true;
      }
      grid.appendChild(node);
    } else {
      frag.appendChild(node);
      fragHasNodes = true;
    }
  }
  if (fragHasNodes) {
    D.elHistoryZone.appendChild(frag);
  }
}

export function resetHistoryDOM(): void {
  D.elHistoryZone.innerHTML = '';
  S.renderedEventSeqs.clear();
  S.splitGridsByRound.clear();
  S.pendingUserBubbles.length = 0;
}

// ---- Optimistic UI helpers ----
export function addPendingUserBubble(text: string): HTMLElement {
  const u = document.createElement('div');
  u.className = 'user-msg pending';
  const meta = document.createElement('div');
  meta.className = 'user-msg-meta';
  const who = document.createElement('strong');
  who.textContent = t('msg.you');
  const st = document.createElement('span');
  st.className = 'pending-label';
  st.textContent = t('msg.pendingSending');
  meta.append(who, st);
  const body = document.createElement('div');
  body.className = 'md-root';
  body.textContent = text.length > 4000 ? `${text.slice(0, 4000)}…` : text;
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
