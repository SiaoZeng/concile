import { updateActivity } from './activity';
import { avatar } from './visual';
import { getLocale, localizedSeatStatus, t } from './i18n';
import { escapeHtml, StreamingMarkdownView } from './markdown';
import { D, editDraft, H, pruneStoppingRoom, reportDraftError, S, ST } from './state';
import type { LiveCardRefs, Room, SeatRunState } from './types';
import { mk, announce, formatElapsed, providerBadgeMeta, providerClass, seatSupportsLiveSteer, showToast, stripModelPath, turnReadyForLiveSteer } from './utils';

function rescueDraftToComposer(roomId: string, handle: string, draft: string): void {
  const clean = draft.trim();
  const current = S.drafts.get(roomId);
  if (!clean || !current) return;
  const cur = current.text;
  const entry = `@${handle} ${clean}`;
  editDraft(cur ? `${cur}\n${entry}` : entry, roomId);
  if (ST.currentRoom?.room_id !== roomId) return;
  H.updateRoutePreview();
  showToast(t('msg.draftMovedToComposer', { seat: handle }));
}

function createLiveCard(handle: string, st: SeatRunState, roomId: string, runId: string): LiveCardRefs {
  const prov = st.provider || handle;
  const card = mk('div', `msg-card streaming ${providerClass(prov, handle)}`);

  const head = mk('div', 'msg-head');

  const dot = avatar(prov);
  const sp = mk('span', 'speaker', `@${handle}`);
  const pMeta = providerBadgeMeta(prov);
  const pb = mk('span', `provider-badge ${pMeta.cls}`, pMeta.short);
  head.append(dot, sp, pb);

  if (st.slash === 'btw') {
    card.classList.add('btw-reply');
    const btwPill = mk('span', 'pill slash-pill', '/btw');
    head.appendChild(btwPill);
  }

  const cleanModel = stripModelPath(st.model || '');
  if (cleanModel && cleanModel.toLowerCase() !== handle.toLowerCase()) {
    const mp = mk('span', 'pill', cleanModel);
    head.appendChild(mp);
  }
  if (st.effort) {
    const ep = mk('span', 'pill', t('msg.thinkingPill', { effort: st.effort }));
    head.appendChild(ep);
  }
  const statusPill = mk('span', 'pill', localizedSeatStatus(st.status));
  head.appendChild(statusPill);

  const seatStopBtn = mk('button', 'icon-btn');
  seatStopBtn.style.marginLeft = 'auto';
  seatStopBtn.textContent = '⏹';
  seatStopBtn.title = `${t('menu.stop')} @${handle}`;
  seatStopBtn.setAttribute('aria-label', seatStopBtn.title);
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

  const thinkingDetails = mk('details', 'thinking-box');
  thinkingDetails.style.display = 'none';
  const sum = mk('summary', undefined, t('msg.thinkingLive'));
  const thinkingBody = mk('div', 'thinking-content');
  thinkingDetails.append(sum, thinkingBody);
  card.appendChild(thinkingDetails);

  const mdView = new StreamingMarkdownView();
  card.appendChild(mdView.el);

  const placeholderEl = mk('div');
  placeholderEl.innerHTML = `<em>${escapeHtml(t('msg.placeholderWorking'))}</em>`;
  card.appendChild(placeholderEl);

  // Live step/tool activity stays pinned at the bottom of the card so long prose never hides live progress.
  const activityEl = mk('div', 'activity-line');
  activityEl.style.display = 'none';
  const progressEl = mk('div', 'activity-line peer-progress');
  card.append(activityEl, progressEl);

  const errorEl = mk('div');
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

  const steerRow = mk('div', 'steer-row');
  const inp = mk('input');
  inp.placeholder = prov === 'codex' ? t('msg.steerPlaceholder') : t('msg.steerProviderPlaceholder', { seat: handle });
  const btn = mk('button', 'btn', t('msg.steerBtn'));
  const sendSteer = () => {
    if (refs.steerBusy || steerRow.style.display === 'none') return;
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
        // A delayed failure may outlive the field, its turn or even another draft.
        if (inp.value || !inp.isConnected || !inp.getClientRects().length || wasQueued !== refs.isQueued
            || (payload.expected_turn_id && payload.expected_turn_id !== refs.lastTurnId)) {
          rescueDraftToComposer(roomId, handle, txt);
        } else {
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
  const toggle = mk('button', 'steer-toggle', t('shell.hint', { seat: handle }));
  toggle.setAttribute('aria-expanded', 'false');
  toggle.onclick = () => {
    const open = toggle.getAttribute('aria-expanded') !== 'true';
    toggle.setAttribute('aria-expanded', String(open));
    if (open) inp.focus();
  };
  steerRow.append(toggle, inp, btn);
  card.appendChild(steerRow);
  refs.steerRow = steerRow;
  refs.steerInput = inp;
  refs.steerBtn = btn;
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
  if (ST.currentRoom?.auto_mode !== 'group' && !refs.repeatedMarker && text !== refs.lastText && (text.match(/^[ \t]*`?\[CONCILE_STATUS\s+status\s*=/gim)?.length || 0) >= 2) {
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
      facts.push(t(st.quiet_tool ? 'ctx.quietTool' : 'ctx.quiet', { duration }));
    }
    if (refs.repeatedMarker) facts.push(t('ctx.repeat'));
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
      if (refs.steerInput?.value) {
        rescueDraftToComposer(room.room_id, key.slice(refs.runId.length + 1), refs.steerInput.value);
      }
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
    if (st.turn_id && refs.lastTurnId && refs.lastTurnId !== st.turn_id && refs.steerInput?.value) {
      rescueDraftToComposer(room.room_id, handle, refs.steerInput.value);
      refs.steerInput.value = '';
    }
    refs.lastTurnId = st.turn_id || refs.lastTurnId;
    refs.lastRawStatus = st.status || refs.lastRawStatus;
    refs.supportsLiveSteer = seatSupportsLiveSteer(handle, st.provider || handle) && turnReadyForLiveSteer(handle, st);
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
        if (wasEmpty && !st.partial_text && !st.activity) refs.thinkingDetails.open = true;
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
      // Never silently repurpose an unsent queue note as an instruction to a running turn.
      if ((!showSteer || (prevQueued && !isQueued)) && refs.steerInput?.value) {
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
  updateActivity(room);
  // Batch thinking DOM writes and scroll-to-bottom after all read phases to avoid per-card reflow thrashing.
  for (const item of thinkingScrollUpdates) {
    item.tb.textContent = item.think;
  }
  for (const item of thinkingScrollUpdates) {
    if (item.autoScroll) item.tb.scrollTop = item.tb.scrollHeight;
  }
}

