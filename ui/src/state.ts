import { App } from './mcp_app_bridge';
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

export const app = new App({ name: 'Concile', version: CONCILE_VERSION }, {});

export const S = {
  urlForcedLocale: readUrlLocale() as Locale | null,
  localeSyncedFromDb: false,
  transportMode: 'mcp' as 'mcp' | 'http',
  httpAuthRequired: false,
  httpAuthError: '',
  sessionProof: '',

  currentRoom: null as Room | null,
  allRooms: [] as Room[],
  allEvents: [] as ConcileEvent[],
  latestRuns: [] as ConcileRun[],
  activeRun: null as ConcileRun | null,
  activeRuns: [] as ConcileRun[],
  roomGoals: [] as GoalSummary[],
  editingSeatHandle: null as string | null,
  seatSessions: [] as SeatSessionRecord[],
  effectiveSeatPolicies: {} as Record<string, EffectiveSeatPolicy>,
  pendingInteractions: [] as PendingInteraction[],
  workspaceRecoveryInteractions: [] as PendingInteraction[],
  roomAttachments: [] as AttachmentRecord[],
  draftAttachments: new Map<string, Set<string>>(),
  roomWorkflows: [] as WorkflowRecord[],
  roomWorktrees: [] as WorktreeRecord[],
  worktreePatchPreview: null as WorktreePatchPreview | null,
  lastCatalogScopeKey: '',
  lastCatalogRevision: '',
  lastRenderedRoomId: '',
  lastRenderedLayout: 'stream' as 'stream' | 'split',
  lastEventSeq: 0,

  catalog: null as Catalog | null,
  sidebarOpen: true,
  showConfigPanel: true,
  customWsEditing: false,
  customWsDraft: '',
  statusError: '',
  statusErrorSource: '' as '' | 'poll' | 'action',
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
  toastTimer: null as number | null,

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
  lastAlertKey: '',
  lastBannerKey: '',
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
  closeRoomMenu: () => void;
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
  const busy = new Set<string>();
  for (const r of S.activeRuns) {
    if (r.status !== 'running') continue;
    for (const [h, st] of Object.entries(r.seat_states || {})) {
      if (st.status === 'running' || st.status === 'streaming' || st.status === 'queued') {
        busy.add(h);
      }
    }
  }
  return busy;
}

export function canAttachComposerQueuedNote(handles: string[]): boolean {
  if (!handles.length) return false;
  for (const r of S.activeRuns) {
    if (r.status !== 'running') continue;
    const states = r.seat_states || {};
    if (handles.every((h) => states[h]?.status === 'queued' && states[h]?.queued_note_mode === 'both')) {
      return true;
    }
  }
  return false;
}


export function updateEmptyStateFlag(hasPending = S.pendingUserBubbles.length > 0): void {
  const showEmpty = S.allEvents.length === 0 && !hasPending && !S.activeRuns.some((r) => r.status === 'running');
  const display = showEmpty ? 'block' : 'none';
  if (D.elEmptyZone.style.display !== display) D.elEmptyZone.style.display = display;
}

export function updateEmptyState(): void {
  updateEmptyStateFlag();
}


export function hasRunningRun(): boolean {
  return S.activeRuns.some((r) => r.status === 'running');
}

export function pruneStoppingRoom(roomId: string): void {
  const ids = S.stoppingRooms.get(roomId);
  if (!ids) return;
  const running = S.activeRuns.filter((r) => r.status === 'running');
  if (!running.length || (ids.size > 0 && running.some((r) => !ids.has(r.run_id)))) {
    S.stoppingRooms.delete(roomId);
  }
}

export function useLongPoll(): boolean {
  return S.transportMode === 'http' && S.serverSupportsVersion && !document.hidden;
}

