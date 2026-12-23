import { getLocale, localizedSeatStatus, normalizeLocale, setLocale, t } from './i18n';
import {
  type AppState,
  clearStatusError,
  D,
  H,
  hasRunningRun,
  jumpToBottom,
  pruneStoppingRoom,
  reportDraftError,
  revealConversation,
  roomDraft,
  S,
  scrollToEndIfFollowing,
  setStatusError,
  startDraft,
  ST,
  store,
  updateEmptyState,
  updateJumpButton,
  useLongPoll,
} from './state';
import { callServerTool } from './transport';
import type {
  Catalog,
  ConcileEvent,
  InstanceActionArgs,
  ProviderInstance,
  Room,
  SeatConfig,
  SeatSessionRecord,
  Snapshot,
} from './types';
import {
  copyTextToClipboard,
  deferPanelRefreshOnBlur,
  announce,
  detectActiveSlash,
  safeDigestHex,
  safeRandomUuid,
  showToast,
} from './utils';

/** The transcript log is `aria-live=off`; replies and notes that arrive while the room is open are spoken here. */
function announceArrivals(events: ConcileEvent[]): void {
  const replies = events.filter((ev) => ev.author_seat !== 'user' && ['proposal', 'critique', 'decision'].includes(ev.kind));
  const notes = events.filter((ev) => ev.kind === 'system_note');
  const latest = notes[notes.length - 1];
  const pause = latest?.metadata;
  const priorityNote = pause?.auto_mode === 'group' ||
    (pause?.autopilot && pause.autopilot_event === 'stop_andon' && pause.reason_code === 'need_human');
  if (priorityNote) {
    // A stop notice can arrive alongside its seat reply. Speak both, with the notice first.
    const chars = Array.from(latest.display_content ?? latest.content);
    const text = chars.length <= 1024 ? chars.join('') : chars.slice(0, 512).join('') + ' … ' + chars.slice(-512).join('');
    announce(t('a11y.newNote', { text }), 'waiting');
  }
  if (replies.length === 1) announce(t('a11y.newReply', { seat: replies[0].author_seat }), 'reply');
  else if (replies.length > 1) announce(t('a11y.newReplies', { count: replies.length }), 'reply');
  else if (latest && !priorityNote) announce(t('a11y.newNote', { text: latest.content.slice(0, 200) }), 'reply');
}

export async function createConversationInProject(
  workspacePath: string,
  layout?: 'stream' | 'split',
): Promise<void> {
  H.closeRoomMenu();
  const defaultTitle = t('sidebar.newMultiChatTitle');
  const baseName = workspacePath ? workspacePath.split('/').filter(Boolean).pop() || 'Multi-Chat' : defaultTitle;
  revealConversation();
  try {
    await dispatch({
      action: 'create_room',
      title: workspacePath ? `${baseName} Concile` : defaultTitle,
      workspace: workspacePath,
      layout: layout || ST.currentRoom?.layout || 'stream',
    });
    D.elComposerTa?.focus();
  } catch (err: any) {
    setStatusError(String(err?.message || err), 'action');
  }
}

export async function copyRoomItem(roomId: string, copyMode: 'markdown' | 'last_round' | 'room_id' | 'workspace', label: string): Promise<void> {
  H.closeRoomMenu();
  try {
    const sc = await dispatch({ action: 'copy_room', room_id: roomId, copy_mode: copyMode });
    const text = String(sc?.copied_text || '');
    if (!text) {
      showToast(t('toast.nothingToCopy'));
      return;
    }
    const ok = await copyTextToClipboard(text);
    showToast(ok ? t('toast.copied', { label }) : t('toast.clipboardBlocked'));
  } catch (err: any) {
    setStatusError(String(err?.message || err), 'action');
  }
}


/** Patch a room locally (sidebar/header/provider panel) before the server confirms. */
export function optimisticRoomPatch(roomId: string, patch: Partial<Room>): void {
  const cur = ST.currentRoom;
  const nextRoom = cur && cur.room_id === roomId ? { ...cur, ...patch } : cur;
  store.set({
    allRooms: ST.allRooms.map((r) => (r.room_id === roomId ? { ...r, ...patch } : r)),
    currentRoom: nextRoom,
  });
  if (cur && nextRoom && nextRoom !== cur && patch.layout && patch.layout !== cur.layout) H.relayoutHistory(nextRoom);
  S.roomsHash = '';
  S.lastSidebarKey = '';
  H.updateSidebar();
  H.updateHeader();
  H.updateProviderPanel();
  H.updateMentionBar();
  if (patch.auto_mode) H.updateComposerActions();
  H.syncAutopilotPauseCards?.();
}

export function handleActionError(err: any): void {
  setStatusError(String(err?.message || err), 'action');
  // Re-sync with the server so optimistic state never sticks after a failure.
  void fetchState(S.desiredRoomId || ST.currentRoom?.room_id, true);
}

export function setRoomFlags(roomId: string, flags: { pinned?: boolean; unread?: boolean; archived?: boolean }): Promise<boolean> {
  const patch: Partial<Room> = { ...flags };
  if (flags.archived) patch.pinned = false;
  optimisticRoomPatch(roomId, patch);
  return dispatch({ action: 'set_room_flags', room_id: roomId, ...flags })
    .then(() => true)
    .catch((err) => {
      handleActionError(err);
      return false;
    });
}

export function setRoomLayout(roomId: string, layout: 'stream' | 'split'): Promise<any> {
  optimisticRoomPatch(roomId, { layout });
  return dispatch({ action: 'update_room', room_id: roomId, layout }).catch(handleActionError);
}

export function requestStop(roomId: string): Promise<any> {
  // Empty Set marks a room-wide stop_run in-flight (wildcard) until dispatch() hydrates authoritative stopped_run_ids.
  S.stoppingRooms.set(roomId, new Set());
  const addedSeatKeys: string[] = [];
  if (ST.currentRoom?.room_id === roomId) {
    for (const [key, refs] of S.liveCards.entries()) {
      if (S.stoppingSeats.has(key)) continue;
      S.stoppingSeats.add(key);
      addedSeatKeys.push(key);
      refs.statusPill.textContent = t('msg.statusStopping');
      refs.card.classList.add('stopping');
      refs.seatStopBtn.disabled = true;
    }
    S.lastActionKey = '';
    H.updateComposerActions();
  }
  return dispatch({ action: 'stop_run', room_id: roomId })
    .then((sc) => {
      showToast(t('toast.stopped'));
      if (ST.currentRoom?.room_id === roomId && ST.activeRuns.some((r) => r.status === 'running')) {
        window.setTimeout(() => {
          if (ST.currentRoom?.room_id === roomId) void fetchState(roomId);
        }, 350);
      } else {
        S.stoppingRooms.delete(roomId);
      }
      return sc;
    })
    .catch((err) => {
      S.stoppingRooms.delete(roomId);
      for (const k of addedSeatKeys) S.stoppingSeats.delete(k);
      if (ST.currentRoom?.room_id === roomId) {
        for (const [key, refs] of S.liveCards.entries()) {
          if (S.stoppingSeats.has(key)) continue;
          refs.card.classList.remove('stopping');
          refs.seatStopBtn.disabled = false;
          if (refs.lastRawStatus) refs.statusPill.textContent = localizedSeatStatus(refs.lastRawStatus);
        }
      }
      handleActionError(err);
    })
    .finally(() => {
      if (ST.currentRoom?.room_id === roomId) pruneStoppingRoom(roomId);
      S.lastActionKey = '';
      H.updateComposerActions();
    });
}

export function markSwitchingRoom(roomId: string): void {
  if (!roomId) return;
  S.desiredRoomId = roomId;
  for (const el of Array.from(D.elRoomList.querySelectorAll<HTMLElement>('.room-item[data-room-id]'))) {
    el.classList.toggle('active', el.dataset.roomId === roomId);
  }
  D.elCanvas.classList.add('loading');
}

export function switchRoom(roomId: string): void {
  if (!roomId) return;
  if (roomId === ST.currentRoom?.room_id && roomId === S.desiredRoomId) return;
  markSwitchingRoom(roomId);
  void fetchState(roomId, true);
}


/**
 * The store patch of a room snapshot: lists the snapshot carries replace the stored ones; a list it omits
 * (compact poll) keeps the stored one, except after a room switch, where it is cleared.
 */
export function snapshotPatch(snap: Snapshot, roomChanged: boolean): Partial<AppState> {
  const keep = <K extends keyof AppState>(key: K, value: AppState[K] | undefined, empty: AppState[K]): AppState[K] =>
    value !== undefined ? value : roomChanged ? empty : ST[key];
  let seatSessions: SeatSessionRecord[] | undefined;
  if (Array.isArray(snap.seat_sessions)) {
    seatSessions = snap.seat_sessions;
  } else if (snap.seat_sessions && typeof snap.seat_sessions === 'object') {
    seatSessions = Object.entries(snap.seat_sessions).map(([handle, rec]) => ({
      ...rec,
      seat_handle: rec?.seat_handle || handle,
    }));
  }
  const list = <T,>(value: T[] | undefined): T[] | undefined => (Array.isArray(value) ? value : undefined);
  const activeRun = snap.active_run || null;
  return {
    currentRoom: snap.room,
    allRooms: snap.rooms || ST.allRooms,
    seatSessions: keep('seatSessions', seatSessions, []),
    effectiveSeatPolicies: snap.effective_seat_policies || {},
    roomGoals: keep('roomGoals', list(snap.goals), []),
    worktreePatchPreview: roomChanged ? null : ST.worktreePatchPreview,
    pendingInteractions: list(snap.pending_interactions) || [],
    workspaceRecoveryInteractions: list(snap.workspace_recovery_interactions) || [],
    roomAttachments: keep('roomAttachments', list(snap.attachments), []),
    workTotal: keep('workTotal', snap.work_total, 0),
    workStamp: keep('workStamp', snap.work_stamp, 0),
    roomWorkflows: keep('roomWorkflows', list(snap.workflows), []),
    roomWorktrees: keep('roomWorktrees', list(snap.worktrees), []),
    latestRuns: keep('latestRuns', list(snap.runs), []),
    activeRun,
    activeRuns: list(snap.active_runs) || (activeRun ? [activeRun] : []),
  };
}

export function applySnapshot(next: any, source: 'poll' | 'other' = 'other'): void {
  if (!next || !next.room || !Array.isArray(next.events) || next.unchanged) return;
  H.mountShell();

  // Sync persisted DB locale across hosts (unless user explicitly forced ?lang= in URL).
  const dbLoc = normalizeLocale(next.locale);
  if (dbLoc && !S.urlForcedLocale) {
    S.localeSyncedFromDb = true;
    if (dbLoc !== getLocale()) {
      setLocale(dbLoc, true);
      H.updateShellLocale();
      S.lastSidebarKey = '';
      S.lastHeaderKey = '';
      S.lastProviderKey = '';
      S.lastMentionKey = '';
      S.lastAttachmentKey = '';
      S.lastActionKey = '';
      for (const refs of S.liveCards.values()) refs.card.remove();
      S.liveCards.clear();
      if (ST.currentRoom) H.relayoutHistory(ST.currentRoom);
    }
  }

  // Polls and earlier mutations may carry a seat list older than the latest local edit.
  const pending = seatWrites.get(next.room.room_id);
  const snap: Snapshot = pending
    ? { ...next, room: { ...next.room, ...pending.patch } }
    : next;
  const room = snap.room;
  const roomChanged = room.room_id !== S.lastRenderedRoomId;
  const scopeChanged = roomChanged || room.workspace_path !== ST.currentRoom?.workspace_path;
  const layoutChanged = !roomChanged && room.layout !== S.lastRenderedLayout;
  S.desiredRoomId = room.room_id;
  if (D.elCanvas.classList.contains('loading')) D.elCanvas.classList.remove('loading');
  if (source === 'poll') {
    S.stateVersion = typeof next.state_version === 'string' ? next.state_version : '';
    if (S.stateVersion) S.serverSupportsVersion = true;
    if (Array.isArray(next.rooms) && typeof next.rooms_hash === 'string') S.roomsHash = next.rooms_hash;
    if (Array.isArray(next.runs) && typeof (next as any).runs_hash === 'string') S.runsHash = (next as any).runs_hash;
  } else {
    // Both an opening tool result and a dispatch supersede earlier polls,
    // including the unscoped request issued during MCP initialization.
    S.stateReqSeq++;
    S.pollAbort?.abort();
    S.pollAbort = null;
    // Dispatch/tool-result snapshots carry no cursor token: next poll re-syncs version + rooms + runs.
    S.stateVersion = '';
    S.roomsHash = '';
    S.runsHash = '';
  }

  if (roomChanged) {
    S.roomEpoch++;
    D.elComposerTa.value = roomDraft(room.room_id).text;
    S.editingSeatHandle = null;
    S.customWsEditing = false;
    S.customWsDraft = '';
    H.closeSlashPopup();
  }
  if (Array.isArray(snap.attachments)) {
    const draftSet = S.drafts.get(room.room_id)?.attachments;
    if (draftSet && draftSet.size > 0) {
      const liveIds = new Set(snap.attachments.map((a) => a.attachment_id));
      for (const id of Array.from(draftSet)) {
        if (!liveIds.has(id)) draftSet.delete(id);
      }
    }
  }
  // One store write: subscribers (banners, notifications) render once per snapshot.
  const patch = snapshotPatch(snap, roomChanged);
  if (roomChanged) {
    patch.statusError = roomDraft(room.room_id).error;
    patch.statusErrorSource = patch.statusError ? 'action' : '';
  }
  store.set(patch);

  if (roomChanged) {
    S.lastRenderedRoomId = room.room_id;
    S.lastRenderedLayout = room.layout;
    S.allEvents = [...snap.events];
    S.lastEventSeq = S.allEvents.length > 0 ? S.allEvents[S.allEvents.length - 1].seq : 0;
    H.resetHistoryDOM();
    for (const refs of S.liveCards.values()) refs.card.remove();
    S.liveCards.clear();
    S.stoppingSeats.clear();
    S.runsHash = Array.isArray(snap.runs) && typeof (next as any).runs_hash === 'string' ? (next as any).runs_hash : '';
    S.scrollCtrl?.setFollowing(true);
    H.appendCommittedEvents(S.allEvents, room);
  } else if (layoutChanged) {
    S.lastRenderedLayout = room.layout;
    // Merge any fresh events first, then re-layout history cleanly once.
    if (snap.incremental) {
      for (const ev of snap.events) {
        if (ev.seq > S.lastEventSeq) {
          S.allEvents.push(ev);
          S.lastEventSeq = ev.seq;
        }
      }
    } else {
      S.allEvents = [...snap.events];
      S.lastEventSeq = S.allEvents.length > 0 ? S.allEvents[S.allEvents.length - 1].seq : 0;
    }
    H.resetHistoryDOM();
    H.appendCommittedEvents(S.allEvents, room);
  } else {
    // Detect confirmed rewind in a full or incremental snapshot so removed events are reflected cleanly.
    const isConfirmedRewindEvent = (ev: ConcileEvent): boolean =>
      ev.seq > S.lastEventSeq &&
      ev.metadata?.rewind === true &&
      (ev.metadata?.decision === 'confirm_chat_only' || ev.metadata?.decision === 'confirm_chat_and_files');
    const hasConfirmedRewind = snap.events.some(isConfirmedRewindEvent);
    if ((!snap.incremental && hasConfirmedRewind) || (!snap.incremental && snap.events.length === 0 && S.allEvents.length > 0)) {
      S.allEvents = [...snap.events];
      S.lastEventSeq = S.allEvents.length > 0 ? S.allEvents[S.allEvents.length - 1].seq : 0;
      H.resetHistoryDOM();
      H.appendCommittedEvents(S.allEvents, room);
    } else if (snap.incremental && hasConfirmedRewind) {
      // Incremental snapshot saw a confirmed rewind: trigger a full reload to prune removed events.
      void fetchState(room.room_id, true);
    } else {
      // Incremental append-only update!
      const newlyArrived: ConcileEvent[] = [];
      for (const ev of snap.events) {
        if (ev.seq > S.lastEventSeq) {
          S.allEvents.push(ev);
          newlyArrived.push(ev);
          S.lastEventSeq = ev.seq;
        }
      }
      H.appendCommittedEvents(newlyArrived, room);
      announceArrivals(newlyArrived);
    }
  }

  H.reconcileLiveZone(room);
  updateEmptyState();
  H.updateSidebar();
  if (scopeChanged || !deferPanelRefreshOnBlur(D.elHeader, () => { S.lastHeaderKey = ''; H.updateHeader(); })) {
    H.updateHeader();
  }
  if (scopeChanged || !deferPanelRefreshOnBlur(D.elProviderSlot, () => { S.lastProviderKey = ''; H.updateProviderPanel(); })) {
    H.updateProviderPanel();
  }
  H.updateMentionBar();
  H.updateAttachmentBar();
  H.updateComposerActions();
  H.syncAutopilotPauseCards();

  // Keep seat-aware slash capabilities & workspace skills synchronized for the active room.
  const scopeKey = JSON.stringify([
    room.room_id,
    room.workspace_path || '',
    Boolean(room.worktree_enabled),
    room.primary_writer || '',
    (room.seat_configs || []).map((s) => [s.handle, s.provider, s.access_mode, s.plan_mode, s.enabled]),
    ST.effectiveSeatPolicies,
    next.acp_command_revision || "",
  ]);
  const snapCatRev = typeof next.catalog_revision === 'string' ? next.catalog_revision : '';
  const catRevChanged = Boolean(snapCatRev && snapCatRev !== S.lastCatalogRevision);
  if (scopeKey !== S.lastCatalogScopeKey || catRevChanged) {
    S.lastCatalogScopeKey = scopeKey;
    if (snapCatRev) S.lastCatalogRevision = snapCatRev;
    void fetchCatalog(false, room.room_id);
  }

  if (S.scrollCtrl?.isFollowing()) {
    scrollToEndIfFollowing();
  } else {
    updateJumpButton();
  }
  schedulePoll();
}


export async function fetchCatalog(forceRefresh = false, roomIdOverride?: string): Promise<void> {
  try {
    const sequence = ++S.catalogRequest;
    const targetRoomId = roomIdOverride ?? ST.currentRoom?.room_id ?? (S.desiredRoomId || undefined);
    const args: Record<string, any> = { force_refresh: forceRefresh, locale: getLocale(), compact: true };
    if (targetRoomId) args.room_id = targetRoomId;
    const res = await callServerTool('concile_app_catalog', args);
    if (sequence !== S.catalogRequest || (targetRoomId && ST.currentRoom && targetRoomId !== ST.currentRoom.room_id)) return;
    if (res?.structuredContent?.providers) {
      const catalog = res.structuredContent as unknown as Catalog;
      store.set({ catalog });
      if (typeof catalog.catalogRevision === 'string' && catalog.catalogRevision) {
        S.lastCatalogRevision = catalog.catalogRevision;
      }
      // Server answered from a stale cache while revalidating: pick up fresh models shortly.
      if ((res.structuredContent as any).refreshing && S.catalogRetryTimer === null) {
        S.catalogRetryTimer = window.setTimeout(() => {
          S.catalogRetryTimer = null;
          void fetchCatalog(false);
        }, 8000);
      }
      S.lastSidebarKey = '';
      H.updateSidebar();
      if (!deferPanelRefreshOnBlur(D.elHeader, () => { S.lastHeaderKey = ''; H.updateHeader(); })) {
        S.lastHeaderKey = '';
        H.updateHeader();
      }
      if (!deferPanelRefreshOnBlur(D.elProviderSlot, () => { S.lastProviderKey = ''; H.updateProviderPanel(); })) {
        S.lastProviderKey = '';
        H.updateProviderPanel();
      }
      if (ST.currentRoom?.seat_configs.some(s => s.provider === 'claude')) {
        S.lastMentionKey = '';
        H.updateMentionBar();
      }
      if (S.slashPopupOpen) H.updateSlashPopup(true);
    }
  } catch (err: any) {
    if (!ST.statusError || ST.statusErrorSource === 'poll') {
      setStatusError(String(err?.message || err), 'poll');
    }
  }
}


export async function fetchState(roomId?: string, fullReload = false): Promise<void> {
  // Background polls never stack; explicit reloads (room switch) supersede whatever is in flight.
  if (!fullReload && S.activePollSeq !== null) return;
  const seq = ++S.stateReqSeq;
  S.activePollSeq = seq;
  if (S.pollAbort) {
    S.pollAbort.abort();
    S.pollAbort = null;
  }
  if (S.pollTimer !== null) {
    window.clearTimeout(S.pollTimer);
    S.pollTimer = null;
  }
  const targetRoomId = roomId || S.desiredRoomId || ST.currentRoom?.room_id;
  const sameRoom = Boolean(targetRoomId && targetRoomId === S.lastRenderedRoomId);
  const args: Record<string, any> = {};
  if (targetRoomId) args.room_id = targetRoomId;
  if (!fullReload && sameRoom && S.lastEventSeq > 0) {
    args.after_seq = S.lastEventSeq;
  }
  let longPoll = false;
  if (S.serverSupportsVersion) {
    args.compact = true;
    if (!fullReload && sameRoom && S.roomsHash) args.known_rooms_hash = S.roomsHash;
    if (!fullReload && sameRoom && S.runsHash) args.known_runs_hash = S.runsHash;
    if (!fullReload && sameRoom && S.stateVersion) {
      args.known_version = S.stateVersion;
      if (useLongPoll()) {
        longPoll = true;
        args.wait_ms = hasRunningRun() ? 1500 : 20000;
      }
    }
  }
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  if (controller && longPoll) S.pollAbort = controller;
  let failed = false;
  try {
    const res = await callServerTool('concile_app_state', args, controller?.signal);
    if (seq !== S.stateReqSeq) return; // superseded by a room switch / dispatch
    const sc = res?.structuredContent;
    clearStatusError('poll');
    if (sc?.unchanged) return;
    if (sc) {
      if (!fullReload && S.desiredRoomId && sc.room?.room_id && sc.room.room_id !== S.desiredRoomId) return;
      applySnapshot(sc, 'poll');
    }
  } catch (err: any) {
    if (err?.name === 'AbortError' || seq !== S.stateReqSeq) return;
    failed = true;
    S.stateVersion = '';
    setStatusError(String(err?.message || err || t('error.loadFailed')), 'poll');
  } finally {
    if (S.pollAbort === controller) S.pollAbort = null;
    if (S.activePollSeq === seq) {
      S.activePollSeq = null;
      schedulePoll(failed ? 2500 : undefined);
    }
  }
}

export function schedulePoll(delayOverride?: number): void {
  if (S.pollTimer !== null) {
    window.clearTimeout(S.pollTimer);
    S.pollTimer = null;
  }
  if (ST.httpAuthRequired) return;
  if (S.activePollSeq !== null) return; // the in-flight request reschedules itself when it settles
  const running = hasRunningRun();
  let delay: number;
  if (delayOverride !== undefined) {
    delay = delayOverride;
  } else if (document.hidden) {
    delay = running ? 3000 : 20000; // background tab: keep sidebar fresh at minimal cost
  } else if (useLongPoll() && S.stateVersion) {
    delay = running ? 150 : 250; // server holds the request until something changes; cap cross-room churn
  } else {
    delay = running ? 200 : 2500;
  }
  S.pollTimer = window.setTimeout(() => {
    S.pollTimer = null;
    void fetchState();
  }, delay);
}

/** A content-derived retry key is only reused inside this window (a later identical message is a new intent). */
const DISPATCH_RETRY_WINDOW_MS = 120_000;

function reusableRequestId(stored: string | null | undefined): string | undefined {
  if (!stored) return undefined;
  const at = stored.lastIndexOf('@');
  if (at <= 0) return undefined;
  const ts = Number(stored.slice(at + 1));
  return Number.isFinite(ts) && Date.now() - ts < DISPATCH_RETRY_WINDOW_MS ? stored.slice(0, at) : undefined;
}

/**
 * Read-only actions: no user intent to make idempotent (no retry key, no `request_status` recovery, whose receipt
 * would not carry the result), no snapshot to apply and no status side effects (an action error on screen stays).
 */
const READ_ONLY_ACTIONS: ReadonlySet<string> = new Set(['search', 'export_room_chunk']);

async function readOnlyDispatch(args: Record<string, any>): Promise<any> {
  const sc = (await callServerTool('concile_app_dispatch', args))?.structuredContent;
  if (!sc) throw new Error(t('error.loadFailed'));
  if (sc.error) throw new Error(String(sc.error));
  return sc;
}

// Seat, mode and limit edits affect routing. Keep their persistence order identical to the
// user's edits, including blur commits. A rejected predecessor invalidates dependent edits.
type SeatWrite = { patch: Pick<Room, 'seat_configs' | 'default_access_mode' | 'auto_mode' | 'auto_max_rounds' | 'serial_writers'>; done: Promise<any>; stale?: boolean };
const seatWrites = new Map<string, SeatWrite>();

export async function dispatch(args: Record<string, any>): Promise<any> {
  if (READ_ONLY_ACTIONS.has(String(args.action))) return readOnlyDispatch(args);
  const room = ST.currentRoom;
  const previous = seatWrites.get(args.room_id);
  if (room && room.room_id === args.room_id && (['update_seats', 'set_access_all'].includes(args.action)
      || (args.action === 'update_room' && (args.auto_mode != null || args.auto_max_rounds != null || args.serial_writers != null)))) {
    const patch = { seat_configs: args.seat_configs ?? room.seat_configs, default_access_mode: room.default_access_mode,
      auto_mode: room.auto_mode, auto_max_rounds: room.auto_max_rounds, serial_writers: room.serial_writers };
    const done = (previous?.done ?? Promise.resolve()).then(() => dispatchMutation(args, patch));
    seatWrites.set(args.room_id, { patch, done });
    try {
      return await done;
    } finally {
      if (seatWrites.get(args.room_id)?.done === done) seatWrites.delete(args.room_id);
    }
  }
  return dispatchMutation(args);
}

// A room Stop must also reach work that is still waiting for a seat edit or its request digest.
// Once transport starts, cancellation belongs to the server and the request journal.
const unsent = new Set<{ room: string; cancel: () => void }>();

async function dispatchMutation(args: Record<string, any>, patch?: SeatWrite['patch']): Promise<any> {
  const epoch = S.roomEpoch;
  const draft = S.drafts.get(args.room_id);
  const roomStop = args.action === 'stop_run' && !args.seat_handle && !args.targets && !args.run_id;
  const slashStop = args.action === 'send' && /^\/stop(?:\s|$)/i.test(String(args.prompt || '').trim());
  if (roomStop || (slashStop && !args.targets && !args.prompt.includes('@'))) {
    const write = seatWrites.get(args.room_id);
    if (write) write.stale = true;
    for (const item of unsent) {
      if (item.room !== args.room_id) continue;
      unsent.delete(item);
      item.cancel();
    }
  }
  const digest = safeDigestHex(JSON.stringify(args));
  let hash: string;
  if (!slashStop && (args.action === 'send' || args.action === 'discuss')) {
    let cancel!: () => void;
    const stopped = new Promise<void>(resolve => { cancel = resolve; });
    const item = { room: args.room_id, cancel };
    unsent.add(item);
    try {
      const ready = Promise.all([digest, seatWrites.get(args.room_id)?.done]);
      const result = await Promise.race([ready, stopped]);
      if (!result || !unsent.has(item)) throw new Error(t('composer.cancelledBeforeSend'));
      hash = result[0];
    } finally {
      unsent.delete(item);
    }
  } else {
    hash = await digest;
  }
  const key = 'concile.pending.' + hash;
  let requestId = reusableRequestId(S.pendingDispatchIds.get(key));
  try { requestId ??= reusableRequestId(sessionStorage.getItem(key)); } catch { /* Embedded storage may be disabled. */ }
  requestId ??= safeRandomUuid();
  const stamped = `${requestId}@${Date.now()}`;
  S.pendingDispatchIds.set(key, stamped);
  if (S.pendingDispatchIds.size > 64) {
    const oldest = S.pendingDispatchIds.keys().next().value;
    if (oldest !== undefined) S.pendingDispatchIds.delete(oldest);
  }
  try { sessionStorage.setItem(key, stamped); } catch { /* The in-memory identity remains valid. */ }
  args = { ...args, client_request_id: requestId };
  const isIdempotentControl =
    args.action === 'stop_run' ||
    args.action === 'copy_room' ||
    (args.action === 'worktree_action' && (args.subaction === 'prune' || args.subaction === 'preview_patch'));
  const forget = () => {
    S.pendingDispatchIds.delete(key);
    try { sessionStorage.removeItem(key); } catch { /* Storage unavailable. */ }
  };
  let res;
  try {
    res = await callServerTool('concile_app_dispatch', args);
  } catch (error: any) {
    if (error?.serverReplied || error?.status === 401) {
      if (!error?.requestStatus || error.requestStatus === 'failed' || (isIdempotentControl && error.requestStatus === 'outcome_unknown')) {
        forget();
      }
      throw error;
    }
    res = await callServerTool('concile_app_dispatch', {
      action: 'request_status', room_id: args.room_id, client_request_id: requestId,
    });
  }
  const sc = res?.structuredContent as any;
  if (!sc) throw new Error(t('error.loadFailed'));
  if (sc.error) {
    if (!sc.request_status || sc.request_status === 'failed' || (isIdempotentControl && sc.request_status === 'outcome_unknown')) {
      forget();
    }
    throw new Error(String(sc.error));
  }
  forget();
  // Let the final authoritative response replace its optimistic patch.
  if (patch) {
    const write = seatWrites.get(args.room_id);
    if (write?.patch !== patch) return sc;
    seatWrites.delete(args.room_id);
    if (write.stale) {
      // A pre-Stop snapshot can still list the cancelled run as active.
      if (S.desiredRoomId === args.room_id) void fetchState(args.room_id, true);
      return sc;
    }
  }
  const actName = String(args.action || '');
  // A late composer reply (including a fork) settles its original draft only. Poll the current
  // view for fresh state rather than replaying an old snapshot after A -> B -> A.
  if (['send', 'discuss', 'steer_seat', 'upload_attachment', 'delete_attachment'].includes(actName)
      && (epoch !== S.roomEpoch || draft !== S.drafts.get(args.room_id)
          || (S.desiredRoomId && S.desiredRoomId !== args.room_id))) {
    if (S.desiredRoomId === args.room_id) void fetchState(args.room_id, true);
    return sc;
  }
  const navSwitchAction =
    actName === 'create_room' ||
    actName === 'fork_room' ||
    actName === 'import_room' ||
    (actName === 'send' && Boolean(sc?.forked_room)) ||
    (actName === 'delete_room' && Boolean(args.room_id && (args.room_id === ST.currentRoom?.room_id || args.room_id === S.desiredRoomId))) ||
    (actName === 'set_room_flags' && args.archived === true && Boolean(args.room_id && (args.room_id === ST.currentRoom?.room_id || args.room_id === S.desiredRoomId)));
  const activeTargetRoom = S.desiredRoomId || ST.currentRoom?.room_id || '';
  const isBgRoomAction =
    !navSwitchAction &&
    Boolean(activeTargetRoom) &&
    Boolean(
      (sc?.room?.room_id && sc.room.room_id !== activeTargetRoom) ||
        (args.room_id && args.room_id !== activeTargetRoom),
    );
  if (!isBgRoomAction && (!sc?.room || sc.room.room_id === ST.currentRoom?.room_id)) clearStatusError('action');
  if (roomStop) {
    const stopRid = String(sc?.room?.room_id || args.room_id || '');
    const ids: string[] = Array.isArray(sc?.stopped_run_ids)
      ? sc.stopped_run_ids
      : (sc?.active_runs || []).filter((r: any) => r.status === 'running').map((r: any) => r.run_id);
    if (stopRid && ids.length) S.stoppingRooms.set(stopRid, new Set(ids));
    else if (stopRid) S.stoppingRooms.delete(stopRid);
  }
  if (isBgRoomAction) {
    if (Array.isArray(sc.rooms)) {
      store.set({ allRooms: sc.rooms });
      S.roomsHash = '';
      S.lastSidebarKey = '';
      H.updateSidebar();
    }
  } else if (sc?.room) {
    applySnapshot(sc, 'other');
  }
  return sc;
}

/**
 * Global `instance_action` (no room): resolves to the server's instance list after the subaction. The catalog
 * carries the instances (`providerInstances`); the reply's list is applied to it at once, and the snapshot's
 * changed `catalog_revision` refetches the rest of the catalog.
 */
export async function instanceAction(args: InstanceActionArgs): Promise<ProviderInstance[]> {
  const sc = await dispatch({ action: 'instance_action', ...args });
  const list: ProviderInstance[] = Array.isArray(sc?.instances) ? sc.instances : [];
  // A catalog read started before this commit can still carry the old instance settings.
  // Invalidate it even when the post-save state poll coalesces behind another long poll.
  S.catalogRequest++;
  if (ST.catalog) store.set({ catalog: { ...ST.catalog, providerInstances: list } });
  void fetchCatalog(false);
  return list;
}

export async function saveSeats(nextSeats: SeatConfig[]): Promise<void> {
  if (!ST.currentRoom) return;
  const roomId = ST.currentRoom.room_id;
  optimisticRoomPatch(roomId, { seat_configs: nextSeats });
  try {
    await dispatch({ action: 'update_seats', room_id: roomId, seat_configs: nextSeats });
  } catch (err: any) {
    if (ST.currentRoom?.room_id === roomId) handleActionError(err);
  }
}

export async function sendPrompt(
  rawText: string,
  opts?: { expectedRoomId?: string; attachmentIds?: string[]; restoreDraftOnError?: boolean },
): Promise<boolean> {
  if (!ST.currentRoom || S.dispatching) return false;
  const roomId = ST.currentRoom.room_id;
  if (opts?.expectedRoomId && opts.expectedRoomId !== roomId) return false;
  if (S.desiredRoomId && S.desiredRoomId !== roomId) return false;
  const text = rawText.trim();
  if (!text) return false;
  const selected = opts?.attachmentIds || [];
  const original = D.elComposerTa.value;

  S.dispatching = true;
  S.scrollCtrl?.setFollowing(true);
  clearStatusError();
  H.closeSlashPopup();
  const isMeta = /^\/(?:stop)\b/i.test(text);
  const pendingEl = isMeta ? null : H.addPendingUserBubble(text);
  // Rotate identity even with no selected files. An upload still in flight belongs to the old draft.
  const draft = opts?.restoreDraftOnError ? startDraft(roomId) : undefined;
  if (draft) {
    D.elComposerTa.value = '';
    if (selected.length) H.updateAttachmentBar();
    H.updateRoutePreview();
  }
  if (S.showConfigPanel) {
    S.showConfigPanel = false;
    H.updateHeader();
    H.updateProviderPanel();
  }
  S.lastActionKey = '';
  H.updateComposerActions();
  H.syncAutopilotPauseCards();
  jumpToBottom();
  let ok = false;
  try {
    await dispatch({
      action: 'send',
      room_id: roomId,
      prompt: text,
      ...(!isMeta && { expected_auto_mode: ST.currentRoom.auto_mode,
        expected_auto_max_rounds: ST.currentRoom.auto_max_rounds }),
      ...(!isMeta && ST.currentRoom.auto_mode === 'group' && { expected_serial_writers: Boolean(ST.currentRoom.serial_writers) }),
      ...(selected.length ? { attachment_ids: selected } : {}),
    });
    ok = true;
  } catch (err: any) {
    if (draft && draft.revision === 0 && S.drafts.get(roomId) === draft) {
      draft.text = original;
      const visible = ST.currentRoom?.room_id === roomId;
      for (const id of selected) {
        if (!visible || ST.roomAttachments.some(a => a.attachment_id === id)) draft.attachments.add(id);
      }
      if (visible) {
        D.elComposerTa.value = original;
        H.updateAttachmentBar();
        H.updateRoutePreview();
      }
    }
    reportDraftError(roomId, err);
  } finally {
    if (pendingEl && pendingEl.isConnected) H.removePendingUserBubble(pendingEl);
    updateEmptyState();
    S.dispatching = false;
    S.lastActionKey = '';
    H.updateComposerActions();
    H.syncAutopilotPauseCards();
    schedulePoll();
  }
  return ok;
}

export async function handleSend(): Promise<void> {
  if (!ST.currentRoom || S.dispatching) return;
  const roomId = ST.currentRoom.room_id;
  const selected = ST.roomAttachments.map(a => a.attachment_id).filter(id => roomDraft(roomId).attachments.has(id));
  const text = D.elComposerTa.value.trim();
  if (!text) return;
  const activeSlash = detectActiveSlash(text);
  if (activeSlash) {
    const cmds = H.getSlashCatalog();
    const matchedCmd = cmds.find(c => c.name === activeSlash.cmd + ' ' + activeSlash.sub) ||
      cmds.find(c => c.name === activeSlash.cmd);
    if (matchedCmd) {
      const blockedMsg = H.getSlashBlockedMessage(matchedCmd, 'submit');
      if (blockedMsg) {
        H.closeSlashPopup();
        setStatusError(blockedMsg, 'action');
        showToast(blockedMsg);
        return;
      }
    }
  }
  await sendPrompt(text, { expectedRoomId: roomId, attachmentIds: selected, restoreDraftOnError: true });
}

export async function handleDiscuss(): Promise<void> {
  if (!ST.currentRoom || S.dispatching) return;
  const roomId = ST.currentRoom.room_id;
  if (S.desiredRoomId && S.desiredRoomId !== roomId) return;
  S.dispatching = true;
  S.scrollCtrl?.setFollowing(true);
  clearStatusError();
  H.updateComposerActions();
  try {
    await dispatch({
      action: 'discuss',
      room_id: roomId,
    });
    if (ST.currentRoom?.room_id === roomId) jumpToBottom();
  } catch (err: any) {
    reportDraftError(roomId, err);
  } finally {
    S.dispatching = false;
    H.updateComposerActions();
    schedulePoll();
  }
}

