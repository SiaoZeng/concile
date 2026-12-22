import { App } from './mcp_app_bridge';
import { Store } from './store';
import { readUrlLocale, type Locale } from './i18n';
import type { ScrollController } from './scroll';
import type {
  AttachmentRecord,
  Catalog,
  ConcileEvent,
  ConcileRun,
  EffectiveSeatPolicy,
  GoalSummary,
  LiveCardRefs,
  PendingInteraction,
  Room,
  RoomSummary,
  SeatConfig,
  SeatSessionRecord,
  SlashCommandSpec,
  WorkflowRecord,
  WorktreePatchPreview,
  WorktreeRecord,
} from './types';

declare const __CONCILE_VERSION__: string;

/** Injected by `build.mjs` from `concile/__init__.py`; `'dev'` when bundled ad hoc (tests). */
export const CONCILE_VERSION: string = typeof __CONCILE_VERSION__ === 'string' ? __CONCILE_VERSION__ : 'dev';

export const app = new App({ name: 'Concile', version: CONCILE_VERSION }, {
  availableDisplayModes: ['inline', 'fullscreen'],
});

export type StatusErrorSource = '' | 'poll' | 'action';

/**
 * Server-derived room state and the user-visible status: the store's domain (plan 5E, P2-13). Written only by
 * `store.set` (snapshot application, optimistic patches, dispatch results), read through `ST` and observed with
 * `store.subscribe(selector, …)` (banners, notifications). `S` keeps the imperative render
 * bookkeeping (timers, poll cursors, DOM caches, live cards) that no subscriber renders from.
 */
export interface AppState {
  currentRoom: Room | null;
  allRooms: RoomSummary[];
  latestRuns: ConcileRun[];
  activeRun: ConcileRun | null;
  activeRuns: ConcileRun[];
  roomGoals: GoalSummary[];
  seatSessions: SeatSessionRecord[];
  effectiveSeatPolicies: Record<string, EffectiveSeatPolicy>;
  pendingInteractions: PendingInteraction[];
  workspaceRecoveryInteractions: PendingInteraction[];
  roomAttachments: AttachmentRecord[];
  workTotal: number;
  workStamp: number;
  roomWorkflows: WorkflowRecord[];
  roomWorktrees: WorktreeRecord[];
  worktreePatchPreview: WorktreePatchPreview | null;
  catalog: Catalog | null;
  statusError: string;
  statusErrorSource: StatusErrorSource;
  httpAuthRequired: boolean;
  httpAuthError: string;
}

export const store = new Store<AppState>({
  currentRoom: null,
  allRooms: [],
  latestRuns: [],
  activeRun: null,
  activeRuns: [],
  roomGoals: [],
  seatSessions: [],
  effectiveSeatPolicies: {},
  pendingInteractions: [],
  workspaceRecoveryInteractions: [],
  roomAttachments: [],
  workTotal: 0,
  workStamp: 0,
  roomWorkflows: [],
  roomWorktrees: [],
  worktreePatchPreview: null,
  catalog: null,
  statusError: '',
  statusErrorSource: '',
  httpAuthRequired: false,
  httpAuthError: '',
});

/** Read-only view of the store state (stable object; assignments are type errors, write with `store.set`). */
export const ST: Readonly<AppState> = store.state;

/** Shows `message` in the alert banner (the banner subscribes to `selectAlert`). */
export function setStatusError(message: string, source: 'poll' | 'action'): void {
  store.set({ statusError: message, statusErrorSource: source });
}

/** Clears the alert; with `source`, only an alert raised by that source (a poll success keeps an action error). */
export function clearStatusError(source?: 'poll' | 'action'): void {
  if (!ST.statusError && !ST.statusErrorSource) return;
  if (source && ST.statusErrorSource !== source) return;
  if (ST.currentRoom && ST.statusErrorSource === 'action') roomDraft(ST.currentRoom.room_id).error = '';
  store.set({ statusError: '', statusErrorSource: '' });
}

/** In-memory only. Every edit, including clearing the field or re-selecting a file, supersedes an in-flight draft. */
interface RoomDraft {
  text: string;
  attachments: Set<string>;
  revision: number;
  error: string;
}

export function startDraft(roomId: string): RoomDraft {
  const draft = { text: '', attachments: new Set<string>(), revision: 0, error: '' };
  S.drafts.set(roomId, draft);
  return draft;
}

export function roomDraft(roomId: string): RoomDraft {
  return S.drafts.get(roomId) ?? startDraft(roomId);
}

/** Textarea input and programmatic edits (mentions, slash palette and rescued inline notes) share one revision. */
export function editDraft(text: string, roomId = ST.currentRoom?.room_id): void {
  if (!roomId) return;
  const draft = roomDraft(roomId);
  draft.text = text;
  draft.revision++;
  if (ST.currentRoom?.room_id === roomId && D.elComposerTa.value !== text) D.elComposerTa.value = text;
}

export function reportDraftError(roomId: string, err: unknown): void {
  const draft = S.drafts.get(roomId);
  if (!draft) return; // Room was deleted while awaiting the reply.
  draft.error = err instanceof Error ? err.message : String(err);
  if (ST.currentRoom?.room_id === roomId) setStatusError(draft.error, 'action');
}

// ------------------------------------------------------------------ selectors (pure over the store state)

export const selectRunningRuns = (s: Readonly<AppState>): ConcileRun[] => s.activeRuns.filter((r) => r.status === 'running');

export function selectBusySeats(s: Readonly<AppState>): Set<string> {
  const busy = new Set<string>();
  for (const r of selectRunningRuns(s)) {
    for (const [h, st] of Object.entries(r.seat_states || {})) {
      if (st.status === 'running' || st.status === 'streaming' || st.status === 'queued') busy.add(h);
    }
  }
  return busy;
}

/** Alert banner input: auth state and the status error. */
export const selectAlert = (s: Readonly<AppState>): unknown[] => [s.httpAuthRequired, s.httpAuthError, s.statusError];

/** Interactive banner input: every slice the banner body renders (identity tuple; content memo inside). */
export const selectBannerInputs = (s: Readonly<AppState>): unknown[] => [
  s.httpAuthRequired, s.currentRoom, s.latestRuns, s.activeRuns, s.pendingInteractions,
  s.workspaceRecoveryInteractions, s.roomWorkflows, s.roomWorktrees, s.worktreePatchPreview,
];

/** Interactions of the current room that wait for the user (approval, user input, handover confirmation). */
export function selectWaitingInteractions(s: Readonly<AppState>): PendingInteraction[] {
  return s.pendingInteractions.filter((it) => it.status === 'pending'
    && (it.kind === 'approval' || it.kind === 'user_input' || it.kind === 'handover_confirm'));
}

export const S = {
  urlForcedLocale: readUrlLocale() as Locale | null,
  localeSyncedFromDb: false,
  transportMode: 'mcp' as 'mcp' | 'http',
  sessionProof: '',

  allEvents: [] as ConcileEvent[],
  editingSeatHandle: null as string | null,
  drafts: new Map<string, RoomDraft>(),
  roomEpoch: 0,
  lastCatalogScopeKey: '',
  lastCatalogRevision: '',
  lastRenderedRoomId: '',
  lastRenderedLayout: 'stream' as 'stream' | 'split',
  lastEventSeq: 0,

  // The project sidebar leaves too little room for the transcript in a narrow host panel.
  sidebarOpen: globalThis.innerWidth >= 1000,
  showConfigPanel: false,
  customWsEditing: false,
  customWsDraft: '',
  dispatching: false,
  pollTimer: null as number | null,

  stateVersion: '',
  serverSupportsVersion: false,
  roomsHash: '',
  runsHash: '',
  desiredRoomId: '',
  stateReqSeq: 0,
  activePollSeq: null as number | null,
  pollAbort: null as AbortController | null,
  catalogRetryTimer: null as number | null,
  stoppingRooms: new Map<string, Set<string>>(),
  stoppingSeats: new Set<string>(),
  pendingUserBubbles: [] as Array<{ text: string; el: HTMLElement }>,

  collapsedProjects: new Set<string>(),
  archiveExpanded: false,
  renamingRoomId: null as string | null,
  openMenuRoomId: null as string | null,
  openMenuSub: null as 'copy' | 'split' | null,

  slashMatches: [] as SlashCommandSpec[],
  slashSelectedIndex: 0,
  slashPopupOpen: false,

  scrollCtrl: null as ScrollController | null,
  shellMounted: false,

  renderedEventSeqs: new Set<number>(),
  splitGridsByRound: new Map<string, HTMLDivElement>(),
  lastSplitRoundId: '',
  liveCards: new Map<string, LiveCardRefs>(),

  lastSidebarKey: '',
  lastHeaderKey: '',
  lastProviderKey: '',
  lastMentionKey: '',
  lastAttachmentKey: '',
  lastActionKey: '',
  lastRoutePreviewText: '',

  catalogRequest: 0,
  pendingDispatchIds: new Map<string, string>(),
};

export const D = {
  elContextMenu: null as HTMLDivElement | null,
  elToast: null as HTMLDivElement | null,
  elSlashPopup: null as unknown as HTMLDivElement,
  elSidebar: null as unknown as HTMLElement,
  elBrand: null as unknown as HTMLSpanElement,
  elVersion: null as unknown as HTMLSpanElement,
  elNewChatBtn: null as unknown as HTMLButtonElement,
  elSearchBtn: null as unknown as HTMLButtonElement,
  elImportBtn: null as unknown as HTMLButtonElement,
  /** Polite live region for notices (turn ended, input waiting) and status changes; visually hidden. */
  elLiveRegion: null as HTMLDivElement | null,
  elRoomList: null as unknown as HTMLDivElement,
  elHeader: null as unknown as HTMLElement,
  elProviderSlot: null as unknown as HTMLDivElement,
  elBannerSlot: null as unknown as HTMLDivElement,
  elAlertSlot: null as unknown as HTMLDivElement,
  elInteractiveBannerSlot: null as unknown as HTMLDivElement,
  elCanvas: null as unknown as HTMLDivElement,
  elCanvasContent: null as unknown as HTMLDivElement,
  elEmptyZone: null as unknown as HTMLDivElement,
  elHistoryZone: null as unknown as HTMLDivElement,
  elLiveZone: null as unknown as HTMLDivElement,
  elJumpBtn: null as unknown as HTMLButtonElement,
  elRunMode: null as unknown as HTMLDivElement,
  elMentionBar: null as unknown as HTMLDivElement,
  elAttachmentBar: null as unknown as HTMLDivElement,
  elAttachInput: null as unknown as HTMLInputElement,
  elRoutePreview: null as unknown as HTMLSpanElement,
  elComposerTa: null as unknown as HTMLTextAreaElement,
  elComposerActions: null as unknown as HTMLDivElement,
};

export interface UiHooks {
  mountShell: () => void;
  updateShellLocale: () => void;
  rerenderAllForLocale: () => void;
  closeRoomMenu: (restoreFocus?: boolean) => void;
  updateSidebar: () => void;
  updateHeader: () => void;
  updateProviderPanel: () => void;
  updateBanners: () => void;
  getSlashCatalog: () => SlashCommandSpec[];
  getSlashBlockedMessage: (entry: SlashCommandSpec, mode?: 'insert' | 'submit') => string | null;
  closeSlashPopup: () => void;
  applySlashChoice: (entry: SlashCommandSpec) => void;
  updateSlashSelection: (prevIdx: number) => void;
  updateSlashPopup: (forceOpen?: boolean) => void;
  handleAttachmentFileSelected: (file: File) => Promise<void>;
  updateAttachmentBar: () => void;
  updateRoutePreview: () => void;
  updateMentionBar: () => void;
  updateComposerActions: () => void;
  appendCommittedEvents: (newEvents: ConcileEvent[], room: Room) => void;
  syncAutopilotPauseCards: () => void;
  resetHistoryDOM: () => void;
  addPendingUserBubble: (text: string) => HTMLElement;
  removePendingUserBubble: (el: HTMLElement) => void;
  relayoutHistory: (room: Room) => void;
  reconcileLiveZone: (room: Room) => void;
  createConversationInProject: (workspacePath: string, layout?: 'stream' | 'split') => Promise<void>;
  copyRoomItem: (
    roomId: string,
    copyMode: 'markdown' | 'last_round' | 'room_id' | 'workspace',
    label: string,
  ) => Promise<void>;
  optimisticRoomPatch: (roomId: string, patch: Partial<Room>) => void;
  handleActionError: (err: any) => void;
  setRoomFlags: (roomId: string, flags: { pinned?: boolean; unread?: boolean; archived?: boolean }) => Promise<any>;
  setRoomLayout: (roomId: string, layout: 'stream' | 'split') => Promise<any>;
  requestStop: (roomId: string) => Promise<any>;
  markSwitchingRoom: (roomId: string) => void;
  switchRoom: (roomId: string) => void;
  fetchCatalog: (forceRefresh?: boolean, roomIdOverride?: string) => Promise<void>;
  fetchState: (roomId?: string, fullReload?: boolean) => Promise<void>;
  dispatch: (args: Record<string, any>) => Promise<any>;
  saveSeats: (nextSeats: SeatConfig[]) => Promise<void>;
  sendPrompt: (
    text: string,
    opts?: { expectedRoomId?: string; attachmentIds?: string[]; restoreDraftOnError?: boolean },
  ) => Promise<boolean>;
  handleSend: () => Promise<void>;
  handleDiscuss: () => Promise<void>;
}

export const H = {} as UiHooks;

export function registerUiHooks(hooks: UiHooks): void {
  Object.assign(H, hooks);
}

// A room selection or search result always targets the conversation, even from settings.
export function revealConversation(): void {
  const closeNav = globalThis.innerWidth < 1000 && S.sidebarOpen;
  if (!closeNav && !S.showConfigPanel) return;
  if (closeNav) {
    S.sidebarOpen = false;
    H.updateSidebar();
  }
  S.showConfigPanel = false;
  H.updateHeader();
  H.updateProviderPanel();
}

export function updateJumpButton(): void {
  S.scrollCtrl?.updateJumpButton();
}

export function scrollToEndIfFollowing(): void {
  S.scrollCtrl?.scheduleScrollToEnd();
}

export function jumpToBottom(): void {
  S.scrollCtrl?.jumpToBottom();
}


export function getBusySeats(): Set<string> {
  return selectBusySeats(ST);
}

export function composerQueuedNoteRun(handles: string[]): ConcileRun | undefined {
  if (!handles.length) return;
  return ST.activeRuns.find(r => r.status === 'running' && handles.every(h => {
    const state = r.seat_states?.[h];
    return state?.status === 'queued' && state.queued_note_mode === 'both';
  }));
}

export function updateEmptyStateFlag(hasPending = S.pendingUserBubbles.length > 0): void {
  const showEmpty = S.allEvents.length === 0 && !hasPending && !ST.activeRuns.some((r) => r.status === 'running');
  const display = showEmpty ? 'block' : 'none';
  if (D.elEmptyZone.style.display !== display) D.elEmptyZone.style.display = display;
}

export function updateEmptyState(): void {
  updateEmptyStateFlag();
}


export function hasRunningRun(): boolean {
  return selectRunningRuns(ST).length > 0;
}

export function pruneStoppingRoom(roomId: string): void {
  const ids = S.stoppingRooms.get(roomId);
  if (!ids) return;
  const running = ST.activeRuns.filter((r) => r.status === 'running');
  if (!running.length || (ids.size > 0 && running.some((r) => !ids.has(r.run_id)))) {
    S.stoppingRooms.delete(roomId);
  }
}

export function useLongPoll(): boolean {
  return S.transportMode === 'http' && S.serverSupportsVersion && !document.hidden;
}

