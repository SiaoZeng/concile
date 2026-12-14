import { getLocale, localizedSeatStatus, t } from './i18n';
import { escapeHtml, StreamingMarkdownView } from './markdown';
import { D, editDraft, H, pruneStoppingRoom, reportDraftError, S, ST } from './state';
import type { LiveCardRefs, Room, SeatRunState } from './types';
import { announce, formatElapsed, providerBadgeMeta, providerClass, seatSupportsLiveSteer, showToast, stripModelPath } from './utils';

function rescueDraftToComposer(roomId: string, handle: string, draft: string): void {
  const clean = draft.trim();
  const current = S.drafts.get(roomId);
  if (!clean || !current) return;
  const cur = current.text.trim();
  const entry = `@${handle} ${clean}`;
  editDraft(cur ? `${cur}\n${entry}` : entry, roomId);
  if (ST.currentRoom?.room_id !== roomId) return;
  H.updateRoutePreview();
  showToast(t('msg.draftMovedToComposer', { seat: handle }));
}

function createLiveCard(handle: string, st: SeatRunState, roomId: string, runId: string): LiveCardRefs {
  const prov = st.provider || handle;
  const card = document.createElement('div');
  card.className = `msg-card streaming ${providerClass(prov, handle)}`;

  const head = document.createElement('div');
  head.className = 'msg-head';

  const dot = document.createElement('span');
  dot.className = `dot ${providerClass(prov, handle)}`;
  const sp = document.createElement('span');
  sp.className = 'speaker';
  sp.textContent = `@${handle}`;
  const pMeta = providerBadgeMeta(prov);
  const pb = document.createElement('span');
  pb.className = `provider-badge ${pMeta.cls}`;
  pb.textContent = `${pMeta.icon} ${pMeta.short}`;
  head.append(dot, sp, pb);

  if (st.slash === 'btw') {
    card.classList.add('btw-reply');
    const btwPill = document.createElement('span');
    btwPill.className = 'pill slash-pill';
    btwPill.textContent = '/btw';
    head.appendChild(btwPill);
  }

  const cleanModel = stripModelPath(st.model || '');
  if (cleanModel && cleanModel.toLowerCase() !== handle.toLowerCase()) {
    const mp = document.createElement('span');
    mp.className = 'pill';
    mp.textContent = cleanModel;
    head.appendChild(mp);
  }
  if (st.effort) {
    const ep = document.createElement('span');
    ep.className = 'pill';
    ep.textContent = t('msg.thinkingPill', { effort: st.effort });
    head.appendChild(ep);
  }
  const statusPill = document.createElement('span');
  statusPill.className = 'pill';
  statusPill.textContent = localizedSeatStatus(st.status);
  head.appendChild(statusPill);

  const seatStopBtn = document.createElement('button');
  seatStopBtn.type = 'button';
  seatStopBtn.className = 'icon-btn';
  seatStopBtn.style.marginLeft = 'auto';
  seatStopBtn.textContent = '⏹';
  seatStopBtn.title = `${t('menu.stop')} @${handle}`;
  seatStopBtn.onclick = () => {
    const stopKey = `${refs.runId}:${handle}`;
    S.stoppingSeats.add(stopKey);
    seatStopBtn.disabled = true;
    statusPill.textContent = t('msg.statusStopping');
    card.classList.add('stopping');
    if (refs.steerRow) refs.steerRow.style.display = 'none';
    void H.dispatch({ action: 'stop_run', room_id: roomId, run_id: refs.runId, seat_handle: handle })
      .then(() => {
        showToast(t('toast.stopped'));
        window.setTimeout(() => {
          if (ST.currentRoom?.room_id === roomId) void H.fetchState(roomId);
        }, 350);
      })
      .catch((err) => {
        S.stoppingSeats.delete(stopKey);
        seatStopBtn.disabled = false;
        card.classList.remove('stopping');
        const rawStatus = refs.lastRawStatus || st.status;
        statusPill.textContent = localizedSeatStatus(rawStatus);
        refs.lastStatus = '';
        if (refs.steerRow && (refs.isQueued || refs.supportsLiveSteer)) {
          refs.steerRow.style.display = 'flex';
        }
        H.handleActionError(err);
      });
  };
  head.appendChild(seatStopBtn);
  card.appendChild(head);

  const thinkingDetails = document.createElement('details');
  thinkingDetails.className = 'thinking-box';
  thinkingDetails.style.display = 'none';
  const sum = document.createElement('summary');
  sum.textContent = t('msg.thinkingLive');
  const thinkingBody = document.createElement('div');
  thinkingBody.className = 'thinking-content';
  thinkingDetails.append(sum, thinkingBody);
  card.appendChild(thinkingDetails);

  const mdView = new StreamingMarkdownView();
  card.appendChild(mdView.el);

  const placeholderEl = document.createElement('div');
  placeholderEl.innerHTML = `<em>${escapeHtml(t('msg.placeholderWorking'))}</em>`;
  card.appendChild(placeholderEl);

  // Live step/tool activity stays pinned at the bottom of the card so long prose never hides live progress.
  const activityEl = document.createElement('div');
  activityEl.className = 'activity-line';
  activityEl.style.display = 'none';
  const progressEl = document.createElement('div');
  progressEl.className = 'activity-line peer-progress';
  card.append(activityEl, progressEl);

  const errorEl = document.createElement('div');
  errorEl.style.color = 'var(--color-text-danger, #cf222e)';
  errorEl.style.display = 'none';
  card.appendChild(errorEl);

  const refs: LiveCardRefs = {
    card,
    dotEl: dot,
    statusPill,
    seatStopBtn,
    activityEl, progressEl,
    thinkingDetails,
    thinkingSummary: sum,
    thinkingBody,
    mdView,
    errorEl,
    placeholderEl,
    steerRow: null,
    runId,
    lastTurnId: st.turn_id || '',
    lastThinking: '',
    lastText: '',
    lastError: '',
    lastStatus: '',
    lastRawStatus: st.status || '',
    lastActivity: '',
    thinkingDirty: false,
  };

  thinkingDetails.addEventListener('toggle', () => {
    if (thinkingDetails.open) {
      if (refs.thinkingDirty) {
        refs.thinkingBody.textContent = refs.lastThinking;
        refs.thinkingDirty = false;
      }
      refs.thinkingBody.scrollTop = refs.thinkingBody.scrollHeight;
    }
  });

  const supportsLiveSteer = seatSupportsLiveSteer(handle, prov);
  const steerRow = document.createElement('div');
  steerRow.className = 'steer-row';
  const inp = document.createElement('input');
  inp.placeholder = prov === 'codex' ? t('msg.steerPlaceholder') : t('msg.steerProviderPlaceholder', { seat: handle });
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'btn';
  btn.textContent = t('msg.steerBtn');
  const sendSteer = () => {
    if (refs.steerBusy) return;
    const txt = inp.value.trim();
    if (!txt) return;
    const wasQueued = Boolean(refs.isQueued);
    if (!wasQueued && prov === 'codex' && !refs.lastTurnId) return;
    inp.value = '';
    refs.steerBusy = true;
    btn.disabled = true;
    const payload: Record<string, any> = {
      action: 'steer_seat',
      room_id: roomId,
      seat_handle: handle,
      run_id: refs.runId,
      prompt: txt,
    };
    if (prov === 'codex' && !wasQueued) payload.expected_turn_id = refs.lastTurnId;
    void H.dispatch(payload)
      .then((res: any) => {
        if (ST.currentRoom?.room_id !== roomId) return;
        const queuedAck = Boolean(res?.steer?.queued || wasQueued || res?.steer?.steering_evidence === 'queued');
        showToast(t(queuedAck ? 'msg.queuedNoteAdded' : 'msg.steerSent', { seat: handle }));
      })
      .catch((err) => {
        if ((wasQueued && !supportsLiveSteer) || !inp.isConnected) {
          rescueDraftToComposer(roomId, handle, txt);
        } else if (!inp.value) {
          inp.value = txt;
        }
        reportDraftError(roomId, err);
      })
      .finally(() => {
        refs.steerBusy = false;
        btn.disabled = false;
      });
  };
  inp.onkeydown = (e) => {
    if (e.key === 'Enter' && !e.isComposing && (e as any).keyCode !== 229) {
      e.preventDefault();
      sendSteer();
    }
  };
  btn.onclick = sendSteer;
  steerRow.append(inp, btn);
  card.appendChild(steerRow);
  refs.steerRow = steerRow;
  refs.steerInput = inp;
  refs.steerBtn = btn;
  refs.supportsLiveSteer = supportsLiveSteer;
  refs.isQueued = st.status === 'queued';
  refs.steerBusy = false;
  refs.steerModeKey = '';

  return refs;
}

function updateProgress(refs: LiveCardRefs, handle: string, runId: string, st: SeatRunState, hide: boolean): void {
  window.clearTimeout(refs.progressTimer);
  refs.progressEl.hidden = true;
  if (hide) return;
  const text = st.partial_text || '';
  if (!refs.repeatedMarker && text !== refs.lastText && (text.match(/^[ \t]*`?\[CONCILE_STATUS\s+status\s*=/gim)?.length || 0) >= 2) {
    refs.repeatedMarker = true;
  }
  const peer = S.allEvents.slice().reverse().find(e => e.metadata?.autopilot_event === 'peer_request'
    && e.metadata.target_run_id === runId && e.metadata.target_seat === handle);
  const source = peer && S.allEvents.find(e => e.event_id === peer.metadata.source_event_id);
  function tick() {
    if (!refs.progressEl.isConnected) return;
    const now = Date.now() / 1000;
    const age = (at: number) => Math.max(0, Math.floor(now - at));
    const facts: string[] = [];
    // Quiet notices arrive once. Render the clock from the original time even on unchanged polls.
    if (st.quiet_since) {
      const duration = formatElapsed(age(st.quiet_since));
      facts.push(t(st.quiet_tool ? 'work.quietTool' : 'work.quiet', { duration }));
    }
    if (refs.repeatedMarker) facts.push(t('ctx.repeat'));
    if (ST.workDrafts.some(d => d.run_id === runId && d.source === handle)) facts.push(t('work.unsent'));
    if (peer) {
      const m = peer.metadata;
      facts.push(t('ctx.wait', { source: m.source_seat, seat: handle, age: age(source?.created_at || peer.created_at) }),
        runId.slice(-8), m.signal, peer.content);
      if (m.check_at) facts.push(m.check_at > now ? t('ctx.check', { n: Math.ceil(m.check_at - now) }) : t('ctx.elapsed'));
    }
    if (st.last_progress_at) facts.push(t('ctx.progress', { age: age(st.last_progress_at) }));
    refs.progressEl.textContent = facts.join(' · ');
    refs.progressEl.hidden = !facts.length;
    if (peer || st.last_progress_at || st.quiet_since) refs.progressTimer = window.setTimeout(tick, 1000);
  }
  tick();
}

export function reconcileLiveZone(room: Room): void {
  const liveCls = room.layout === 'split' ? 'live-zone split' : 'live-zone';
  if (D.elLiveZone.className !== liveCls) D.elLiveZone.className = liveCls;

  const liveHandles = new Set<string>();
  for (const run of ST.activeRuns) {
    if (run.status !== 'running') continue;
    for (const [handle, st] of Object.entries(run.seat_states || {})) {
      if (st.status === 'queued' || st.status === 'running' || st.status === 'streaming') liveHandles.add(handle);
    }
  }
  const pendingEntries: Array<{ key: string; runId: string; handle: string; st: SeatRunState }> = [];
  for (const run of ST.activeRuns) {
    if (run.status !== 'running') continue;
    for (const [handle, st] of Object.entries(run.seat_states || {})) {
      if (st.status === 'completed') continue;
      const isLive = st.status === 'queued' || st.status === 'running' || st.status === 'streaming';
      if (!isLive && (st.partial_event_id || liveHandles.has(handle))) continue;
      pendingEntries.push({ key: `${run.run_id}:${handle}`, runId: run.run_id, handle, st });
    }
  }

  const activeKeys = new Set(pendingEntries.map((e) => e.key));

  // Remove cards for seats that finished (their committed event is already appended above!)
  for (const [key, refs] of S.liveCards.entries()) {
    if (!activeKeys.has(key)) {
      refs.card.remove();
      S.liveCards.delete(key);
      S.stoppingSeats.delete(key);
    }
  }

  // Create or patch active / queued streaming cards in-place
  const thinkingScrollUpdates: Array<{ tb: HTMLDivElement; think: string; autoScroll: boolean }> = [];
  for (const { key, runId, handle, st } of pendingEntries) {
    let refs = S.liveCards.get(key);
    if (!refs) {
      refs = createLiveCard(handle, st, room.room_id, runId);
      S.liveCards.set(key, refs);
      D.elLiveZone.appendChild(refs.card);
      announce(t('a11y.seatStatus', { seat: handle, status: localizedSeatStatus(st.status) }), 'seatStatus');
    }
    refs.lastTurnId = st.turn_id || refs.lastTurnId;
    refs.lastRawStatus = st.status || refs.lastRawStatus;
    refs.supportsLiveSteer = seatSupportsLiveSteer(handle, st.provider || handle);
    const stopIds = S.stoppingRooms.get(room.room_id);
    const isStopping = S.stoppingSeats.has(key) || Boolean(stopIds && (!stopIds.size || stopIds.has(runId)));
    const effectiveStatusKey = isStopping ? `${st.status}:stopping` : st.status;

    const isQueued = st.status === 'queued';
    const isActive = st.status === 'running' || st.status === 'streaming';
    const isTerminal = !isQueued && !isActive;

    if (stopIds?.size && stopIds.has(runId) && (isQueued || isActive)) S.stoppingSeats.add(key);

    if (effectiveStatusKey !== refs.lastStatus) {
      // Status transitions of a seat card are spoken (not the first render, not every streamed token).
      if (refs.lastStatus) {
        announce(t('a11y.seatStatus', {
          seat: handle,
          status: isStopping && (isQueued || isActive) ? t('msg.statusStopping') : localizedSeatStatus(st.status),
        }), 'seatStatus');
      }
      refs.lastStatus = effectiveStatusKey;
      if (isStopping && (isQueued || isActive)) {
        refs.statusPill.textContent = t('msg.statusStopping');
        refs.card.classList.add('stopping');
        refs.seatStopBtn.disabled = true;
      } else {
        S.stoppingSeats.delete(key);
        refs.statusPill.textContent = localizedSeatStatus(st.status);
        refs.card.classList.remove('stopping');
        refs.seatStopBtn.disabled = false;
      }
      refs.dotEl.classList.toggle('live', isActive && !isStopping);
      refs.card.classList.toggle('queued', isQueued);
      refs.seatStopBtn.style.display = isQueued || isActive ? '' : 'none';
    }

    updateProgress(refs, handle, runId, st, isStopping || !isActive);

    const act = st.quiet_since ? '' : st.activity || '';
    if (act !== refs.lastActivity) {
      refs.lastActivity = act;
      if (act) {
        refs.activityEl.textContent = `⚙ ${act}`;
        refs.activityEl.style.display = 'block';
      } else {
        refs.activityEl.style.display = 'none';
      }
    }

    const think = st.partial_thinking || '';
    const thinkLabel = isTerminal
      ? t('msg.showThinking')
      : think.length >= 1000
        ? `${t('msg.thinkingLive')} · ${t('msg.charsK', { k: Math.max(1, Math.round(think.length / 1000)) })}`
        : t('msg.thinkingLive');
    if (refs.thinkingSummary.textContent !== thinkLabel) {
      refs.thinkingSummary.textContent = thinkLabel;
    }
    if (think !== refs.lastThinking) {
      const wasEmpty = !refs.lastThinking;
      refs.lastThinking = think;
      if (think) {
        refs.thinkingDetails.style.display = 'block';
        if (wasEmpty && !st.partial_text) refs.thinkingDetails.open = true;
        if (refs.thinkingDetails.open) {
          const tb = refs.thinkingBody;
          const nearBottom = tb.scrollHeight - tb.scrollTop - tb.clientHeight < 28;
          refs.thinkingDirty = false;
          thinkingScrollUpdates.push({ tb, think, autoScroll: nearBottom || wasEmpty });
        } else {
          refs.thinkingDirty = true;
        }
      } else {
        refs.thinkingDetails.style.display = 'none';
        refs.thinkingDirty = false;
      }
    }

    const err = st.error || '';
    if (err !== refs.lastError) {
      refs.lastError = err;
      if (err) {
        refs.errorEl.textContent = err;
        refs.errorEl.style.display = 'block';
      } else {
        refs.errorEl.style.display = 'none';
      }
    }

    const txt = st.partial_text || '';
    if (txt !== refs.lastText) {
      refs.lastText = txt;
      refs.mdView.update(txt, true);
    }

    const phMode = isQueued ? 'queued' : 'working';
    if (refs.placeholderEl.dataset.mode !== phMode) {
      refs.placeholderEl.dataset.mode = phMode;
      refs.placeholderEl.innerHTML =
        phMode === 'queued'
          ? `<em>${escapeHtml(t('msg.placeholderQueued'))}</em>`
          : `<em>${escapeHtml(t('msg.placeholderWorking'))}</em>`;
    }
    const phDisplay = !txt && !err && !act ? 'block' : 'none';
    if (refs.placeholderEl.style.display !== phDisplay) refs.placeholderEl.style.display = phDisplay;
    if (refs.steerRow) {
      const prevQueued = Boolean(refs.isQueued);
      refs.isQueued = isQueued;
      const queuedAllowsNote = isQueued && (st.queued_note_mode === 'both' || st.queued_note_mode === 'inline');
      const showSteer = !isStopping && (queuedAllowsNote || (isActive && Boolean(refs.supportsLiveSteer)));
      // Rescue any unsent inline draft when a non-live-steer seat transitions out of `queued`.
      if (!showSteer && prevQueued && refs.steerInput && refs.steerInput.value.trim()) {
        const draft = refs.steerInput.value;
        refs.steerInput.value = '';
        rescueDraftToComposer(room.room_id, handle, draft);
      }
      const steerDisp = showSteer ? 'flex' : 'none';
      if (refs.steerRow.style.display !== steerDisp) refs.steerRow.style.display = steerDisp;
      if (showSteer && refs.steerInput && refs.steerBtn) {
        const prov = st.provider || handle;
        const modeKey = `${isQueued ? 'queued' : 'live'}:${prov}:${getLocale()}`;
        if (refs.steerModeKey !== modeKey) {
          refs.steerModeKey = modeKey;
          refs.steerInput.placeholder = isQueued
            ? t('msg.queuedNotePlaceholder')
            : prov === 'codex'
              ? t('msg.steerPlaceholder')
              : t('msg.steerProviderPlaceholder', { seat: handle });
          refs.steerBtn.textContent = isQueued ? t('msg.queuedNoteBtn') : t('msg.steerBtn');
        }
        const awaitingCodexTurn = !isQueued && prov === 'codex' && !refs.lastTurnId;
        refs.steerBtn.disabled = Boolean(refs.steerBusy) || awaitingCodexTurn;
        refs.steerBtn.title = awaitingCodexTurn ? '…' : '';
      }
    }
  }
  pruneStoppingRoom(room.room_id);
  // Batch thinking DOM writes and scroll-to-bottom after all read phases to avoid per-card reflow thrashing.
  for (const item of thinkingScrollUpdates) {
    item.tb.textContent = item.think;
  }
  for (const item of thinkingScrollUpdates) {
    if (item.autoScroll) item.tb.scrollTop = item.tb.scrollHeight;
  }
}

