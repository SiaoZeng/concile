/**
 * Concile Full-Page Multi-Provider Chat UI (v0.3)
 *
 * Rendering architecture derived directly from Pi CLI (`pi-tui` / `oh-my-pi`):
 * 1. Permanent mounted shell — `.canvas`, `.history-zone`, `.live-zone`, and composer
 *    are mounted ONCE and NEVER wiped on poll ticks.
 * 2. Two-Zone Transcript (`NativeScrollbackLiveRegion` pattern):
 *    - `.history-zone`: APPEND-ONLY immutable committed message nodes (never replaced!).
 *    - `.live-zone`: keyed in-place streaming cards with frozen-block Markdown caching.
 * 3. Explicit `followingEnd` state machine + `ResizeObserver` (`ScrollView` pattern):
 *    - When scrolled to bottom (`followingEnd = true`), content growth keeps view pinned to tail.
 *    - When user scrolls up (`wheel`, scrollbar drag, or scroll away from bottom),
 *      `followingEnd` becomes `false` and code NEVER touches `scrollTop` — the browser
 *      keeps the exact reading position natively with zero snap-to-top.
 * 4. Incremental cursor polling (`after_seq`) so idle/streaming ticks stay tiny and O(1).
 */
import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import {
  getLocale,
  LOCALE_OPTIONS,
  localizedAccessBadge,
  localizedAccessModeOption,
  localizedExecutionKind,
  localizedProviderLabel,
  localizedSeatStatus,
  normalizeLocale,
  readStoredLocale,
  readUrlLocale,
  setLocale,
  t,
  type Locale,
} from './i18n';
import { escapeHtml, renderMarkdownHtml, StreamingMarkdownView } from './markdown';
import { ScrollController } from './scroll';

type ProviderId = 'antigravity' | 'codex' | 'claude' | 'hermes' | 'opencode' | 'pi' | 'acp' | 'hermes_acp';

const ALL_PROVIDERS: readonly ProviderId[] = [
  'antigravity',
  'codex',
  'claude',
  'hermes',
  'opencode',
  'pi',
  'acp',
  'hermes_acp',
] as const;

interface SeatConfig {
  handle: string;
  label: string;
  provider: ProviderId;
  model: string;
  effort: string;
  access_mode: string;
  plan_mode?: boolean;
  profile: string;
  enabled: boolean;
}

interface Room {
  room_id: string;
  title: string;
  workspace_path: string;
  active_seats: string[];
  seat_configs: SeatConfig[];
  layout: 'stream' | 'split';
  default_access_mode: string;
  worktree_enabled?: boolean;
  primary_writer?: string;
  pinned?: boolean;
  unread?: boolean;
  archived?: boolean;
  has_running?: boolean;
  created_at?: number;
  updated_at: number;
}

interface ConcileEvent {
  seq: number;
  event_id: string;
  room_id: string;
  round_id: string;
  author_seat: string;
  kind: string;
  target_seats: string[];
  content: string;
  metadata: Record<string, any>;
  created_at: number;
}

interface SeatRunState {
  status: string;
  provider?: string;
  label?: string;
  model?: string;
  effort?: string;
  access_mode?: string;
  partial_text?: string;
  partial_thinking?: string;
  activity?: string;
  transport?: string;
  thread_id?: string;
  turn_id?: string;
  error?: string;
  duration_ms?: number;
}

interface ConcileRun {
  run_id: string;
  room_id: string;
  round_id: string;
  mode: string;
  status: string;
  prompt_preview: string;
  seat_states: Record<string, SeatRunState>;
  dissent?: { detected?: boolean; notes?: string[] };
  created_at: number;
}

interface EffectiveSeatPolicy {
  configured_access_mode: string;
  effective_access_mode: string;
  enforceable: boolean;
  blocked: boolean;
  enforcement?: string;
  blocks_file_writes?: boolean;
  blocks_shell?: boolean;
  blocks_mcp_mutations?: boolean;
  reason?: string;
}

interface PendingInteraction {
  interaction_id: string;
  room_id: string;
  goal_id: string;
  seat_handle: string;
  kind: string;
  status: string;
  payload: Record<string, any>;
  scope: Record<string, any>;
}

interface AttachmentRecord {
  attachment_id: string;
  room_id: string;
  seat_handle?: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  sha256?: string;
  blob_name?: string;
  storage_path?: string;
  preview?: string;
  created_at?: number;
  deduplicated?: boolean;
}

interface ScheduleRecord {
  schedule_id: string;
  room_id: string;
  seat_handle: string;
  kind: string;
  expr: string;
  prompt: string;
  budget?: Record<string, any>;
  execution_owner?: string;
  missed_policy?: string;
  status: string;
  next_run_at?: number | null;
  last_run_id?: string;
  created_at?: number;
}

interface WorkflowStepRecord {
  name?: string;
  title?: string;
  status?: string;
  seat?: string;
  seat_handle?: string;
  [k: string]: any;
}

interface WorkflowRecord {
  workflow_id: string;
  driver_run_id?: string;
  room_id: string;
  kind: string;
  objective: string;
  acceptance_criteria?: string;
  status: string;
  current_step_index: number;
  steps: WorkflowStepRecord[];
  artifacts?: Record<string, any>;
  verifier_seat?: string;
  verifier_budget?: Record<string, any>;
  verifier_result?: {
    verdict?: string;
    summary?: string;
    passed?: boolean;
    [k: string]: any;
  };
  builder_seat?: string;
  revision?: number;
  created_at?: number;
  updated_at?: number;
}

interface WorktreeRecord {
  room_id: string;
  seat_handle: string;
  git_root?: string;
  worktree_path?: string;
  base_commit?: string;
  current_head?: string;
  branch?: string;
  diff_stat?: string;
  changed_files: string[];
  diff_text?: string;
  patch_sha256?: string;
  clean: boolean;
  test_status?: Record<string, any>;
  created_at?: number;
  updated_at?: number;
}

interface WorktreePatchPreview {
  room_id: string;
  seat_handle: string;
  base_commit?: string;
  patch_sha256?: string;
  can_apply?: boolean;
  diff_stat?: string;
  diff_text?: string;
  changed_files?: string[];
}

interface Snapshot {
  incremental?: boolean;
  after_seq?: number;
  room: Room;
  rooms: Room[];
  events: ConcileEvent[];
  runs: ConcileRun[];
  active_run: ConcileRun | null;
  active_runs?: ConcileRun[];
  effective_seat_policies?: Record<string, EffectiveSeatPolicy>;
  pending_interactions?: PendingInteraction[];
  attachments?: AttachmentRecord[];
  schedules?: ScheduleRecord[];
  workflows?: WorkflowRecord[];
  worktrees?: WorktreeRecord[];
}

interface ModelEntry {
  id: string;
  displayName: string;
  defaultEffort: string;
  efforts: string[];
  profile?: string;
}

interface ProviderCatalog {
  label: string;
  available: boolean;
  models: ModelEntry[];
  profiles?: string[];
  accessModes: { id: string; label: string; blocked?: boolean }[];
}

interface SeatCapabilityEntry {
  execution_kind: string;
  available: boolean;
  reason?: string;
  min_version?: string;
}

interface SlashCommandSpec {
  name: string;
  usage: string;
  description: string;
  badges: string[];
  insert: string;
  family?: string;
  origin?: string;
  execution_kind?: 'native' | 'concile' | 'prompt_template' | 'native_ui_only' | string;
  execution_kind_label?: string;
  is_control?: boolean;
  requires_single_seat?: boolean;
  required_access?: string;
  provider_modes?: Record<string, string>;
  seat_capabilities?: Record<string, SeatCapabilityEntry>;
  available?: boolean;
  unavailable_reason?: string;
  native_ui_hint?: string;
  mixed_or_unavailable?: boolean;
  collision?: boolean;
  shadowed_builtin?: string;
  path?: string;
}

type SlashCommandEntry = SlashCommandSpec;

interface Catalog {
  providers: Partial<Record<ProviderId, ProviderCatalog>>;
  workspaces: string[];
  slashCommands?: SlashCommandSpec[];
}

const urlForcedLocale: Locale | null = readUrlLocale();
let localeSyncedFromDb = false;

interface LiveCardRefs {
  card: HTMLDivElement;
  statusPill: HTMLSpanElement;
  seatStopBtn: HTMLButtonElement;
  activityEl: HTMLDivElement;
  thinkingDetails: HTMLDetailsElement;
  thinkingBody: HTMLDivElement;
  mdView: StreamingMarkdownView;
  errorEl: HTMLDivElement;
  placeholderEl: HTMLDivElement;
  steerRow: HTMLDivElement | null;
  runId: string;
  lastTurnId: string;
  lastThinking: string;
  lastText: string;
  lastError: string;
  lastStatus: string;
  lastActivity: string;
  thinkingDirty: boolean;
}

const app = new App({ name: 'Concile', version: '0.4.1' }, {});
let transportMode: 'mcp' | 'http' = 'mcp';
let httpAuthRequired = false;
let httpAuthError = '';
let sessionProof = '';

function extractAndStripUrlCapability(): string {
  try {
    const rawHash = (window.location.hash || '').replace(/^#/, '');
    if (!rawHash) return '';
    const params = new URLSearchParams(rawHash);
    const cap = (params.get('cap') || '').trim();
    if (cap) {
      // Immediately scrub the one-time capability from the URL fragment before any network call.
      window.history.replaceState(null, '', window.location.pathname + window.location.search);
    }
    return cap;
  } catch {
    return '';
  }
}

async function exchangeHttpCapability(cap: string): Promise<boolean> {
  try {
    const resp = await fetch('/api/session/exchange', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ capability: cap }),
      cache: 'no-store',
      credentials: 'same-origin',
    });
    if (!resp.ok) return false;
    const exchanged = await resp.json();
    if (typeof exchanged.session_proof !== 'string' || !exchanged.session_proof) return false;
    sessionProof = exchanged.session_proof;
    try { sessionStorage.setItem('concile.webProof', sessionProof); } catch { /* available in memory until reload */ }
    return true;
  } catch {
    return false;
  }
}

async function callServerTool(name: string, args: Record<string, any>, signal?: AbortSignal): Promise<any> {
  if (transportMode === 'http') {
    const resp = await fetch('/api/tool', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Concile-Proof': sessionProof },
      body: JSON.stringify({ name, arguments: args }),
      cache: 'no-store',
      credentials: 'same-origin',
      signal,
    });
    let data: any = null;
    try {
      data = await resp.json();
    } catch {
      data = null;
    }
    if (resp.status === 401) {
      httpAuthRequired = true;
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
      updateBanners();
      const err: any = new Error(String(data?.error || t('auth.requiredTitle')));
      err.status = 401;
      throw err;
    }
    if (!resp.ok || data?.isError) {
      const msg = data?.structuredContent?.error || data?.error || `HTTP ${resp.status}`;
      throw Object.assign(new Error(String(msg)), {
        serverReplied: true, requestStatus: data?.structuredContent?.request_status,
      });
    }
    if (data === null) throw new TypeError(t('error.loadFailed'));
    httpAuthRequired = false;
    httpAuthError = '';
    return data;
  }
  return app.callServerTool({ name, arguments: args });
}

// ---- Application State ----
let currentRoom: Room | null = null;
let allRooms: Room[] = [];
let allEvents: ConcileEvent[] = [];
let latestRuns: ConcileRun[] = [];
let activeRun: ConcileRun | null = null;
let activeRuns: ConcileRun[] = [];
let effectiveSeatPolicies: Record<string, EffectiveSeatPolicy> = {};
let pendingInteractions: PendingInteraction[] = [];
let roomAttachments: AttachmentRecord[] = [];
const draftAttachments = new Map<string, Set<string>>();
let roomWorkflows: WorkflowRecord[] = [];
let roomWorktrees: WorktreeRecord[] = [];
let worktreePatchPreview: WorktreePatchPreview | null = null;
let lastCatalogScopeKey = '';
let lastRenderedRoomId = '';
let lastRenderedLayout: 'stream' | 'split' = 'stream';
let lastEventSeq = 0;

let catalog: Catalog | null = null;
let sidebarOpen = true;
let showConfigPanel = true;
let customWsEditing = false;
let customWsDraft = '';
let statusError = '';
let statusErrorSource: '' | 'poll' | 'action' = '';
let dispatching = false;
let pollTimer: number | null = null;

// ---- Adaptive polling / request sequencing ----
// `stateVersion` is only ever sent back when the server advertised it (new server), so an older
// server process serving this bundle keeps working with plain incremental polls.
let stateVersion = '';
let serverSupportsVersion = false;
let roomsHash = '';
let runsHash = '';
let desiredRoomId = '';
let stateReqSeq = 0;
let activePollSeq: number | null = null;
let pollAbort: AbortController | null = null;
let catalogRetryTimer: number | null = null;
let stopRequestedAt = 0;
const stoppingRooms = new Set<string>();
const stoppingSeats = new Set<string>();
const pendingUserBubbles: Array<{ text: string; el: HTMLElement }> = [];

// ---- Projects Sidebar & 8-Item Context Menu State ----
const collapsedProjects = new Set<string>();
let archiveExpanded = false;
let renamingRoomId: string | null = null;
let openMenuRoomId: string | null = null;
let openMenuSub: 'copy' | 'split' | null = null;
let elContextMenu: HTMLDivElement | null = null;
let elToast: HTMLDivElement | null = null;
let toastTimer: number | null = null;

// ---- Slash Command Autocomplete State ----
let elSlashPopup!: HTMLDivElement;
let slashMatches: SlashCommandEntry[] = [];
let slashSelectedIndex = 0;
let slashPopupOpen = false;

// ---- Pi ScrollView `follow: "end"` state machine (rAF-coalesced controller) ----
let scrollCtrl: ScrollController | null = null;

// ---- Permanently mounted DOM references ----
let shellMounted = false;
let elSidebar!: HTMLElement;
let elBrand!: HTMLSpanElement;
let elNewChatBtn!: HTMLButtonElement;
let elRoomList!: HTMLDivElement;
let elHeader!: HTMLElement;
let elProviderSlot!: HTMLDivElement;
let elBannerSlot!: HTMLDivElement;
let elCanvas!: HTMLDivElement;
let elCanvasContent!: HTMLDivElement;
let elEmptyZone!: HTMLDivElement;
let elHistoryZone!: HTMLDivElement;
let elLiveZone!: HTMLDivElement;
let elJumpBtn!: HTMLButtonElement;
let elMentionBar!: HTMLDivElement;
let elAttachmentBar!: HTMLDivElement;
let elAttachInput!: HTMLInputElement;
let elRoutePreview!: HTMLSpanElement;
let elComposerTa!: HTMLTextAreaElement;
let elComposerActions!: HTMLDivElement;

// Append-only history tracking & keyed live cards
const renderedEventSeqs = new Set<number>();
const splitGridsByRound = new Map<string, HTMLDivElement>();
const liveCards = new Map<string, LiveCardRefs>();

// Track last fingerprints for structural panels so we never churn header/sidebar/provider-bar
let lastSidebarKey = '';
let lastHeaderKey = '';
let lastProviderKey = '';
let lastBannerKey = '';
let lastMentionKey = '';
let lastAttachmentKey = '';
let lastActionKey = '';

// ---- Helpers ----
function formatTime(ts: number): string {
  if (!ts) return '';
  try {
    return new Date(ts * 1000).toLocaleTimeString(getLocale(), { hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

function formatRelativeAge(ts: number): string {
  if (!ts) return '';
  const diffSec = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diffSec < 60) return t('time.now');
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return t('time.min', { n: mins });
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return t('time.hour', { n: hrs });
  const days = Math.floor(hrs / 24);
  if (days < 30) return t('time.day', { n: days });
  return t('time.month', { n: Math.floor(days / 30) });
}

function showToast(message: string): void {
  if (!elToast) {
    elToast = document.createElement('div');
    elToast.className = 'concile-toast';
    document.body.appendChild(elToast);
  }
  elToast.textContent = message;
  elToast.classList.add('visible');
  if (toastTimer !== null) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    elToast?.classList.remove('visible');
  }, 2000);
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback for restricted iframe contexts
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

function closeRoomMenu(): void {
  if (elContextMenu) {
    elContextMenu.remove();
    elContextMenu = null;
  }
  if (openMenuRoomId !== null) {
    openMenuRoomId = null;
    openMenuSub = null;
    lastSidebarKey = '';
    updateSidebar();
  }
}

function shortModelTag(cfg: SeatConfig): string {
  const m = (cfg.model || cfg.profile || cfg.provider || '').trim();
  if (!m) return cfg.provider;
  const parts = m.split(/[-_/]/).filter(Boolean);
  return parts.length >= 2 ? parts.slice(-1)[0] : m;
}

function formatBytes(bytes: number): string {
  const n = Math.max(0, Number(bytes) || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function providerClass(provider?: string, handle?: string): string {
  const p = (provider || handle || '').toLowerCase();
  if (p === 'claude' || p.includes('claude')) return 'prov-claude';
  if (p.includes('antigravity') || p.includes('gemini')) return 'prov-antigravity';
  if (p.includes('codex') || p.includes('gpt')) return 'prov-codex';
  if (p === 'opencode' || p.includes('opencode')) return 'prov-opencode';
  if (p === 'pi' || p.startsWith('pi-') || p.startsWith('pi_')) return 'prov-pi';
  if (p === 'hermes_acp') return 'prov-hermes_acp';
  if (p === 'acp' || p.startsWith('acp-') || p.startsWith('acp_')) return 'prov-acp';
  return 'prov-hermes';
}

function providerBadgeMeta(provider?: string): { icon: string; short: string; cls: string } {
  const p = (provider || '').toLowerCase();
  if (p === 'antigravity') return { icon: '✦', short: 'AGY', cls: 'prov-antigravity' };
  if (p === 'codex') return { icon: '◈', short: 'Codex', cls: 'prov-codex' };
  if (p === 'claude') return { icon: '✳', short: 'Claude', cls: 'prov-claude' };
  if (p === 'opencode') return { icon: '⌘', short: 'OpenCode', cls: 'prov-opencode' };
  if (p === 'pi') return { icon: 'π', short: 'Pi', cls: 'prov-pi' };
  if (p === 'hermes_acp') return { icon: '⚡⇄', short: 'Hermes ACP', cls: 'prov-hermes_acp' };
  if (p === 'acp') return { icon: '⇄', short: 'ACP', cls: 'prov-acp' };
  return { icon: '⚡', short: 'Hermes', cls: 'prov-hermes' };
}

function accessLabel(provider: string, mode: string): string {
  return localizedAccessBadge(provider, mode);
}

function resolvePreviewTargets(text: string, seats: SeatConfig[]): { targets: SeatConfig[]; isMention: boolean } {
  const enabled = seats.filter((s) => s.enabled);
  const matches = Array.from(text.matchAll(/(?<![A-Za-z0-9_])@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})/g)).map((m) =>
    m[1].toLowerCase(),
  );
  if (!matches.length) return { targets: enabled, isMention: false };
  const selected = new Map<string, SeatConfig>();
  const aliases: Record<string, string> = { agy: 'antigravity', gemini: 'antigravity', gpt: 'codex', chatgpt: 'codex', openai: 'codex' };
  for (const mention of matches) {
    const token = mention.replace(/\.+$/, '');
    if (['all', 'alle', 'everyone', '全部', '所有'].includes(token)) {
      enabled.forEach(seat => selected.set(seat.handle, seat));
      continue;
    }
    const exact = seats.find(seat => seat.handle.toLowerCase() === token);
    let hits = exact ? [exact] : seats.filter(seat => seat.provider === (aliases[token] || token));
    if (!hits.length) {
      hits = seats.filter(seat => {
        const fields = [seat.model, seat.label, seat.profile].join(' ').toLowerCase();
        return fields.split(/[^a-z0-9.]+/).includes(token) || (token.length >= 3 && fields.includes(token));
      });
    }
    const active = hits.filter(seat => seat.enabled);
    if (active.length !== 1) return { targets: [], isMention: true };
    selected.set(active[0].handle, active[0]);
  }
  return { targets: [...selected.values()], isMention: true };
}

// ---- Pi ScrollView Follow-End Control ----
function updateJumpButton(): void {
  scrollCtrl?.updateJumpButton();
}

function scrollToEndIfFollowing(): void {
  scrollCtrl?.scheduleScrollToEnd();
}

function jumpToBottom(): void {
  scrollCtrl?.jumpToBottom();
}

function updateShellLocale(): void {
  if (!shellMounted) return;
  elBrand.textContent = t('sidebar.projects');
  elNewChatBtn.title = t('sidebar.newChatTitle');
  elEmptyZone.innerHTML = `<h2>${escapeHtml(t('empty.title'))}</h2><p>${t('empty.bodyHtml')}</p>`;
  elJumpBtn.textContent = t('canvas.jumpBottom');
  elComposerTa.placeholder = t('composer.placeholder');
}

function rerenderAllForLocale(): void {
  updateShellLocale();
  closeRoomMenu();
  lastSidebarKey = '';
  lastHeaderKey = '';
  lastProviderKey = '';
  lastBannerKey = '';
  lastMentionKey = '';
  lastAttachmentKey = '';
  lastActionKey = '';
  if (currentRoom) {
    for (const refs of liveCards.values()) refs.card.remove();
    liveCards.clear();
    relayoutHistory(currentRoom);
    updateSidebar();
    updateHeader();
    updateProviderPanel();
    updateBanners();
    updateMentionBar();
    updateAttachmentBar();
    updateComposerActions();
    if (slashPopupOpen) updateSlashPopup(true);
  }
}

async function switchLocale(nextLoc: Locale): Promise<void> {
  if (getLocale() === nextLoc) return;
  setLocale(nextLoc, true);
  localeSyncedFromDb = true;
  rerenderAllForLocale();
  try {
    await dispatch({
      action: 'set_locale',
      locale: nextLoc,
      ...(currentRoom?.room_id ? { room_id: currentRoom.room_id } : {}),
    });
    void fetchCatalog(false);
  } catch {
    // Older server without `set_locale`: local UI switch still works cleanly.
  }
}

// ---- Permanent Shell Mount (runs ONCE) ----
function mountShell(): void {
  if (shellMounted) return;
  const root = document.getElementById('app');
  if (!root) return;
  root.innerHTML = '';

  // 1. Sidebar (Antigravity-style Projects tree + 8-item conversation menu)
  elSidebar = document.createElement('aside');
  elSidebar.className = 'sidebar';

  const sHead = document.createElement('div');
  sHead.className = 'sidebar-head';
  elBrand = document.createElement('span');
  elBrand.className = 'brand';
  elBrand.textContent = t('sidebar.projects');
  elNewChatBtn = document.createElement('button');
  elNewChatBtn.className = 'sidebar-plus-btn';
  elNewChatBtn.textContent = '+';
  elNewChatBtn.title = t('sidebar.newChatTitle');
  elNewChatBtn.onclick = () => {
    void createConversationInProject(currentRoom?.workspace_path || catalog?.workspaces?.[0] || '');
  };
  sHead.append(elBrand, elNewChatBtn);

  elRoomList = document.createElement('div');
  elRoomList.className = 'room-list';
  elSidebar.append(sHead, elRoomList);

  // Close floating 3-dot context menu on outside click or Escape
  document.addEventListener('click', (e) => {
    if (!elContextMenu) return;
    const t = e.target as HTMLElement | null;
    if (t && (elContextMenu.contains(t) || t.closest('.conv-menu-trigger'))) return;
    closeRoomMenu();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (elContextMenu) closeRoomMenu();
      if (renamingRoomId) {
        renamingRoomId = null;
        lastSidebarKey = '';
        updateSidebar();
      }
    }
  });

  // 2. Main grid
  const main = document.createElement('div');
  main.className = 'main';

  elHeader = document.createElement('header');
  elHeader.className = 'header';

  elProviderSlot = document.createElement('div');
  elProviderSlot.className = 'provider-slot';

  elBannerSlot = document.createElement('div');
  elBannerSlot.className = 'banner-slot';

  // 3. Persistent Scroll Canvas (Two-Zone DOM!)
  const canvasWrap = document.createElement('div');
  canvasWrap.className = 'canvas-wrap';

  elCanvas = document.createElement('div');
  elCanvas.className = 'canvas';

  elCanvasContent = document.createElement('div');
  elCanvasContent.className = 'canvas-content';

  elEmptyZone = document.createElement('div');
  elEmptyZone.className = 'empty';
  elEmptyZone.innerHTML = `<h2>${escapeHtml(t('empty.title'))}</h2><p>${t('empty.bodyHtml')}</p>`;

  elHistoryZone = document.createElement('div');
  elHistoryZone.className = 'history-zone';

  elLiveZone = document.createElement('div');
  elLiveZone.className = 'live-zone';

  elCanvasContent.append(elEmptyZone, elHistoryZone, elLiveZone);
  elCanvas.appendChild(elCanvasContent);

  elJumpBtn = document.createElement('button');
  elJumpBtn.type = 'button';
  elJumpBtn.className = 'jump-bottom-btn';
  elJumpBtn.textContent = t('canvas.jumpBottom');
  elJumpBtn.style.display = 'none';
  elJumpBtn.onclick = () => jumpToBottom();

  // rAF-coalesced follow-end controller (wheel + scroll + ResizeObserver).
  scrollCtrl?.dispose();
  scrollCtrl = new ScrollController(elCanvas, elCanvasContent, elJumpBtn);

  // Delegated click handler inside the transcript for external links (`app.openLink`) & file chips.
  elCanvas.addEventListener('click', (e) => {
    const target = e.target as HTMLElement | null;
    if (!target) return;
    const extLink = target.closest('a[data-ext-href]') as HTMLAnchorElement | null;
    if (extLink) {
      e.preventDefault();
      const url = extLink.getAttribute('data-ext-href');
      if (url) {
        if (transportMode === 'http') {
          window.open(url, '_blank', 'noopener,noreferrer');
        } else {
          void app.openLink({ url }).catch(() => {});
        }
      }
      return;
    }
    const fileChip = target.closest('.md-file-chip[data-file-uri]') as HTMLElement | null;
    if (fileChip) {
      const uri = fileChip.getAttribute('data-file-uri') || '';
      const cleanPath = uri.replace(/^file:\/\//i, '');
      if (cleanPath) {
        void copyTextToClipboard(cleanPath);
      }
      fileChip.title = t('canvas.pathCopied', { path: cleanPath });
    }
  });

  canvasWrap.append(elCanvas, elJumpBtn);

  // 4. Permanent Composer (NEVER unmounted on ticks!)
  const composer = document.createElement('div');
  composer.className = 'composer';

  elSlashPopup = document.createElement('div');
  elSlashPopup.className = 'slash-popup';
  elSlashPopup.style.display = 'none';

  elMentionBar = document.createElement('div');
  elMentionBar.className = 'mention-bar';

  elAttachmentBar = document.createElement('div');
  elAttachmentBar.className = 'attachment-bar';
  elAttachmentBar.style.display = 'none';

  elAttachInput = document.createElement('input');
  elAttachInput.type = 'file';
  elAttachInput.style.display = 'none';
  elAttachInput.onchange = () => {
    const file = elAttachInput.files?.[0];
    elAttachInput.value = '';
    if (file) void handleAttachmentFileSelected(file);
  };

  elRoutePreview = document.createElement('span');
  elRoutePreview.className = 'route-preview';

  const cBox = document.createElement('div');
  cBox.className = 'composer-box';

  elComposerTa = document.createElement('textarea');
  elComposerTa.id = 'concile-composer';
  elComposerTa.placeholder = t('composer.placeholder');
  elComposerTa.oninput = () => {
    updateSlashPopup();
    updateRoutePreview();
  };
  elComposerTa.onkeydown = (e) => {
    if (slashPopupOpen && slashMatches.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        const prevIdx = slashSelectedIndex;
        slashSelectedIndex = (slashSelectedIndex + 1) % slashMatches.length;
        updateSlashSelection(prevIdx);
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        const prevIdx = slashSelectedIndex;
        slashSelectedIndex = (slashSelectedIndex - 1 + slashMatches.length) % slashMatches.length;
        updateSlashSelection(prevIdx);
        return;
      }
      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
        e.preventDefault();
        applySlashChoice(slashMatches[slashSelectedIndex]);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        closeSlashPopup();
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      void handleSend();
    }
  };

  elComposerActions = document.createElement('div');
  elComposerActions.className = 'composer-actions';

  cBox.append(elComposerTa, elComposerActions);
  composer.append(elSlashPopup, elMentionBar, elAttachmentBar, elAttachInput, cBox);

  main.append(elHeader, elProviderSlot, elBannerSlot, canvasWrap, composer);
  root.append(elSidebar, main);
  shellMounted = true;
}

async function createConversationInProject(
  workspacePath: string,
  layout?: 'stream' | 'split',
): Promise<void> {
  closeRoomMenu();
  const defaultTitle = t('sidebar.newMultiChatTitle');
  const baseName = workspacePath ? workspacePath.split('/').filter(Boolean).pop() || 'Multi-Chat' : defaultTitle;
  showConfigPanel = false;
  try {
    await dispatch({
      action: 'create_room',
      title: workspacePath ? `${baseName} Concile` : defaultTitle,
      workspace: workspacePath,
      layout: layout || currentRoom?.layout || 'stream',
    });
    elComposerTa?.focus();
  } catch (err: any) {
    statusError = String(err?.message || err);
    statusErrorSource = 'action';
    updateBanners();
  }
}

async function copyRoomItem(roomId: string, copyMode: 'markdown' | 'last_round' | 'room_id' | 'workspace', label: string): Promise<void> {
  closeRoomMenu();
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
    statusError = String(err?.message || err);
    statusErrorSource = 'action';
    updateBanners();
  }
}

function openRoomContextMenu(room: Room, anchorBtn: HTMLElement): void {
  if (openMenuRoomId === room.room_id && elContextMenu) {
    closeRoomMenu();
    return;
  }
  closeRoomMenu();
  // Capture anchor geometry BEFORE updateSidebar() destroys and replaces the button node.
  const rect = anchorBtn.getBoundingClientRect();
  openMenuRoomId = room.room_id;
  openMenuSub = null;
  lastSidebarKey = '';
  updateSidebar();

  const menu = document.createElement('div');
  menu.className = 'ctx-menu';
  elContextMenu = menu;

  const isRunning = Boolean(
    room.has_running ||
      (room.room_id === currentRoom?.room_id && activeRuns.some((r) => r.status === 'running')),
  );

  const mkItem = (
    icon: string,
    label: string,
    opts: {
      danger?: boolean;
      disabled?: boolean;
      submenu?: boolean;
      onClick?: () => void;
    } = {},
  ): HTMLButtonElement => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = `ctx-menu-item${opts.danger ? ' danger' : ''}${opts.disabled ? ' disabled' : ''}`;
    b.disabled = Boolean(opts.disabled);
    const ic = document.createElement('span');
    ic.className = 'ctx-ic';
    ic.textContent = icon;
    const tx = document.createElement('span');
    tx.className = 'ctx-lbl';
    tx.textContent = label;
    b.append(ic, tx);
    if (opts.submenu) {
      const arr = document.createElement('span');
      arr.className = 'ctx-arrow';
      arr.textContent = '›';
      b.appendChild(arr);
    }
    if (opts.onClick && !opts.disabled) {
      b.onclick = (e) => {
        e.stopPropagation();
        opts.onClick?.();
      };
    }
    return b;
  };

  const mkDivider = (): HTMLDivElement => {
    const d = document.createElement('div');
    d.className = 'ctx-divider';
    return d;
  };

  const subCopyWrap = document.createElement('div');
  subCopyWrap.className = 'ctx-submenu';
  subCopyWrap.style.display = 'none';
  subCopyWrap.append(
    mkItem('📄', t('menu.copyTranscript'), {
      onClick: () => void copyRoomItem(room.room_id, 'markdown', t('menu.copyTranscriptLabel')),
    }),
    mkItem('💬', t('menu.copyLastRound'), {
      onClick: () => void copyRoomItem(room.room_id, 'last_round', t('menu.copyLastRound')),
    }),
    mkItem('📁', t('menu.copyProjectPath'), {
      disabled: !room.workspace_path,
      onClick: () => void copyRoomItem(room.room_id, 'workspace', t('menu.copyProjectPath')),
    }),
    mkItem('🔑', t('menu.copyRoomId'), {
      onClick: () => void copyRoomItem(room.room_id, 'room_id', t('menu.copyRoomId')),
    }),
  );

  const subSplitWrap = document.createElement('div');
  subSplitWrap.className = 'ctx-submenu';
  subSplitWrap.style.display = 'none';
  const nextLayout = room.layout === 'split' ? 'stream' : 'split';
  subSplitWrap.append(
    mkItem('▥', room.layout === 'split' ? t('menu.switchToStream') : t('menu.switchToSplit'), {
      onClick: () => {
        closeRoomMenu();
        void setRoomLayout(room.room_id, nextLayout);
      },
    }),
    mkItem('⑂', t('menu.forkStream'), {
      onClick: () => {
        closeRoomMenu();
        void dispatch({ action: 'fork_room', room_id: room.room_id, layout: 'stream' })
          .then(() => showToast(t('toast.chatForked')))
          .catch(handleActionError);
      },
    }),
    mkItem('⑂', t('menu.forkSplit'), {
      onClick: () => {
        closeRoomMenu();
        void dispatch({ action: 'fork_room', room_id: room.room_id, layout: 'split' })
          .then(() => showToast(t('toast.splitForked')))
          .catch(handleActionError);
      },
    }),
  );

  const toggleSub = (which: 'copy' | 'split') => {
    openMenuSub = openMenuSub === which ? null : which;
    subCopyWrap.style.display = openMenuSub === 'copy' ? 'flex' : 'none';
    subSplitWrap.style.display = openMenuSub === 'split' ? 'flex' : 'none';
  };

  // Group 1: Rename, Pin, Mark Unread
  menu.append(
    mkItem('✎', t('menu.rename'), {
      onClick: () => {
        closeRoomMenu();
        renamingRoomId = room.room_id;
        lastSidebarKey = '';
        updateSidebar();
      },
    }),
    mkItem('📌', room.pinned ? t('menu.unpin') : t('menu.pin'), {
      onClick: () => {
        closeRoomMenu();
        void setRoomFlags(room.room_id, { pinned: !room.pinned });
      },
    }),
    mkItem('💬', room.unread ? t('menu.markRead') : t('menu.markUnread'), {
      onClick: () => {
        closeRoomMenu();
        void setRoomFlags(room.room_id, { unread: !room.unread });
      },
    }),
    mkDivider(),
    // Group 2: Copy >, Split >
    mkItem('📋', t('menu.copy'), { submenu: true, onClick: () => toggleSub('copy') }),
    subCopyWrap,
    mkItem('▥', t('menu.split'), { submenu: true, onClick: () => toggleSub('split') }),
    subSplitWrap,
    mkDivider(),
    // Group 3: Stop, Archive, Delete
    mkItem('⏹', t('menu.stop'), {
      disabled: !isRunning,
      onClick: () => {
        closeRoomMenu();
        void requestStop(room.room_id);
      },
    }),
    mkItem('📥', room.archived ? t('menu.unarchive') : t('menu.archive'), {
      onClick: () => {
        closeRoomMenu();
        const wasArchived = Boolean(room.archived);
        void setRoomFlags(room.room_id, { archived: !wasArchived }).then((ok) => {
          if (ok) showToast(wasArchived ? t('toast.unarchived') : t('toast.archived'));
        });
      },
    }),
    mkItem('🗑', t('menu.delete'), {
      danger: true,
      onClick: () => {
        closeRoomMenu();
        allRooms = allRooms.filter((x) => x.room_id !== room.room_id);
        draftAttachments.delete(room.room_id);
        lastSidebarKey = '';
        updateSidebar();
        void dispatch({ action: 'delete_room', room_id: room.room_id })
          .then(() => showToast(t('toast.deleted')))
          .catch(handleActionError);
      },
    }),
  );

  document.body.appendChild(menu);
  const menuW = 216;
  const menuH = menu.offsetHeight || 310;
  let left = rect.right + 6;
  if (left + menuW > window.innerWidth - 8) {
    left = Math.max(8, rect.left - menuW - 6);
  }
  let top = rect.top - 4;
  if (top + menuH > window.innerHeight - 8) {
    top = Math.max(8, window.innerHeight - menuH - 8);
  }
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
}

function buildConversationRow(r: Room): HTMLDivElement {
  const isActive = r.room_id === currentRoom?.room_id;
  const isRunning = Boolean(
    r.has_running || (isActive && activeRuns.some((run) => run.status === 'running')),
  );
  const item = document.createElement('div');
  item.className = `room-item${isActive ? ' active' : ''}${r.unread ? ' unread' : ''}${
    openMenuRoomId === r.room_id ? ' menu-open' : ''
  }`;
  item.dataset.roomId = r.room_id;
  item.onclick = () => {
    if (renamingRoomId === r.room_id) return;
    if (r.unread) {
      // set_room_flags returns the snapshot of this room -> one round-trip switches + marks read.
      desiredRoomId = r.room_id;
      void setRoomFlags(r.room_id, { unread: false });
      if (!isActive) switchRoom(r.room_id);
      return;
    }
    if (!isActive) switchRoom(r.room_id);
  };

  if (r.unread) {
    const dot = document.createElement('span');
    dot.className = 'unread-dot';
    dot.title = t('sidebar.unread');
    item.appendChild(dot);
  }

  const tb = document.createElement('div');
  tb.className = 'room-item-text';

  if (renamingRoomId === r.room_id) {
    const inp = document.createElement('input');
    inp.className = 'room-rename-input';
    inp.value = r.title;
    const commit = () => {
      const nextTitle = inp.value.trim();
      renamingRoomId = null;
      lastSidebarKey = '';
      if (nextTitle && nextTitle !== r.title) {
        void dispatch({ action: 'update_room', room_id: r.room_id, title: nextTitle }).catch(handleActionError);
      } else {
        updateSidebar();
      }
    };
    inp.onclick = (e) => e.stopPropagation();
    inp.onblur = commit;
    inp.onkeydown = (e) => {
      e.stopPropagation();
      if (e.key === 'Enter') {
        e.preventDefault();
        inp.blur();
      } else if (e.key === 'Escape') {
        inp.onblur = null;
        renamingRoomId = null;
        lastSidebarKey = '';
        updateSidebar();
      }
    };
    tb.appendChild(inp);
    window.setTimeout(() => {
      inp.focus();
      inp.select();
    }, 0);
  } else {
    const t = document.createElement('div');
    t.className = 'room-item-title';
    t.textContent = r.title;
    t.title = r.title;
    tb.appendChild(t);
  }
  item.appendChild(tb);

  // Idle right-side indicator (running 4-dot glyph or age like "6h")
  const metaRight = document.createElement('span');
  metaRight.className = `room-age${isRunning ? ' running' : ''}`;
  metaRight.textContent = isRunning ? '⣿' : formatRelativeAge(r.updated_at);
  metaRight.title = isRunning ? t('sidebar.agentsWorking') : formatTime(r.updated_at);
  item.appendChild(metaRight);

  // Hover quick-action trio matching Antigravity: Stop (if running), Pin, ⋮ menu
  const hoverActs = document.createElement('div');
  hoverActs.className = 'room-hover-actions';

  if (isRunning) {
    const stopBtn = document.createElement('button');
    stopBtn.type = 'button';
    stopBtn.className = 'conv-act-btn';
    stopBtn.textContent = '⏹';
    stopBtn.title = t('menu.stop');
    stopBtn.onclick = (e) => {
      e.stopPropagation();
      void requestStop(r.room_id);
    };
    hoverActs.appendChild(stopBtn);
  }

  const pinBtn = document.createElement('button');
  pinBtn.type = 'button';
  pinBtn.className = `conv-act-btn${r.pinned ? ' pinned' : ''}`;
  pinBtn.textContent = '📌';
  pinBtn.title = r.pinned ? t('menu.unpin') : t('menu.pin');
  pinBtn.onclick = (e) => {
    e.stopPropagation();
    void setRoomFlags(r.room_id, { pinned: !r.pinned });
  };
  hoverActs.appendChild(pinBtn);

  const menuBtn = document.createElement('button');
  menuBtn.type = 'button';
  menuBtn.className = 'conv-act-btn conv-menu-trigger';
  menuBtn.textContent = '⋮';
  menuBtn.title = t('sidebar.actions');
  menuBtn.onclick = (e) => {
    e.stopPropagation();
    openRoomContextMenu(r, menuBtn);
  };
  hoverActs.appendChild(menuBtn);

  item.appendChild(hoverActs);
  return item;
}

function deferPanelRefreshOnBlur(container: HTMLElement | null, refreshFn: () => void): boolean {
  const activeEl = document.activeElement as HTMLElement | null;
  if (
    activeEl &&
    container &&
    container.contains(activeEl) &&
    (activeEl.tagName === 'INPUT' || activeEl.tagName === 'SELECT' || activeEl.tagName === 'TEXTAREA')
  ) {
    if (!activeEl.dataset.concileBlurDeferred) {
      activeEl.dataset.concileBlurDeferred = '1';
      activeEl.addEventListener(
        'blur',
        (ev: FocusEvent) => {
          delete activeEl.dataset.concileBlurDeferred;
          // Delay refresh past mouseup/click settlement (~180ms) and skip if focus moved to
          // another button/control inside the same panel (e.g. clicking Submit/Cancel in a banner).
          const related = ev.relatedTarget as Node | null;
          const delayMs = related && container.contains(related) ? 220 : 140;
          window.setTimeout(() => {
            if (!container.contains(document.activeElement)) {
              refreshFn();
            }
          }, delayMs);
        },
        { once: true },
      );
    }
    return true;
  }
  return false;
}

// ---- Structural Panel Updates (only run when their fingerprint changes) ----
function updateSidebar(): void {
  const sideCls = sidebarOpen ? 'sidebar' : 'sidebar collapsed';
  if (elSidebar.className !== sideCls) elSidebar.className = sideCls;
  const isCurRunning = activeRuns.some((r) => r.status === 'running');
  const key = JSON.stringify({
    loc: getLocale(),
    cur: currentRoom?.room_id,
    curRun: isCurRunning,
    ren: renamingRoomId,
    menu: openMenuRoomId,
    arch: archiveExpanded,
    col: Array.from(collapsedProjects).sort(),
    ws: (catalog?.workspaces || []).slice(0, 12),
    rs: allRooms.map((r) => [
      r.room_id,
      r.title,
      r.workspace_path,
      Boolean(r.pinned),
      Boolean(r.unread),
      Boolean(r.archived),
      Boolean(r.has_running),
      Math.floor((r.updated_at || 0) / 60),
    ]),
  });
  if (key === lastSidebarKey) return;
  if (renamingRoomId && deferPanelRefreshOnBlur(elRoomList, () => { lastSidebarKey = ''; updateSidebar(); })) {
    return;
  }
  lastSidebarKey = key;

  elRoomList.innerHTML = '';

  const nonArchived = allRooms.filter((r) => !r.archived);
  const archived = allRooms.filter((r) => r.archived);
  const pinnedRooms = nonArchived.filter((r) => r.pinned);

  // 1. Pinned section (top, just like Antigravity)
  if (pinnedRooms.length > 0) {
    const secLabel = document.createElement('div');
    secLabel.className = 'sidebar-section-label';
    secLabel.textContent = t('sidebar.pinned');
    elRoomList.appendChild(secLabel);
    for (const r of pinnedRooms) {
      elRoomList.appendChild(buildConversationRow(r));
    }
  }

  // 2. Projects grouped by workspace_path (including discovered projects so `+` works everywhere!)
  const grouped = new Map<string, Room[]>();
  const projectOrder: string[] = [];
  const ensureGroup = (wsPath: string) => {
    if (!grouped.has(wsPath)) {
      grouped.set(wsPath, []);
      projectOrder.push(wsPath);
    }
  };

  for (const r of nonArchived) {
    ensureGroup(r.workspace_path || '');
    grouped.get(r.workspace_path || '')!.push(r);
  }
  // Surface top discovered local workspaces so user can click `+` ("New Conversation in Project") on any repo!
  for (const ws of (catalog?.workspaces || []).slice(0, 8)) {
    ensureGroup(ws);
  }

  for (const wsPath of projectOrder) {
    const roomsInProj = grouped.get(wsPath) || [];
    const projName = wsPath ? wsPath.split('/').filter(Boolean).pop() || wsPath : t('sidebar.generalNoProject');
    const isCollapsed = collapsedProjects.has(wsPath);

    const groupEl = document.createElement('div');
    groupEl.className = 'proj-group';

    const head = document.createElement('div');
    head.className = 'proj-head';
    head.title = wsPath || t('sidebar.noProjectTooltip');

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'proj-toggle';
    toggle.innerHTML = `<span class="proj-folder">${isCollapsed ? '▸' : '▾'} 📁</span><span class="proj-name">${escapeHtml(projName)}</span>`;
    toggle.onclick = () => {
      if (collapsedProjects.has(wsPath)) collapsedProjects.delete(wsPath);
      else collapsedProjects.add(wsPath);
      lastSidebarKey = '';
      updateSidebar();
    };

    const plusBtn = document.createElement('button');
    plusBtn.type = 'button';
    plusBtn.className = 'proj-plus-btn';
    plusBtn.textContent = '+';
    plusBtn.title = t('sidebar.newConvInProject', { project: projName });
    plusBtn.onclick = (e) => {
      e.stopPropagation();
      void createConversationInProject(wsPath);
    };

    head.append(toggle, plusBtn);
    groupEl.appendChild(head);

    if (!isCollapsed) {
      const list = document.createElement('div');
      list.className = 'proj-conv-list';
      if (roomsInProj.length === 0) {
        const emptyRow = document.createElement('div');
        emptyRow.className = 'proj-empty';
        emptyRow.textContent = t('sidebar.noConversations');
        emptyRow.onclick = () => void createConversationInProject(wsPath);
        list.appendChild(emptyRow);
      } else {
        for (const r of roomsInProj) {
          list.appendChild(buildConversationRow(r));
        }
      }
      groupEl.appendChild(list);
    }

    elRoomList.appendChild(groupEl);
  }

  // 3. Collapsible Archive section
  if (archived.length > 0) {
    const archWrap = document.createElement('div');
    archWrap.className = 'proj-group archive-group';
    const archHead = document.createElement('button');
    archHead.type = 'button';
    archHead.className = 'proj-toggle archive-toggle';
    archHead.textContent = `${archiveExpanded ? '▾' : '▸'} 📥 ${t('sidebar.archiveCount', { count: archived.length })}`;
    archHead.onclick = () => {
      archiveExpanded = !archiveExpanded;
      lastSidebarKey = '';
      updateSidebar();
    };
    archWrap.appendChild(archHead);
    if (archiveExpanded) {
      const list = document.createElement('div');
      list.className = 'proj-conv-list';
      for (const r of archived) {
        list.appendChild(buildConversationRow(r));
      }
      archWrap.appendChild(list);
    }
    elRoomList.appendChild(archWrap);
  }
}

function updateHeader(): void {
  if (!currentRoom) return;
  const room = currentRoom;
  const key = JSON.stringify({
    loc: getLocale(),
    id: room.room_id,
    title: room.title,
    ws: room.workspace_path,
    lay: room.layout,
    acc: room.default_access_mode,
    sidebarOpen,
    showConfigPanel,
    customWsEditing,
    wsCount: catalog?.workspaces?.length || 0,
  });
  if (key === lastHeaderKey) return;
  lastHeaderKey = key;

  elHeader.innerHTML = '';

  const toggleSide = document.createElement('button');
  toggleSide.className = 'icon-btn';
  toggleSide.textContent = sidebarOpen ? '◧' : '☰';
  toggleSide.title = t('header.toggleSidebar');
  toggleSide.onclick = () => {
    sidebarOpen = !sidebarOpen;
    updateSidebar();
    updateHeader();
  };

  const titleInput = document.createElement('input');
  titleInput.className = 'title-input';
  titleInput.value = room.title;
  titleInput.title = t('header.editTitle');
  titleInput.onblur = () => {
    const v = titleInput.value.trim();
    if (v && v !== room.title) {
      void dispatch({ action: 'update_room', room_id: room.room_id, title: v }).catch(handleActionError);
    }
  };
  titleInput.onkeydown = (e) => {
    if (e.key === 'Enter') titleInput.blur();
  };

  const wsWrap = document.createElement('div');
  wsWrap.className = 'ws-picker';
  if (customWsEditing) {
    const wsInp = document.createElement('input');
    wsInp.placeholder = t('header.wsPlaceholder');
    wsInp.value = customWsDraft || room.workspace_path;
    wsInp.oninput = () => { customWsDraft = wsInp.value; };
    wsInp.onkeydown = (e) => {
      if (e.key === 'Enter') {
        customWsEditing = false;
        void dispatch({ action: 'update_room', room_id: room.room_id, workspace: customWsDraft.trim() }).catch(handleActionError);
      }
    };
    const okBtn = document.createElement('button');
    okBtn.className = 'btn';
    okBtn.textContent = t('header.ok');
    okBtn.onclick = () => {
      customWsEditing = false;
      void dispatch({ action: 'update_room', room_id: room.room_id, workspace: customWsDraft.trim() }).catch(handleActionError);
    };
    wsWrap.append(wsInp, okBtn);
  } else {
    const wsSel = document.createElement('select');
    const noneOpt = document.createElement('option');
    noneOpt.value = '';
    noneOpt.textContent = t('header.chooseProject');
    wsSel.appendChild(noneOpt);

    const choices = new Set<string>(catalog?.workspaces || []);
    if (room.workspace_path) choices.add(room.workspace_path);
    for (const p of choices) {
      const opt = document.createElement('option');
      opt.value = p;
      opt.textContent = `📁 ${p.split('/').slice(-2).join('/')}`;
      if (p === room.workspace_path) opt.selected = true;
      wsSel.appendChild(opt);
    }
    const customOpt = document.createElement('option');
    customOpt.value = '__custom__';
    customOpt.textContent = t('header.customPath');
    wsSel.appendChild(customOpt);

    wsSel.onchange = () => {
      if (wsSel.value === '__custom__') {
        customWsDraft = room.workspace_path;
        customWsEditing = true;
        updateHeader();
      } else {
        void dispatch({ action: 'update_room', room_id: room.room_id, workspace: wsSel.value }).catch(handleActionError);
      }
    };
    wsWrap.appendChild(wsSel);
  }

  const headerRight = document.createElement('div');
  headerRight.className = 'header-right';

  const accSeg = document.createElement('div');
  accSeg.className = 'seg';
  accSeg.title = t('header.accessAllTitle');
  for (const [id, lbl, danger] of [
    ['read-only', t('header.accessRead'), false],
    ['workspace-edit', t('header.accessEdit'), false],
    ['full-access', t('header.accessFull'), true],
  ] as const) {
    const b = document.createElement('button');
    b.type = 'button';
    const isCur = room.default_access_mode === id || (id === 'full-access' && room.default_access_mode === 'turbo');
    b.className = `${isCur ? 'active' : ''} ${danger ? 'danger' : ''}`;
    b.textContent = lbl;
    b.onclick = () => {
      const nextSeats = room.seat_configs.map((c) => ({
        ...c,
        access_mode: id === 'full-access' ? (c.provider === 'antigravity' ? 'turbo' : 'full-access') : id,
      }));
      optimisticRoomPatch(room.room_id, { default_access_mode: id, seat_configs: nextSeats });
      void dispatch({ action: 'set_access_all', room_id: room.room_id, access_mode: id }).catch(handleActionError);
    };
    accSeg.appendChild(b);
  }

  const laySeg = document.createElement('div');
  laySeg.className = 'seg';
  for (const [id, lbl] of [
    ['stream', t('header.layoutStream')],
    ['split', t('header.layoutSplit')],
  ] as const) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = room.layout === id ? 'active' : '';
    b.textContent = lbl;
    b.onclick = () => {
      if (room.layout !== id) void setRoomLayout(room.room_id, id);
    };
    laySeg.appendChild(b);
  }

  const cfgBtn = document.createElement('button');
  cfgBtn.className = 'btn';
  cfgBtn.textContent = showConfigPanel ? t('header.providersOpen') : t('header.providersClosed');
  cfgBtn.onclick = () => {
    showConfigPanel = !showConfigPanel;
    updateHeader();
    updateProviderPanel();
  };

  const langSel = document.createElement('select');
  langSel.className = 'lang-select';
  langSel.title = t('header.languageTitle');
  langSel.setAttribute('aria-label', t('header.languageTitle'));
  const curLoc = getLocale();
  for (const optDef of LOCALE_OPTIONS) {
    const opt = document.createElement('option');
    opt.value = optDef.id;
    opt.textContent = `🌐 ${optDef.shortLabel}`;
    opt.title = optDef.label;
    if (optDef.id === curLoc) opt.selected = true;
    langSel.appendChild(opt);
  }
  langSel.onchange = () => {
    const picked = normalizeLocale(langSel.value);
    if (picked) void switchLocale(picked);
  };

  headerRight.append(accSeg, laySeg, cfgBtn, langSel);
  elHeader.append(toggleSide, titleInput, wsWrap, headerRight);
}

function updateProviderPanel(): void {
  if (!currentRoom) return;
  if (!showConfigPanel) {
    if (lastProviderKey !== 'hidden') {
      lastProviderKey = 'hidden';
      elProviderSlot.innerHTML = '';
    }
    return;
  }
  const room = currentRoom;
  const key = JSON.stringify({
    loc: getLocale(),
    show: showConfigPanel,
    seats: room.seat_configs,
    policies: effectiveSeatPolicies,
    catLoaded: Boolean(catalog),
  });
  if (key === lastProviderKey) return;
  lastProviderKey = key;

  elProviderSlot.innerHTML = '';

  const pbar = document.createElement('div');
  pbar.className = 'provider-bar';

  room.seat_configs.forEach((cfg, idx) => {
    const card = document.createElement('div');
    card.className = `seat-cfg-card prov-${cfg.provider} ${cfg.enabled ? '' : 'disabled'}`;

    const top = document.createElement('div');
    top.className = 'seat-cfg-top';

    const lbl = document.createElement('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = cfg.enabled;
    cb.onchange = () => {
      const next = room.seat_configs.map((s, i) => (i === idx ? { ...s, enabled: cb.checked } : s));
      void saveSeats(next);
    };
    lbl.append(cb, document.createTextNode(`@${cfg.handle}`));
    top.appendChild(lbl);

    const pMeta = providerBadgeMeta(cfg.provider);
    const pBadge = document.createElement('span');
    pBadge.className = `provider-badge ${pMeta.cls}`;
    pBadge.textContent = `${pMeta.icon} ${pMeta.short}`;
    top.appendChild(pBadge);

    if (room.seat_configs.length > 1) {
      const rem = document.createElement('button');
      rem.className = 'icon-btn';
      rem.style.marginLeft = 'auto';
      rem.textContent = '×';
      rem.title = t('provider.removeSeat');
      rem.onclick = () => {
        const next = room.seat_configs.filter((_, i) => i !== idx);
        void saveSeats(next);
      };
      top.appendChild(rem);
    }
    card.appendChild(top);

    const grid = document.createElement('div');
    grid.className = 'seat-cfg-grid';

    // Provider
    const provField = document.createElement('div');
    provField.className = 'seat-cfg-field';
    provField.innerHTML = `<span>${escapeHtml(t('provider.labelProvider'))}</span>`;
    const provSel = document.createElement('select');
    provSel.className = 'cfg-select';
    for (const pKey of ALL_PROVIDERS) {
      const opt = document.createElement('option');
      opt.value = pKey;
      opt.textContent = localizedProviderLabel(pKey, catalog?.providers?.[pKey]?.label || pKey);
      if (cfg.provider === pKey) opt.selected = true;
      provSel.appendChild(opt);
    }
    provSel.onchange = () => {
      const newProv = provSel.value as ProviderId;
      const firstModel = catalog?.providers?.[newProv]?.models?.[0];
      const next = room.seat_configs.map((s, i) =>
        i === idx
          ? {
              ...s,
              provider: newProv,
              model: firstModel?.id || '',
              effort: firstModel?.defaultEffort || 'high',
              profile: newProv === 'hermes' ? 'default' : '',
            }
          : s,
      );
      void saveSeats(next);
    };
    provField.appendChild(provSel);

    // Model
    const provCat = catalog?.providers?.[cfg.provider];
    const models = provCat?.models || [];
    const modelField = document.createElement('div');
    modelField.className = 'seat-cfg-field';
    modelField.innerHTML = `<span>${escapeHtml(t('provider.labelModel'))}</span>`;
    const modSel = document.createElement('select');
    modSel.className = 'cfg-select';
    if (cfg.provider === 'hermes') {
      const defOpt = document.createElement('option');
      defOpt.value = '';
      defOpt.textContent = t('provider.hermesProfileDefault', { profile: cfg.profile || 'default' });
      if (!cfg.model) defOpt.selected = true;
      modSel.appendChild(defOpt);
    }
    let foundModel = false;
    for (const m of models) {
      const opt = document.createElement('option');
      opt.value = m.id;
      opt.textContent = m.displayName;
      if (m.id === cfg.model && (cfg.provider !== 'hermes' || m.id !== '')) {
        opt.selected = true;
        foundModel = true;
      }
      modSel.appendChild(opt);
    }
    if (cfg.model && !foundModel) {
      const curOpt = document.createElement('option');
      curOpt.value = cfg.model;
      curOpt.textContent = cfg.model;
      curOpt.selected = true;
      modSel.appendChild(curOpt);
    }
    modSel.onchange = () => {
      const chosen = models.find((m) => m.id === modSel.value);
      const next = room.seat_configs.map((s, i) =>
        i === idx
          ? {
              ...s,
              model: modSel.value,
              effort: chosen && !chosen.efforts.includes(s.effort) ? chosen.defaultEffort : s.effort,
              profile: chosen?.profile || s.profile,
            }
          : s,
      );
      void saveSeats(next);
    };
    modelField.appendChild(modSel);

    // Thinking
    const activeModel = models.find((m) => m.id === cfg.model) || models[0];
    const efforts = [...(activeModel?.efforts || ['low', 'medium', 'high', 'xhigh', 'max'])];
    if (cfg.effort && !efforts.includes(cfg.effort)) efforts.push(cfg.effort);
    const effField = document.createElement('div');
    effField.className = 'seat-cfg-field';
    effField.innerHTML = `<span>${escapeHtml(t('provider.labelThinking'))}</span>`;
    const effSel = document.createElement('select');
    effSel.className = 'cfg-select';
    for (const e of efforts) {
      const opt = document.createElement('option');
      opt.value = e;
      opt.textContent = e;
      if (e === cfg.effort) opt.selected = true;
      effSel.appendChild(opt);
    }
    effSel.onchange = () => {
      const next = room.seat_configs.map((s, i) => (i === idx ? { ...s, effort: effSel.value } : s));
      void saveSeats(next);
    };
    effField.appendChild(effSel);

    // Access
    const accField = document.createElement('div');
    accField.className = 'seat-cfg-field';
    accField.innerHTML = `<span>${escapeHtml(t('provider.labelAccess'))}</span>`;
    const accSel = document.createElement('select');
    accSel.className = 'cfg-select';
    const accChoices = provCat?.accessModes || [
      { id: 'read-only', label: localizedAccessModeOption(cfg.provider, 'read-only') },
      { id: 'workspace-edit', label: localizedAccessModeOption(cfg.provider, 'workspace-edit') },
      {
        id: cfg.provider === 'antigravity' ? 'turbo' : 'full-access',
        label: localizedAccessModeOption(cfg.provider, cfg.provider === 'antigravity' ? 'turbo' : 'full-access'),
      },
    ];
    for (const a of accChoices) {
      const opt = document.createElement('option');
      opt.value = a.id;
      let label = localizedAccessModeOption(cfg.provider, a.id, a.label);
      const unavailText = t('access.unavailable');
      if (
        (a as any).blocked &&
        !label.toLowerCase().includes(unavailText.toLowerCase()) &&
        !/不支援|不可用|unavailable|nicht verfügbar/i.test(label)
      ) {
        label = `${label} (${unavailText})`;
      }
      opt.textContent = label;
      if (
        a.id === cfg.access_mode ||
        (a.id === 'turbo' && cfg.access_mode === 'full-access') ||
        (a.id === 'full-access' && cfg.access_mode === 'turbo')
      ) {
        opt.selected = true;
      }
      accSel.appendChild(opt);
    }
    accSel.onchange = () => {
      const next = room.seat_configs.map((s, i) => (i === idx ? { ...s, access_mode: accSel.value } : s));
      void saveSeats(next);
    };
    accField.appendChild(accSel);

    grid.append(provField, modelField, effField, accField);
    card.appendChild(grid);
    const seatPol = effectiveSeatPolicies[cfg.handle];
    if (seatPol && seatPol.blocked) {
      const warn = document.createElement('div');
      warn.className = 'seat-policy-warn';
      warn.textContent = t('policy.blockedHint', {
        reason: seatPol.reason || t('access.unavailable'),
      });
      card.appendChild(warn);
    } else if (seatPol && seatPol.reason) {
      const note = document.createElement('div');
      note.className = 'seat-policy-note';
      note.textContent = seatPol.reason;
      card.appendChild(note);
    }
    pbar.appendChild(card);
  });

  const addTile = document.createElement('div');
  addTile.className = 'add-seat-tile';
  const addBtn = document.createElement('button');
  addBtn.className = 'btn';
  addBtn.textContent = t('provider.addModel');
  addBtn.onclick = () => {
    const existingHandles = new Set(room.seat_configs.map((s) => s.handle));
    let n = 2;
    let handle = 'claude';
    while (existingHandles.has(handle)) {
      handle = `agent-${n++}`;
    }
    const claudeModel =
      catalog?.providers?.antigravity?.models?.find((m) => m.id.includes('claude'))?.id || 'claude-opus-5-5';
    const next: SeatConfig[] = [
      ...room.seat_configs,
      {
        handle,
        label: handle === 'claude' ? 'Claude Code' : handle,
        provider: handle === 'claude' && catalog?.providers?.claude?.available ? 'claude' : 'antigravity',
        model: handle === 'claude' && catalog?.providers?.claude?.available ? 'opus' : claudeModel,
        effort: 'high',
        access_mode:
          room.default_access_mode === 'full-access' || room.default_access_mode === 'turbo'
            ? handle === 'claude' && catalog?.providers?.claude?.available
              ? 'full-access'
              : 'turbo'
            : 'read-only',
        profile: '',
        enabled: true,
      },
    ];
    void saveSeats(next);
  };
  const refreshCatBtn = document.createElement('button');
  refreshCatBtn.className = 'btn';
  refreshCatBtn.textContent = t('provider.reloadCatalog');
  refreshCatBtn.onclick = () => void fetchCatalog(true);
  addTile.append(addBtn, refreshCatBtn);
  pbar.appendChild(addTile);

  elProviderSlot.appendChild(pbar);
}

function formatHandoverStep(openStep: any): string {
  if (!openStep) return '—';
  if (typeof openStep === 'string') return openStep;
  if (typeof openStep === 'object') {
    const idx = typeof openStep.index === 'number' ? `#${openStep.index + 1} ` : '';
    const title = String(openStep.title || openStep.name || '').trim();
    const st = String(openStep.status || '').trim();
    return `${idx}${title || 'step'}${st ? ` (${st})` : ''}`.trim();
  }
  return String(openStep);
}

function formatRemainingBudget(budget: any): string {
  if (!budget || typeof budget !== 'object') return t('interaction.budgetUnlimited');
  const parts: string[] = [];
  if (budget.tokens !== null && budget.tokens !== undefined) {
    parts.push(t('telemetry.tokens', { count: Number(budget.tokens).toLocaleString() }));
  }
  if (budget.usd !== null && budget.usd !== undefined) {
    parts.push(`$${Number(budget.usd).toFixed(2)}`);
  }
  if (budget.seconds !== null && budget.seconds !== undefined) {
    parts.push(`${Math.round(Number(budget.seconds))}s`);
  }
  return parts.length > 0 ? parts.join(' · ') : t('interaction.budgetUnlimited');
}

function formatTargetPolicy(policy: any): string {
  if (!policy) return '—';
  if (typeof policy === 'string') return policy;
  if (typeof policy === 'object') {
    const mode = String(policy.effective_access_mode || policy.access_mode || 'unknown');
    const hash = String(policy.policy_hash || '').slice(0, 8);
    return hash ? `${mode} (${hash})` : mode;
  }
  return String(policy);
}

function updateBanners(): void {
  const latestDissent = latestRuns[0]?.dissent;
  const recoveryItems = pendingInteractions.filter((it) => it.kind === 'reconcile_confirm' && it.status === 'pending');
  const interactiveItems = pendingInteractions.filter(
    (it) => (it.kind === 'approval' || it.kind === 'user_input') && it.status === 'pending',
  );
  const rewindItems = pendingInteractions.filter((it) => it.kind === 'rewind_confirm' && it.status === 'pending');
  const handoverItems = pendingInteractions.filter((it) => it.kind === 'handover_confirm' && it.status === 'pending');
  const visibleWorkflows = roomWorkflows.slice(0, 4);
  const activePreview =
    worktreePatchPreview && currentRoom && worktreePatchPreview.room_id === currentRoom.room_id
      ? worktreePatchPreview
      : null;

  const key = JSON.stringify({
    loc: getLocale(),
    roomId: currentRoom?.room_id || '',
    statusError,
    httpAuthRequired,
    httpAuthError,
    latestDissent,
    recoveryItems: recoveryItems.map((it) => [it.interaction_id, it.scope?.goal_revision, it.scope?.workspace_anchor_hash]),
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
      activeRuns.some((run) => run.run_id === w.driver_run_id && run.status === 'running'),
      Array.isArray(w.steps) ? w.steps.length : 0,
      w.verifier_result?.verdict || '',
      w.verifier_result?.passed,
    ]),
    worktrees: roomWorktrees.map((wt) => [
      wt.seat_handle,
      Boolean(wt.clean),
      Array.isArray(wt.changed_files) ? wt.changed_files.length : 0,
      wt.patch_sha256 || '',
      wt.test_status?.recorded_at,
      wt.test_status?.passed,
    ]),
    preview: activePreview ? [activePreview.seat_handle, activePreview.patch_sha256, activePreview.can_apply] : null,
  });
  if (key === lastBannerKey) return;
  if (deferPanelRefreshOnBlur(elBannerSlot, () => { lastBannerKey = ''; updateBanners(); })) {
    return;
  }
  lastBannerKey = key;

  elBannerSlot.innerHTML = '';
  if (httpAuthRequired) {
    const b = document.createElement('div');
    b.className = 'banner error';
    const body = httpAuthError || t('auth.requiredBody');
    b.innerHTML = `<strong>${escapeHtml(t('auth.requiredTitle'))}:</strong> ${escapeHtml(body)}`;
    elBannerSlot.appendChild(b);
    return;
  }
  if (statusError) {
    const b = document.createElement('div');
    b.className = 'banner error';
    const msgSpan = document.createElement('span');
    msgSpan.className = 'banner-text';
    msgSpan.textContent = statusError;
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'banner-close';
    closeBtn.textContent = '×';
    closeBtn.setAttribute('aria-label', t('worktree.closePreview'));
    closeBtn.onclick = () => {
      statusError = '';
      statusErrorSource = '';
      updateBanners();
    };
    b.append(msgSpan, closeBtn);
    elBannerSlot.appendChild(b);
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
      if (currentRoom && ['created', 'paused', 'failed', 'rejected', 'verifying', 'running'].includes(stNorm)) {
        const room = currentRoom;
        const verifier = wf.verifier_seat || room.seat_configs.find((seat) =>
          seat.enabled && seat.handle !== wf.builder_seat && !wf.steps?.some((step) => step.seat === seat.handle))?.handle;
        const verify = stNorm === 'verifying';
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn';
        button.textContent = verify && verifier ? `${t('workflow.verify')} · @${verifier}` : t(verify ? 'workflow.verify' : 'workflow.resume');
        button.disabled = (verify && !verifier) || activeRuns.some((r) => r.status === 'running' && r.run_id === wf.driver_run_id);
        button.onclick = () => {
          button.disabled = true;
          void dispatch({action: 'workflow_action', subaction: verify ? 'verify' : 'resume', room_id: room.room_id,
            payload: {workflow_id: wf.workflow_id, verifier_seat: verifier}}).catch((err) => {
            button.disabled = false;
            handleActionError(err);
          });
        };
        pill.appendChild(button);
      }
      wfStrip.appendChild(pill);
    }
    elBannerSlot.appendChild(wfStrip);
  }

  // Compact Worktree status strip (P2-E2)
  if (roomWorktrees.length > 0 && currentRoom) {
    const wtRoomId = currentRoom.room_id;
    const wtBar = document.createElement('div');
    wtBar.className = 'worktree-bar';

    const row = document.createElement('div');
    row.className = 'worktree-row';

    const label = document.createElement('span');
    label.className = 'worktree-title';
    label.textContent = t('worktree.label');
    row.appendChild(label);

    for (const wt of roomWorktrees) {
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
        void dispatch({
          action: 'worktree_action',
          room_id: wtRoomId,
          subaction: 'preview_patch',
          seat_handle: wt.seat_handle,
        })
          .then((sc) => {
            const res = sc?.result || {};
            worktreePatchPreview = {
              room_id: wtRoomId,
              seat_handle: wt.seat_handle,
              base_commit: String(res.base_commit || wt.base_commit || ''),
              patch_sha256: String(res.patch_sha256 || wt.patch_sha256 || ''),
              can_apply: typeof res.can_apply === 'boolean' ? res.can_apply : undefined,
              diff_stat: String(res.diff_stat || wt.diff_stat || ''),
              diff_text: String(res.diff_text || wt.diff_text || ''),
              changed_files: Array.isArray(res.changed_files) ? res.changed_files : wt.changed_files,
            };
            lastBannerKey = '';
            updateBanners();
          })
          .catch(handleActionError)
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
      void dispatch({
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
        .catch(handleActionError)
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
          void dispatch({
            action: 'worktree_action', subaction: 'apply_patch', room_id: wtRoomId,
            seat_handle: activePreview.seat_handle,
            payload: { expected_base_commit: activePreview.base_commit, expected_patch_sha256: activePreview.patch_sha256 },
          }).catch(handleActionError).finally(() => {
            worktreePatchPreview = null;
            lastBannerKey = '';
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
        worktreePatchPreview = null;
        lastBannerKey = '';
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

    elBannerSlot.appendChild(wtBar);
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
          if (!currentRoom) return;
          btn.disabled = true;
          void dispatch({
            action: 'resolve_interaction',
            room_id: currentRoom.room_id,
            interaction_id: inter.interaction_id,
            seat_handle: inter.seat_handle,
            decision,
            expected_policy_hash: sc.policy_hash,
            expected_provider_request_id: sc.provider_request_id,
          })
            .then(() => showToast(t('interaction.resolvedToast')))
            .catch((err) => {
              btn.disabled = false;
              handleActionError(err);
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
        if (!currentRoom || !form.reportValidity()) return;
        const result = Object.fromEntries(Object.entries(answers).map(([id, value]) => [id, value()]).filter(([, value]) => value !== undefined));
        submitBtn.disabled = true;
        void dispatch({
          action: 'resolve_interaction',
          room_id: currentRoom.room_id,
          interaction_id: inter.interaction_id,
          seat_handle: inter.seat_handle,
          decision: 'submit',
          answers: result,
          expected_policy_hash: sc.policy_hash,
          expected_provider_request_id: sc.provider_request_id,
        })
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => { submitBtn.disabled = false; handleActionError(err); });
      };
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'btn';
      cancelBtn.textContent = t('interaction.cancelBtn');
      cancelBtn.onclick = () => {
        if (!currentRoom) return;
        cancelBtn.disabled = true;
        void dispatch({
          action: 'resolve_interaction',
          room_id: currentRoom.room_id,
          interaction_id: inter.interaction_id,
          seat_handle: inter.seat_handle,
          decision: 'cancel',
          expected_policy_hash: sc.policy_hash,
        })
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => {
            cancelBtn.disabled = false;
            handleActionError(err);
          });
      };
      form.onsubmit = (ev) => { ev.preventDefault(); submitBtn.click(); };
      actions.append(form, submitBtn, cancelBtn);
    }
    card.append(title, meta, actions);
    elBannerSlot.appendChild(card);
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
        if (!currentRoom) return;
        btn.disabled = true;
        const payloadArgs: Record<string, any> = {
          action: 'resolve_interaction',
          room_id: currentRoom.room_id,
          interaction_id: inter.interaction_id,
          decision,
        };
        if (expectedAnchorHash) payloadArgs.expected_workspace_anchor_hash = expectedAnchorHash;
        void dispatch(payloadArgs)
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => {
            btn.disabled = false;
            handleActionError(err);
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
    elBannerSlot.appendChild(card);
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
        if (!currentRoom) return;
        btn.disabled = true;
        const payloadArgs: Record<string, any> = {
          action: 'resolve_interaction',
          room_id: currentRoom.room_id,
          interaction_id: inter.interaction_id,
          seat_handle: inter.seat_handle,
          decision,
        };
        if (expectedGoalRevision !== undefined && expectedGoalRevision !== null) {
          payloadArgs.expected_goal_revision = Number(expectedGoalRevision);
        }
        if (expectedPolicyHash) payloadArgs.expected_policy_hash = String(expectedPolicyHash);
        void dispatch(payloadArgs)
          .then(() => showToast(t('interaction.resolvedToast')))
          .catch((err) => {
            btn.disabled = false;
            handleActionError(err);
          });
      };
      return btn;
    };

    actions.append(
      makeHandoverBtn('approve', t('interaction.approveBtn'), 'btn-primary'),
      makeHandoverBtn('deny', t('interaction.denyBtn'), 'btn-danger'),
    );

    card.append(title, objEl, kvRow, preview, actions);
    elBannerSlot.appendChild(card);
  }

  for (const inter of recoveryItems) {
    const card = document.createElement('div');
    card.className = 'banner recovery';
    const p = inter.payload || {};
    const sc = inter.scope || {};
    const title = document.createElement('div');
    title.innerHTML = `<strong>${escapeHtml(t('recovery.title', { seat: inter.seat_handle || 'codex' }))}</strong> · ${escapeHtml(String(p.objective || inter.goal_id || ''))}`;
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
        if (!currentRoom) return;
        btn.disabled = true;
        void dispatch({
          action: 'resolve_interaction',
          room_id: currentRoom.room_id,
          interaction_id: inter.interaction_id,
          decision,
          resume_now: decision === 'resume_from_checkpoint',
          expected_goal_revision: sc.goal_revision,
          expected_attempt_id: sc.attempt_id,
          expected_workspace_anchor_hash: sc.workspace_anchor_hash,
        })
          .then(() => showToast(t('recovery.resolvedToast')))
          .catch((err) => {
            btn.disabled = false;
            handleActionError(err);
          });
      };
      return btn;
    };

    actions.append(
      makeDecisionBtn('resume_from_checkpoint', t('recovery.resumeBtn'), 'primary'),
      makeDecisionBtn('discard_goal', t('recovery.discardBtn')),
    );
    card.append(title, meta, actions);
    elBannerSlot.appendChild(card);
  }
  if (latestDissent?.detected && Array.isArray(latestDissent.notes) && latestDissent.notes.length > 0) {
    const b = document.createElement('div');
    b.className = 'banner';
    b.innerHTML = `<strong>${escapeHtml(t('banner.notice'))}</strong> ${escapeHtml(latestDissent.notes.join(' · '))}`;
    elBannerSlot.appendChild(b);
  }
}

function getBusySeats(): Set<string> {
  const busy = new Set<string>();
  for (const r of activeRuns) {
    if (r.status !== 'running') continue;
    for (const [h, st] of Object.entries(r.seat_states || {})) {
      if (st.status === 'running' || st.status === 'streaming' || st.status === 'queued') {
        busy.add(h);
      }
    }
  }
  return busy;
}

function getSlashCatalog(): SlashCommandSpec[] {
  return catalog?.slashCommands || [];
}

function getSlashUnavailableHint(entry: SlashCommandSpec): string {
  if (entry.execution_kind === 'native_ui_only') {
    return entry.native_ui_hint || t('slash.exec.native_ui_only');
  }
  if (entry.unavailable_reason) return entry.unavailable_reason;
  if (entry.seat_capabilities) {
    const enabledHandles = currentRoom
      ? new Set(currentRoom.seat_configs.filter((s) => s.enabled).map((s) => s.handle))
      : null;
    for (const [handle, cap] of Object.entries(entry.seat_capabilities)) {
      if (enabledHandles && !enabledHandles.has(handle)) continue;
      if (cap && cap.available === false && cap.reason) return cap.reason;
    }
  }
  return entry.available === false ? t('slash.unavailable') : '';
}

function getSlashBlockedMessage(entry: SlashCommandSpec, mode: 'insert' | 'submit' = 'submit'): string | null {
  if (entry.execution_kind === 'native_ui_only') {
    return t('slash.nativeUiBlocked', { hint: entry.native_ui_hint || t('slash.exec.native_ui_only') });
  }
  if (entry.seat_capabilities && currentRoom) {
    const rawText = elComposerTa.value || '';
    const isGoalEntry = entry.name === 'goal' || entry.name.startsWith('goal ');
    const targetSource = isGoalEntry ? rawText.split('/')[0] : rawText;
    const { targets, isMention } = resolvePreviewTargets(targetSource, currentRoom.seat_configs);
    if (mode === 'insert' && !isMention) {
      if (targets.length > 0 && targets.every((s) => entry.seat_capabilities?.[s.handle]?.available === false)) {
        const denied = targets[0];
        return t('slash.unavailableBlocked', {
          reason: '@' + denied.handle + ' · ' + (entry.seat_capabilities[denied.handle]?.reason || t('slash.unavailable')),
        });
      }
    } else {
      if (entry.requires_single_seat && targets.length !== 1) {
        const sampleSeat =
          targets.find((s) => entry.seat_capabilities?.[s.handle]?.available !== false)?.handle ||
          currentRoom.seat_configs.find((s) => s.enabled)?.handle ||
          'codex';
        return t('slash.unavailableBlocked', {
          reason: `@${sampleSeat} /${entry.name} … (${targets.map((s) => '@' + s.handle).join(', ')})`,
        });
      }
      const denied = targets.find((s) => entry.seat_capabilities?.[s.handle]?.available === false);
      if (denied) {
        return t('slash.unavailableBlocked', {
          reason: '@' + denied.handle + ' · ' + (entry.seat_capabilities[denied.handle]?.reason || t('slash.unavailable')),
        });
      }
    }
  }
  if (entry.available === false) {
    return t('slash.unavailableBlocked', { reason: getSlashUnavailableHint(entry) || t('slash.unavailable') });
  }
  return null;
}

function parseLeadingSlashQuery(text: string): { prefix: string; query: string } | null {
  // Match `/` at start OR right after one or more `@mention ` tokens, before a second space completes args.
  const m = text.match(
    /^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)\/([a-z0-9_:-]*(?:\s+[a-z0-9_:-]*)?)$/i,
  );
  if (!m) return null;
  const query = m[2];
  // Once user typed `/goal something` (where something is not a prefix of a multi-word command), hide popup so Enter sends!
  if (query.includes(' ')) {
    const lower = query.toLowerCase();
    const anyMulti = getSlashCatalog().some((c) => c.name.includes(' ') && c.name.toLowerCase().startsWith(lower));
    if (!anyMulti) return null;
  }
  return { prefix: m[1], query };
}

function detectActiveSlash(text: string): { cmd: string; sub: string } | null {
  const m = text
    .trim()
    .match(/^(?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*\/([a-z][a-z0-9_:-]*)(?:\s+([\s\S]*))?$/i);
  if (!m) return null;
  const cmd = m[1].toLowerCase();
  const rest = (m[2] || '').trim();
  if (cmd === 'plan' && /^(on|off)$/i.test(rest)) return { cmd, sub: rest.toLowerCase() };
  if (cmd === 'goal') {
    if (!rest || rest.toLowerCase() === 'status') return { cmd, sub: 'status' };
    const head = rest.split(/\s+/, 1)[0].toLowerCase();
    if (head === '--') return { cmd, sub: '' };
    if (head === 'clear' && rest.toLowerCase() === 'clear') return { cmd, sub: 'clear' };
    if (head === 'pause' && rest.toLowerCase() === 'pause') return { cmd, sub: 'pause' };
    if (head === 'resume') return { cmd, sub: 'resume' };
    if (head === 'budget') return { cmd, sub: 'budget' };
    return { cmd, sub: '' };
  }
  return { cmd, sub: '' };
}

function closeSlashPopup(): void {
  slashPopupOpen = false;
  slashMatches = [];
  if (elSlashPopup) {
    elSlashPopup.style.display = 'none';
    elSlashPopup.innerHTML = '';
  }
}

function applySlashChoice(entry: SlashCommandSpec): void {
  const blockedMsg = getSlashBlockedMessage(entry, 'insert');
  if (blockedMsg) {
    closeSlashPopup();
    statusError = blockedMsg;
    statusErrorSource = 'action';
    updateBanners();
    showToast(blockedMsg);
    elComposerTa.focus();
    return;
  }
  const val = elComposerTa.value;
  const parsed = parseLeadingSlashQuery(val);
  let prefix =
    parsed ? parsed.prefix : val.match(/^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/)?.[1] || '';
  if (entry.requires_single_seat && !prefix.trim() && currentRoom) {
    const enabledSeats = currentRoom.seat_configs.filter((s) => s.enabled);
    if (enabledSeats.length > 1) {
      const compat = enabledSeats.filter((s) => entry.seat_capabilities?.[s.handle]?.available !== false);
      const preferred =
        compat.find((s) => entry.seat_capabilities?.[s.handle]?.execution_kind === 'native') ||
        compat[0] ||
        enabledSeats[0];
      if (preferred) prefix = `@${preferred.handle} `;
    }
  }
  const rest = parsed ? '' : val.slice(parsed ? 0 : (val.match(/^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/)?.[1] || '').length).replace(/^\/\S*\s*/, '');
  elComposerTa.value = `${prefix}${entry.insert}${rest}`;
  closeSlashPopup();
  elComposerTa.focus();
  updateRoutePreview();
}

function slashProviderBadgeClass(badge: string): string {
  const low = badge.toLowerCase();
  if (low.includes('agy') || low.includes('antigravity')) return ' agy';
  if (low.includes('codex')) return ' codex';
  if (low.includes('claude')) return ' claude';
  if (low.includes('opencode')) return ' opencode';
  if (low.includes('acp')) return ' acp';
  if (low === 'pi' || low.startsWith('pi ')) return ' pi';
  return '';
}

function updateSlashSelection(prevIdx: number): void {
  const children = elSlashPopup.children;
  if (prevIdx >= 0 && prevIdx < children.length) {
    children[prevIdx].classList.remove('selected');
  }
  const nextEl = children[slashSelectedIndex] as HTMLElement | undefined;
  if (nextEl) {
    nextEl.classList.add('selected');
    nextEl.scrollIntoView({ block: 'nearest' });
  }
}

function renderSlashPopup(): void {
  if (!slashPopupOpen || slashMatches.length === 0) {
    elSlashPopup.style.display = 'none';
    elSlashPopup.innerHTML = '';
    return;
  }
  elSlashPopup.innerHTML = '';
  elSlashPopup.style.display = 'flex';
  const frag = document.createDocumentFragment();
  let selectedEl: HTMLButtonElement | null = null;

  slashMatches.forEach((entry, idx) => {
    const isNativeUiOnly = entry.execution_kind === 'native_ui_only';
    const isUnavailable = Boolean(getSlashBlockedMessage(entry, 'insert'));
    const isMixedUnavail = Boolean(entry.mixed_or_unavailable);

    const row = document.createElement('button');
    row.type = 'button';
    row.className = `slash-item${idx === slashSelectedIndex ? ' selected' : ''}${
      isNativeUiOnly ? ' native-ui-only' : ''
    }${isUnavailable ? ' unavailable' : ''}`;
    if (isUnavailable) row.setAttribute('aria-disabled', 'true');
    row.onmousedown = (e) => {
      e.preventDefault();
      applySlashChoice(entry);
    };

    const top = document.createElement('div');
    top.className = 'slash-item-top';
    const cmdSpan = document.createElement('span');
    cmdSpan.className = 'slash-usage';
    cmdSpan.textContent = entry.usage;
    top.appendChild(cmdSpan);

    const execKind = String(entry.execution_kind || '').trim();
    const execLabel = String(entry.execution_kind_label || localizedExecutionKind(execKind) || '').trim();
    if (execKind || execLabel) {
      const eb = document.createElement('span');
      const cssKind = execKind.replace(/[^a-z0-9_-]+/gi, '-').replace(/_/g, '-');
      eb.className = `slash-exec-badge${cssKind ? ` exec-${cssKind}` : ''}`;
      eb.textContent = execLabel || execKind;
      top.appendChild(eb);
    }

    const origin = String(entry.origin || '').trim();
    if (origin && origin !== 'builtin') {
      const ob = document.createElement('span');
      ob.className = 'slash-origin-badge';
      ob.textContent = origin;
      top.appendChild(ob);
    }

    if (entry.collision && entry.shadowed_builtin) {
      const cb = document.createElement('span');
      cb.className = 'slash-collision-badge';
      cb.textContent = `≠ /${entry.shadowed_builtin}`;
      cb.title = t('slash.collisionHint', { name: entry.shadowed_builtin });
      top.appendChild(cb);
    }

    for (const badge of entry.badges || []) {
      if (!badge || badge === execLabel || badge === origin) continue;
      const b = document.createElement('span');
      b.className = `slash-badge${slashProviderBadgeClass(badge)}`;
      b.textContent = badge;
      top.appendChild(b);
    }

    const desc = document.createElement('div');
    desc.className = 'slash-desc';
    desc.textContent = entry.description;

    row.append(top, desc);

    const hintText = isUnavailable || isMixedUnavail ? getSlashUnavailableHint(entry) : '';
    if (hintText) {
      const hint = document.createElement('div');
      hint.className = 'slash-hint';
      hint.textContent = `⚠ ${hintText}`;
      row.appendChild(hint);
    }

    if (idx === slashSelectedIndex) selectedEl = row;
    frag.appendChild(row);
  });

  elSlashPopup.appendChild(frag);
  if (selectedEl) {
    (selectedEl as HTMLButtonElement).scrollIntoView({ block: 'nearest' });
  }
}

function updateSlashPopup(forceOpen = false): void {
  const parsed = parseLeadingSlashQuery(elComposerTa.value);
  if (!parsed && !forceOpen) {
    closeSlashPopup();
    return;
  }
  const q = (parsed?.query || '').trim().toLowerCase();
  const all = getSlashCatalog();
  slashMatches = q
    ? all.filter(
        (c) =>
          c.name.toLowerCase().includes(q) ||
          c.usage.toLowerCase().includes(q) ||
          c.description.toLowerCase().includes(q) ||
          String(c.origin || '')
            .toLowerCase()
            .includes(q),
      )
    : all;
  if (slashMatches.length === 0) {
    closeSlashPopup();
    return;
  }
  slashSelectedIndex = Math.min(slashSelectedIndex, slashMatches.length - 1);
  slashPopupOpen = true;
  renderSlashPopup();
}

const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

async function handleAttachmentFileSelected(file: File): Promise<void> {
  if (!currentRoom) return;
  if (file.size > MAX_ATTACHMENT_BYTES) {
    showToast(t('attachment.tooLarge'));
    return;
  }
  const roomId = currentRoom.room_id;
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
    const uploaded = await dispatch({
      action: 'upload_attachment',
      room_id: roomId,
      filename: file.name || undefined,
      mime_type: file.type || undefined,
      base64_data: base64Data,
    });
    const uploadedId = uploaded?.attachment?.attachment_id || uploaded?.attachment_id;
    if (uploadedId) {
      const selected = draftAttachments.get(roomId) || new Set<string>();
      selected.add(uploadedId);
      draftAttachments.set(roomId, selected);
      updateAttachmentBar();
    }
    showToast(t('attachment.uploadedToast', { name: file.name || uploaded?.attachment?.filename || 'attachment' }));
  } catch (err: any) {
    handleActionError(err);
  }
}

function updateAttachmentBar(): void {
  if (!elAttachmentBar) return;
  const roomId = currentRoom?.room_id || '';
  const key = JSON.stringify({
    loc: getLocale(),
    roomId,
    selected: Array.from(draftAttachments.get(roomId) || []),
    items: roomAttachments.map((a) => [a.attachment_id, a.filename, a.size_bytes, (a.preview || '').length]),
  });
  if (key === lastAttachmentKey) return;
  lastAttachmentKey = key;

  elAttachmentBar.innerHTML = '';
  if (roomAttachments.length === 0 || !roomId) {
    elAttachmentBar.style.display = 'none';
    return;
  }
  elAttachmentBar.style.display = 'flex';

  for (const att of roomAttachments) {
    const chip = document.createElement('div');
    chip.className = 'attachment-chip';

    const nameEl = document.createElement('span');
    nameEl.className = 'attachment-name';
    nameEl.textContent = att.filename;
    nameEl.title = `${att.filename} (${att.mime_type || 'file'})`;

    const sizeEl = document.createElement('span');
    sizeEl.className = 'attachment-size';
    sizeEl.textContent = formatBytes(att.size_bytes);

    const include = document.createElement('input');
    include.type = 'checkbox';
    include.checked = draftAttachments.get(roomId)?.has(att.attachment_id) || false;
    include.title = t('attachment.include', { name: att.filename });
    include.setAttribute('aria-label', include.title);
    include.onchange = () => {
      const selected = draftAttachments.get(roomId) || new Set<string>();
      if (include.checked) selected.add(att.attachment_id);
      else selected.delete(att.attachment_id);
      draftAttachments.set(roomId, selected);
    };
    chip.append(include, nameEl, sizeEl);

    const previewStr = String(att.preview || '').replace(/\s+/g, ' ').trim();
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
      void dispatch({
        action: 'delete_attachment',
        room_id: roomId,
        attachment_id: att.attachment_id,
      })
        .then(() => {
          draftAttachments.get(roomId)?.delete(att.attachment_id);
          showToast(t('attachment.deletedToast'));
        })
        .catch((err) => {
          delBtn.disabled = false;
          handleActionError(err);
        });
    };
    chip.appendChild(delBtn);

    elAttachmentBar.appendChild(chip);
  }
}

let lastRoutePreviewText = '';
function updateRoutePreview(): void {
  if (!currentRoom) return;
  const raw = elComposerTa.value;
  const activeSlash = detectActiveSlash(raw);
  const isGoal = activeSlash?.cmd === 'goal';
  const targetSource = isGoal ? raw.split('/')[0] : raw;
  const { targets, isMention } = resolvePreviewTargets(targetSource, currentRoom.seat_configs);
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
    } else {
      slashTag = `⚡ /${activeSlash.cmd} · `;
    }
  }
  const base = isMention
    ? t('composer.routeTargeted', { slashTag, names })
    : t('composer.routeGroup', { slashTag, names });
  const matchedSlash = activeSlash
    ? getSlashCatalog().find((c) => c.name === `${activeSlash.cmd} ${activeSlash.sub}`) ||
      getSlashCatalog().find((c) => c.name === activeSlash.cmd)
    : undefined;
  let singleSeatHint = '';
  if (activeSlash && matchedSlash?.requires_single_seat && targets.length !== 1) {
    const afterSlash = raw.includes('/') ? raw.slice(raw.indexOf('/')) : '';
    const trailingMention = afterSlash.match(/@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})/);
    const seatHint = trailingMention ? `@${trailingMention[1]}` : '@seat';
    singleSeatHint = ` · ⚠ ${seatHint} /${activeSlash.cmd} …`;
  }
  const nextText =
    busyTargets.length > 0
      ? `${base}${singleSeatHint}${t('composer.routeBusySuffix', { busy: busyTargets.join(', ') })}`
      : `${base}${singleSeatHint}`;
  if (nextText !== lastRoutePreviewText) {
    lastRoutePreviewText = nextText;
    elRoutePreview.textContent = nextText;
  }
}

function updateMentionBar(): void {
  if (!currentRoom) return;
  const room = currentRoom;
  const key = JSON.stringify({
    loc: getLocale(),
    seats: room.seat_configs.map((c) => [c.handle, c.model, c.profile, c.enabled]),
  });
  if (key === lastMentionKey) {
    updateRoutePreview();
    return;
  }
  lastMentionKey = key;

  elMentionBar.innerHTML = '';
  const insertMention = (token: string) => {
    const cur = elComposerTa.value;
    const activeSlash = detectActiveSlash(cur);
    const matchedSlash = activeSlash
      ? getSlashCatalog().find((c) => c.name === `${activeSlash.cmd} ${activeSlash.sub}`) ||
        getSlashCatalog().find((c) => c.name === activeSlash.cmd)
      : undefined;
    if (matchedSlash?.requires_single_seat) {
      const stripped = cur.replace(/^(@[A-Za-z0-9\u4e00-\u9fff._-]+\s+)+/, '');
      elComposerTa.value = `${token} ${stripped}`;
    } else if (!cur.trimStart().toLowerCase().startsWith(`${token.toLowerCase()} `)) {
      elComposerTa.value = `${token} ${cur}`;
    }
    elComposerTa.focus();
    updateRoutePreview();
  };

  const slashChip = document.createElement('button');
  slashChip.type = 'button';
  slashChip.className = 'mention-chip slash-chip';
  slashChip.textContent = t('composer.commandsChip');
  slashChip.title = t('composer.commandsTitle');
  slashChip.onclick = () => {
    if (slashPopupOpen) {
      closeSlashPopup();
    } else {
      const cur = elComposerTa.value;
      if (!parseLeadingSlashQuery(cur)) {
        const prefix =
          cur.match(/^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/)?.[1] || '';
        const rest = cur.slice(prefix.length);
        if (!rest.startsWith('/')) {
          elComposerTa.value = rest.trim() ? `${prefix}/ ${rest}` : `${prefix}/`;
        }
      }
      elComposerTa.focus();
      updateSlashPopup(true);
    }
  };
  elMentionBar.appendChild(slashChip);

  const attachChip = document.createElement('button');
  attachChip.type = 'button';
  attachChip.className = 'mention-chip attach-chip';
  attachChip.textContent = t('composer.attachChip');
  attachChip.title = t('composer.attachTitle');
  attachChip.onclick = () => elAttachInput.click();
  elMentionBar.appendChild(attachChip);

  const allChip = document.createElement('button');
  allChip.type = 'button';
  allChip.className = 'mention-chip';
  allChip.textContent = t('composer.allChip');
  allChip.onclick = () => {
    elComposerTa.value = elComposerTa.value.replace(/^(@[A-Za-z0-9\u4e00-\u9fff._-]+\s+)+/, '');
    elComposerTa.focus();
    updateRoutePreview();
  };
  elMentionBar.appendChild(allChip);

  for (const cfg of room.seat_configs) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'mention-chip';
    chip.textContent = `@${cfg.handle} (${shortModelTag(cfg)})`;
    chip.onclick = () => insertMention(`@${cfg.handle}`);
    elMentionBar.appendChild(chip);
  }

  elMentionBar.appendChild(elRoutePreview);
  updateRoutePreview();
}

function updateComposerActions(): void {
  if (!currentRoom) return;
  const isRunning = activeRuns.some((r) => r.status === 'running');
  if (!isRunning) stoppingRooms.delete(currentRoom.room_id);
  const hasEvents = allEvents.length > 0;
  const stopping = stopRequestedAt > 0 || stoppingRooms.has(currentRoom.room_id);
  const key = `${getLocale()}:${dispatching}:${isRunning}:${hasEvents}:${currentRoom.room_id}:${stopping}`;
  if (key === lastActionKey) return;
  lastActionKey = key;

  const roomId = currentRoom.room_id;
  elComposerActions.innerHTML = '';

  const sendBtn = document.createElement('button');
  sendBtn.className = 'btn btn-primary';
  sendBtn.disabled = dispatching;
  sendBtn.textContent = dispatching ? t('composer.sending') : t('composer.send');
  sendBtn.onclick = () => void handleSend();
  elComposerActions.appendChild(sendBtn);

  if (isRunning) {
    const stopBtn = document.createElement('button');
    stopBtn.className = 'btn btn-danger';
    stopBtn.textContent = stopping ? t('composer.stopping') : t('composer.stop');
    stopBtn.disabled = stopping;
    stopBtn.onclick = () => void requestStop(roomId);
    elComposerActions.appendChild(stopBtn);
  } else if (hasEvents) {
    const discBtn = document.createElement('button');
    discBtn.className = 'btn';
    discBtn.title = t('composer.discussTitle');
    discBtn.textContent = t('composer.discuss');
    discBtn.onclick = () => void handleDiscuss();
    elComposerActions.appendChild(discBtn);
  }
}

// ---- Zone 1: APPEND-ONLY Committed History (NEVER destroys existing message DOM!) ----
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
      head.append(dot, sp);

      const badge = document.createElement('span');
      badge.className = 'pill warn';
      badge.textContent = hasPartial ? t('msg.partialCheckpoint') : t('msg.terminalErrorNotice');
      head.appendChild(badge);

      const model = String(ev.metadata?.model || cfg?.model || '');
      if (model) {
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
  head.append(dot, sp);

  if (ev.kind === 'decision') {
    const dp = document.createElement('span');
    dp.className = 'pill decision';
    dp.textContent = t('msg.decisionBadge');
    head.appendChild(dp);
  }
  const model = String(ev.metadata?.model || cfg?.model || '');
  if (model) {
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

  if ((ev.kind === 'proposal' || ev.kind === 'critique') && ev.author_seat !== 'user') {
    const decBtn = document.createElement('button');
    decBtn.type = 'button';
    decBtn.className = 'msg-decision-btn';
    decBtn.textContent = t('msg.recordDecisionBtn');
    decBtn.title = t('msg.recordDecisionTitle');
    // Extract compact strings up front so the click closure does not pin the full ConcileEvent.
    const decisionRoomId = ev.room_id;
    const compact = ev.content.slice(0, 600).replace(/\s+/g, ' ').trim();
    const summary = compact.length > 280 ? `${compact.slice(0, 280)}…` : compact;
    const decisionPrompt = `@${ev.author_seat}: ${summary}`;
    decBtn.onclick = () => {
      decBtn.disabled = true;
      void dispatch({
        action: 'record_decision',
        room_id: decisionRoomId,
        prompt: decisionPrompt,
      })
        .then(() => showToast(t('msg.decisionRecordedToast')))
        .catch(handleActionError)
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
  body.innerHTML = renderMarkdownHtml(ev.content, false);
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

function appendCommittedEvents(newEvents: ConcileEvent[], room: Room): void {
  if (newEvents.length === 0) return;
  const seatByHandle = new Map(room.seat_configs.map((c) => [c.handle, c]));
  const frag = document.createDocumentFragment();
  let fragHasNodes = false;
  for (const ev of newEvents) {
    if (renderedEventSeqs.has(ev.seq)) continue;
    renderedEventSeqs.add(ev.seq);
    if (ev.author_seat === 'user' && ev.kind === 'question' && pendingUserBubbles.length > 0) {
      const idx = pendingUserBubbles.findIndex((p) => p.text === ev.content.trim());
      if (idx >= 0) {
        pendingUserBubbles[idx].el.remove();
        pendingUserBubbles.splice(idx, 1);
      }
    }
    const node = createCommittedNode(ev, seatByHandle);

    if (room.layout === 'split' && ev.round_id && ev.author_seat !== 'user' && ev.kind !== 'system_note') {
      let grid = splitGridsByRound.get(ev.round_id);
      if (!grid) {
        grid = document.createElement('div');
        grid.className = 'split-grid';
        splitGridsByRound.set(ev.round_id, grid);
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
    elHistoryZone.appendChild(frag);
  }
}

function resetHistoryDOM(): void {
  elHistoryZone.innerHTML = '';
  renderedEventSeqs.clear();
  splitGridsByRound.clear();
  pendingUserBubbles.length = 0;
}

// ---- Optimistic UI helpers ----
function addPendingUserBubble(text: string): HTMLElement {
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
  elHistoryZone.appendChild(u);
  pendingUserBubbles.push({ text: text.trim(), el: u });
  updateEmptyStateFlag(true);
  return u;
}

function removePendingUserBubble(el: HTMLElement): void {
  const idx = pendingUserBubbles.findIndex((p) => p.el === el);
  if (idx >= 0) pendingUserBubbles.splice(idx, 1);
  el.remove();
}

function relayoutHistory(room: Room): void {
  lastRenderedLayout = room.layout;
  resetHistoryDOM();
  appendCommittedEvents(allEvents, room);
  reconcileLiveZone(room);
}

/** Patch a room locally (sidebar/header/provider panel) before the server confirms. */
function optimisticRoomPatch(roomId: string, patch: Partial<Room>): void {
  allRooms = allRooms.map((r) => (r.room_id === roomId ? { ...r, ...patch } : r));
  if (currentRoom && currentRoom.room_id === roomId) {
    const layoutBefore = currentRoom.layout;
    currentRoom = { ...currentRoom, ...patch };
    if (patch.layout && patch.layout !== layoutBefore) relayoutHistory(currentRoom);
  }
  roomsHash = '';
  lastSidebarKey = '';
  updateSidebar();
  updateHeader();
  updateProviderPanel();
  updateMentionBar();
}

function handleActionError(err: any): void {
  statusError = String(err?.message || err);
  statusErrorSource = 'action';
  updateBanners();
  // Re-sync with the server so optimistic state never sticks after a failure.
  void fetchState(desiredRoomId || currentRoom?.room_id, true);
}

function setRoomFlags(roomId: string, flags: { pinned?: boolean; unread?: boolean; archived?: boolean }): Promise<boolean> {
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

function setRoomLayout(roomId: string, layout: 'stream' | 'split'): Promise<any> {
  optimisticRoomPatch(roomId, { layout });
  return dispatch({ action: 'update_room', room_id: roomId, layout }).catch(handleActionError);
}

function requestStop(roomId: string): Promise<any> {
  stopRequestedAt = Date.now();
  stoppingRooms.add(roomId);
  if (currentRoom?.room_id === roomId) {
    for (const refs of liveCards.values()) {
      refs.statusPill.textContent = t('msg.statusStopping');
      refs.card.classList.add('stopping');
      refs.seatStopBtn.disabled = true;
    }
    lastActionKey = '';
    updateComposerActions();
  }
  return dispatch({ action: 'stop_run', room_id: roomId })
    .then((sc) => {
      showToast(t('toast.stopped'));
      if (currentRoom?.room_id === roomId && activeRuns.some((r) => r.status === 'running')) {
        window.setTimeout(() => {
          if (currentRoom?.room_id === roomId) void fetchState(roomId);
        }, 350);
      }
      return sc;
    })
    .catch((err) => {
      stoppingRooms.delete(roomId);
      if (currentRoom?.room_id === roomId) {
        for (const refs of liveCards.values()) {
          refs.card.classList.remove('stopping');
          refs.seatStopBtn.disabled = false;
          if (refs.lastStatus) refs.statusPill.textContent = localizedSeatStatus(refs.lastStatus);
        }
      }
      handleActionError(err);
    })
    .finally(() => {
      stopRequestedAt = 0;
      if (currentRoom?.room_id !== roomId || !activeRuns.some((r) => r.status === 'running')) {
        stoppingRooms.delete(roomId);
      }
      lastActionKey = '';
      updateComposerActions();
    });
}

function switchRoom(roomId: string): void {
  if (!roomId) return;
  if (roomId === currentRoom?.room_id && roomId === desiredRoomId) return;
  desiredRoomId = roomId;
  // Instant feedback: highlight target row + clear transcript while the snapshot loads.
  for (const el of Array.from(elRoomList.querySelectorAll<HTMLElement>('.room-item[data-room-id]'))) {
    el.classList.toggle('active', el.dataset.roomId === roomId);
  }
  elCanvas.classList.add('loading');
  void fetchState(roomId, true);
}

// ---- Zone 2: KEYED IN-PLACE Live Streaming Cards (O(1) updates, zero DOM churn) ----
function createLiveCard(handle: string, st: SeatRunState, roomId: string, runId: string): LiveCardRefs {
  const prov = st.provider || handle;
  const card = document.createElement('div');
  card.className = `msg-card streaming ${providerClass(prov, handle)}`;

  const head = document.createElement('div');
  head.className = 'msg-head';

  const dot = document.createElement('span');
  dot.className = `dot ${providerClass(prov, handle)} live`;
  const sp = document.createElement('span');
  sp.className = 'speaker';
  sp.textContent = `@${handle}`;
  head.append(dot, sp);

  if (st.model) {
    const mp = document.createElement('span');
    mp.className = 'pill';
    mp.textContent = st.model;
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
    stoppingSeats.add(stopKey);
    seatStopBtn.disabled = true;
    statusPill.textContent = t('msg.statusStopping');
    card.classList.add('stopping');
    void dispatch({ action: 'stop_run', room_id: roomId, run_id: refs.runId, seat_handle: handle })
      .then(() => {
        showToast(t('toast.stopped'));
        window.setTimeout(() => {
          if (currentRoom?.room_id === roomId) void fetchState(roomId);
        }, 350);
      })
      .catch((err) => {
        stoppingSeats.delete(stopKey);
        seatStopBtn.disabled = false;
        card.classList.remove('stopping');
        statusPill.textContent = localizedSeatStatus(refs.lastStatus || st.status);
        handleActionError(err);
      });
  };
  head.appendChild(seatStopBtn);
  card.appendChild(head);

  const activityEl = document.createElement('div');
  activityEl.className = 'activity-line';
  activityEl.style.display = 'none';
  card.appendChild(activityEl);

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

  const errorEl = document.createElement('div');
  errorEl.style.color = 'var(--color-text-danger, #cf222e)';
  errorEl.style.display = 'none';
  card.appendChild(errorEl);

  const placeholderEl = document.createElement('div');
  placeholderEl.innerHTML = `<em>${escapeHtml(t('msg.placeholderWorking'))}</em>`;
  card.appendChild(placeholderEl);

  const refs: LiveCardRefs = {
    card,
    statusPill,
    seatStopBtn,
    activityEl,
    thinkingDetails,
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
    lastActivity: '',
    thinkingDirty: false,
  };

  thinkingDetails.addEventListener('toggle', () => {
    if (thinkingDetails.open && refs.thinkingDirty) {
      refs.thinkingBody.textContent = refs.lastThinking;
      refs.thinkingDirty = false;
    }
  });

  if (['codex', 'pi', 'opencode', 'acp', 'hermes_acp'].includes(prov)) {
    const steerRow = document.createElement('div');
    steerRow.className = 'steer-row';
    const inp = document.createElement('input');
    inp.placeholder = t('msg.steerPlaceholder');
    const sendSteer = () => {
      const txt = inp.value.trim();
      if (!txt) return;
      inp.value = '';
      const payload: Record<string, any> = {
        action: 'steer_seat',
        room_id: roomId,
        seat_handle: handle,
        run_id: refs.runId,
        prompt: txt,
      };
      if (prov === 'codex') payload.expected_turn_id = refs.lastTurnId;
      void dispatch(payload).catch((err) => {
        if (!inp.value) inp.value = txt;
        handleActionError(err);
      });
    };
    inp.onkeydown = (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        sendSteer();
      }
    };
    const btn = document.createElement('button');
    btn.className = 'btn';
    btn.textContent = t('msg.steerBtn');
    btn.onclick = sendSteer;
    steerRow.append(inp, btn);
    card.appendChild(steerRow);
    refs.steerRow = steerRow;
  }

  return refs;
}

function reconcileLiveZone(room: Room): void {
  const liveCls = room.layout === 'split' ? 'live-zone split' : 'live-zone';
  if (elLiveZone.className !== liveCls) elLiveZone.className = liveCls;

  const pendingEntries: Array<{ key: string; runId: string; handle: string; st: SeatRunState }> = [];
  for (const run of activeRuns) {
    if (run.status !== 'running') continue;
    for (const [handle, st] of Object.entries(run.seat_states || {})) {
      if (st.status !== 'completed') {
        pendingEntries.push({ key: `${run.run_id}:${handle}`, runId: run.run_id, handle, st });
      }
    }
  }

  const activeKeys = new Set(pendingEntries.map((e) => e.key));

  // Remove cards for seats that finished (their committed event is already appended above!)
  for (const [key, refs] of liveCards.entries()) {
    if (!activeKeys.has(key)) {
      refs.card.remove();
      liveCards.delete(key);
      stoppingSeats.delete(key);
    }
  }
  if (!activeRuns.some((r) => r.status === 'running')) {
    stoppingRooms.delete(room.room_id);
  }

  // Create or patch active / queued streaming cards in-place
  for (const { key, runId, handle, st } of pendingEntries) {
    let refs = liveCards.get(key);
    if (!refs) {
      refs = createLiveCard(handle, st, room.room_id, runId);
      liveCards.set(key, refs);
      elLiveZone.appendChild(refs.card);
    }
    refs.lastTurnId = st.turn_id || refs.lastTurnId;
    const isStopping = stoppingSeats.has(key) || stoppingRooms.has(room.room_id);
    const effectiveStatusKey = isStopping ? `${st.status}:stopping` : st.status;

    if (effectiveStatusKey !== refs.lastStatus) {
      refs.lastStatus = effectiveStatusKey;
      if (isStopping && (st.status === 'queued' || st.status === 'running' || st.status === 'streaming')) {
        refs.statusPill.textContent = t('msg.statusStopping');
        refs.card.classList.add('stopping');
        refs.seatStopBtn.disabled = true;
      } else {
        stoppingSeats.delete(key);
        refs.statusPill.textContent = localizedSeatStatus(st.status);
        refs.card.classList.remove('stopping');
        refs.seatStopBtn.disabled = false;
      }
      refs.seatStopBtn.style.display =
        st.status === 'queued' || st.status === 'running' || st.status === 'streaming' ? '' : 'none';
    }

    const act = st.activity || '';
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
    if (think !== refs.lastThinking) {
      const wasEmpty = !refs.lastThinking;
      refs.lastThinking = think;
      if (think) {
        refs.thinkingDetails.style.display = 'block';
        if (wasEmpty && !st.partial_text) refs.thinkingDetails.open = true;
        if (refs.thinkingDetails.open) {
          refs.thinkingBody.textContent = think;
          refs.thinkingDirty = false;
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

    const phMode = st.status === 'queued' ? 'queued' : 'working';
    if (refs.placeholderEl.dataset.mode !== phMode) {
      refs.placeholderEl.dataset.mode = phMode;
      refs.placeholderEl.innerHTML =
        phMode === 'queued'
          ? `<em>${escapeHtml(t('msg.placeholderQueued'))}</em>`
          : `<em>${escapeHtml(t('msg.placeholderWorking'))}</em>`;
    }
    const phDisplay = !txt && !err && !(phMode === 'queued' && act) ? 'block' : 'none';
    if (refs.placeholderEl.style.display !== phDisplay) refs.placeholderEl.style.display = phDisplay;
    if (refs.steerRow) {
      const steerDisp = st.status === 'running' || st.status === 'streaming' ? 'flex' : 'none';
      if (refs.steerRow.style.display !== steerDisp) refs.steerRow.style.display = steerDisp;
    }
  }
}

function updateEmptyStateFlag(hasPending = pendingUserBubbles.length > 0): void {
  const showEmpty = allEvents.length === 0 && !hasPending && !activeRuns.some((r) => r.status === 'running');
  const display = showEmpty ? 'block' : 'none';
  if (elEmptyZone.style.display !== display) elEmptyZone.style.display = display;
}

function updateEmptyState(): void {
  updateEmptyStateFlag();
}

// ---- Snapshot Application ----
function applySnapshot(next: any, source: 'poll' | 'other' = 'other'): void {
  if (!next || !next.room || !Array.isArray(next.events) || next.unchanged) return;
  mountShell();

  // Sync persisted DB locale across hosts (unless user explicitly forced ?lang= in URL).
  const dbLoc = normalizeLocale(next.locale);
  if (dbLoc && !urlForcedLocale) {
    localeSyncedFromDb = true;
    if (dbLoc !== getLocale()) {
      setLocale(dbLoc, true);
      updateShellLocale();
      lastSidebarKey = '';
      lastHeaderKey = '';
      lastProviderKey = '';
      lastBannerKey = '';
      lastMentionKey = '';
      lastAttachmentKey = '';
      lastActionKey = '';
      for (const refs of liveCards.values()) refs.card.remove();
      liveCards.clear();
      if (currentRoom) relayoutHistory(currentRoom);
    }
  }

  const snap = next as Snapshot;
  const room = snap.room;
  const roomChanged = room.room_id !== lastRenderedRoomId;
  const layoutChanged = !roomChanged && room.layout !== lastRenderedLayout;
  desiredRoomId = room.room_id;
  if (elCanvas.classList.contains('loading')) elCanvas.classList.remove('loading');
  if (source === 'poll') {
    stateVersion = typeof next.state_version === 'string' ? next.state_version : '';
    if (stateVersion) serverSupportsVersion = true;
    if (Array.isArray(next.rooms) && typeof next.rooms_hash === 'string') roomsHash = next.rooms_hash;
    if (Array.isArray(next.runs) && typeof (next as any).runs_hash === 'string') runsHash = (next as any).runs_hash;
  } else {
    // Dispatch/tool-result snapshots carry no cursor token: next poll re-syncs version + rooms + runs.
    stateVersion = '';
    roomsHash = '';
    runsHash = '';
  }

  currentRoom = room;
  allRooms = snap.rooms || allRooms;
  effectiveSeatPolicies = snap.effective_seat_policies || {};
  pendingInteractions = Array.isArray(snap.pending_interactions) ? snap.pending_interactions : [];
  if (Array.isArray(snap.attachments)) roomAttachments = snap.attachments;
  else if (roomChanged) roomAttachments = [];
  if (Array.isArray(snap.workflows)) roomWorkflows = snap.workflows;
  else if (roomChanged) roomWorkflows = [];
  if (Array.isArray(snap.worktrees)) roomWorktrees = snap.worktrees;
  else if (roomChanged) roomWorktrees = [];
  if (roomChanged) worktreePatchPreview = null;
  if (Array.isArray(snap.runs)) latestRuns = snap.runs;
  else if (roomChanged) latestRuns = [];
  activeRun = snap.active_run || null;
  activeRuns = Array.isArray(snap.active_runs)
    ? snap.active_runs
    : activeRun
      ? [activeRun]
      : [];

  if (roomChanged) {
    lastRenderedRoomId = room.room_id;
    lastRenderedLayout = room.layout;
    allEvents = [...snap.events];
    lastEventSeq = allEvents.length > 0 ? allEvents[allEvents.length - 1].seq : 0;
    resetHistoryDOM();
    for (const refs of liveCards.values()) refs.card.remove();
    liveCards.clear();
    stoppingSeats.clear();
    runsHash = Array.isArray(snap.runs) && typeof (next as any).runs_hash === 'string' ? (next as any).runs_hash : '';
    scrollCtrl?.setFollowing(true);
    appendCommittedEvents(allEvents, room);
  } else if (layoutChanged) {
    lastRenderedLayout = room.layout;
    // Merge any fresh events first, then re-layout history cleanly once.
    if (snap.incremental) {
      for (const ev of snap.events) {
        if (ev.seq > lastEventSeq) {
          allEvents.push(ev);
          lastEventSeq = ev.seq;
        }
      }
    } else {
      allEvents = [...snap.events];
      lastEventSeq = allEvents.length > 0 ? allEvents[allEvents.length - 1].seq : 0;
    }
    resetHistoryDOM();
    appendCommittedEvents(allEvents, room);
  } else {
    // Detect confirmed rewind in a full or incremental snapshot so removed events are reflected cleanly.
    const isConfirmedRewindEvent = (ev: ConcileEvent): boolean =>
      ev.seq > lastEventSeq &&
      ev.metadata?.rewind === true &&
      (ev.metadata?.decision === 'confirm_chat_only' || ev.metadata?.decision === 'confirm_chat_and_files');
    const hasConfirmedRewind = snap.events.some(isConfirmedRewindEvent);
    if ((!snap.incremental && hasConfirmedRewind) || (!snap.incremental && snap.events.length === 0 && allEvents.length > 0)) {
      allEvents = [...snap.events];
      lastEventSeq = allEvents.length > 0 ? allEvents[allEvents.length - 1].seq : 0;
      resetHistoryDOM();
      appendCommittedEvents(allEvents, room);
    } else if (snap.incremental && hasConfirmedRewind) {
      // Incremental snapshot saw a confirmed rewind: trigger a full reload to prune removed events.
      void fetchState(room.room_id, true);
    } else {
      // Incremental append-only update!
      const newlyArrived: ConcileEvent[] = [];
      for (const ev of snap.events) {
        if (ev.seq > lastEventSeq) {
          allEvents.push(ev);
          newlyArrived.push(ev);
          lastEventSeq = ev.seq;
        }
      }
      appendCommittedEvents(newlyArrived, room);
    }
  }

  reconcileLiveZone(room);
  updateEmptyState();
  updateSidebar();
  updateHeader();
  updateProviderPanel();
  updateBanners();
  updateMentionBar();
  updateAttachmentBar();
  updateComposerActions();

  // Keep seat-aware slash capabilities & workspace skills synchronized for the active room.
  const scopeKey = JSON.stringify([
    room.room_id,
    room.workspace_path || '',
    Boolean(room.worktree_enabled),
    room.primary_writer || '',
    (room.seat_configs || []).map((s) => [s.handle, s.provider, s.access_mode, s.plan_mode, s.enabled]),
    effectiveSeatPolicies,
    next.acp_command_revision || "",
  ]);
  if (scopeKey !== lastCatalogScopeKey) {
    lastCatalogScopeKey = scopeKey;
    void fetchCatalog(false, room.room_id);
  }

  if (scrollCtrl?.isFollowing()) {
    scrollToEndIfFollowing();
  } else {
    updateJumpButton();
  }
  schedulePoll();
}

// ---- Server Communication ----
let catalogRequest = 0;
async function fetchCatalog(forceRefresh = false, roomIdOverride?: string): Promise<void> {
  try {
    const sequence = ++catalogRequest;
    const targetRoomId = roomIdOverride ?? currentRoom?.room_id ?? (desiredRoomId || undefined);
    const args: Record<string, any> = { force_refresh: forceRefresh, locale: getLocale(), compact: true };
    if (targetRoomId) args.room_id = targetRoomId;
    const res = await callServerTool('concile_app_catalog', args);
    if (sequence !== catalogRequest || (targetRoomId && currentRoom && targetRoomId !== currentRoom.room_id)) return;
    if (res?.structuredContent?.providers) {
      catalog = res.structuredContent as unknown as Catalog;
      // Server answered from a stale cache while revalidating: pick up fresh models shortly.
      if ((res.structuredContent as any).refreshing && catalogRetryTimer === null) {
        catalogRetryTimer = window.setTimeout(() => {
          catalogRetryTimer = null;
          void fetchCatalog(false);
        }, 8000);
      }
      lastSidebarKey = '';
      updateSidebar();
      if (!deferPanelRefreshOnBlur(elHeader, () => { lastHeaderKey = ''; updateHeader(); })) {
        lastHeaderKey = '';
        updateHeader();
      }
      if (!deferPanelRefreshOnBlur(elProviderSlot, () => { lastProviderKey = ''; updateProviderPanel(); })) {
        lastProviderKey = '';
        updateProviderPanel();
      }
      if (slashPopupOpen) updateSlashPopup(true);
    }
  } catch (err: any) {
    if (!statusError || statusErrorSource === 'poll') {
      statusError = String(err?.message || err);
      statusErrorSource = 'poll';
      updateBanners();
    }
  }
}

function hasRunningRun(): boolean {
  return activeRuns.some((r) => r.status === 'running');
}

function useLongPoll(): boolean {
  return transportMode === 'http' && serverSupportsVersion && !document.hidden;
}

async function fetchState(roomId?: string, fullReload = false): Promise<void> {
  // Background polls never stack; explicit reloads (room switch) supersede whatever is in flight.
  if (!fullReload && activePollSeq !== null) return;
  const seq = ++stateReqSeq;
  activePollSeq = seq;
  if (pollAbort) {
    pollAbort.abort();
    pollAbort = null;
  }
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  const targetRoomId = roomId || desiredRoomId || currentRoom?.room_id;
  const sameRoom = Boolean(targetRoomId && targetRoomId === lastRenderedRoomId);
  const args: Record<string, any> = {};
  if (targetRoomId) args.room_id = targetRoomId;
  if (!fullReload && sameRoom && lastEventSeq > 0) {
    args.after_seq = lastEventSeq;
  }
  let longPoll = false;
  if (serverSupportsVersion) {
    args.compact = true;
    if (!fullReload && sameRoom && roomsHash) args.known_rooms_hash = roomsHash;
    if (!fullReload && sameRoom && runsHash) args.known_runs_hash = runsHash;
    if (!fullReload && sameRoom && stateVersion) {
      args.known_version = stateVersion;
      if (useLongPoll()) {
        longPoll = true;
        args.wait_ms = hasRunningRun() ? 1500 : 20000;
      }
    }
  }
  const controller = transportMode === 'http' && typeof AbortController !== 'undefined' ? new AbortController() : null;
  if (controller && longPoll) pollAbort = controller;
  let failed = false;
  try {
    const res = await callServerTool('concile_app_state', args, controller?.signal);
    if (seq !== stateReqSeq) return; // superseded by a room switch / dispatch
    const sc = res?.structuredContent;
    if (statusError && statusErrorSource === 'poll') {
      statusError = '';
      statusErrorSource = '';
      updateBanners();
    }
    if (sc?.unchanged) return;
    if (sc) {
      if (!fullReload && desiredRoomId && sc.room?.room_id && sc.room.room_id !== desiredRoomId) return;
      applySnapshot(sc, 'poll');
    }
  } catch (err: any) {
    if (err?.name === 'AbortError' || seq !== stateReqSeq) return;
    failed = true;
    stateVersion = '';
    statusError = String(err?.message || err || t('error.loadFailed'));
    statusErrorSource = 'poll';
    updateBanners();
  } finally {
    if (pollAbort === controller) pollAbort = null;
    if (activePollSeq === seq) {
      activePollSeq = null;
      schedulePoll(failed ? 2500 : undefined);
    }
  }
}

function schedulePoll(delayOverride?: number): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (httpAuthRequired) return;
  if (activePollSeq !== null) return; // the in-flight request reschedules itself when it settles
  const running = hasRunningRun();
  let delay: number;
  if (delayOverride !== undefined) {
    delay = delayOverride;
  } else if (document.hidden) {
    delay = running ? 3000 : 20000; // background tab: keep sidebar fresh at minimal cost
  } else if (useLongPoll() && stateVersion) {
    delay = running ? 150 : 250; // server holds the request until something changes; cap cross-room churn
  } else {
    delay = running ? 400 : 2500;
  }
  pollTimer = window.setTimeout(() => {
    pollTimer = null;
    void fetchState();
  }, delay);
}

// A retry of a draft whose acknowledgement was lost uses the same request
// identity, including after a reload. Only opaque IDs and hashes live here.
const pendingDispatchIds = new Map<string, string>();

function safeRandomUuid(): string {
  const c = globalThis.crypto as Crypto | undefined;
  if (c?.randomUUID) return c.randomUUID();
  if (c?.getRandomValues) {
    const b = new Uint8Array(16);
    c.getRandomValues(b);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    const h = Array.from(b, (v) => v.toString(16).padStart(2, '0')).join('');
    return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
  }
  return `req_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

async function safeDigestHex(input: string): Promise<string> {
  const c = globalThis.crypto as Crypto | undefined;
  if (c?.subtle?.digest) {
    const digest = await c.subtle.digest('SHA-256', new TextEncoder().encode(input));
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
  }
  let h1 = 0xdeadbeef ^ input.length;
  let h2 = 0x41c6ce57 ^ input.length;
  for (let i = 0; i < input.length; i++) {
    const ch = input.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return `${(h1 >>> 0).toString(16).padStart(8, '0')}${(h2 >>> 0).toString(16).padStart(8, '0')}`;
}

async function dispatch(args: Record<string, any>): Promise<any> {
  const key = 'concile.pending.' + (await safeDigestHex(JSON.stringify(args)));
  let requestId = pendingDispatchIds.get(key);
  try { requestId ??= sessionStorage.getItem(key) || undefined; } catch { /* Embedded storage may be disabled. */ }
  requestId ??= safeRandomUuid();
  pendingDispatchIds.set(key, requestId);
  if (pendingDispatchIds.size > 64) {
    const oldest = pendingDispatchIds.keys().next().value;
    if (oldest !== undefined) pendingDispatchIds.delete(oldest);
  }
  try { sessionStorage.setItem(key, requestId); } catch { /* The in-memory identity remains valid. */ }
  args = { ...args, client_request_id: requestId };
  const isIdempotentControl =
    args.action === 'stop_run' ||
    args.action === 'copy_room' ||
    (args.action === 'worktree_action' && (args.subaction === 'prune' || args.subaction === 'preview_patch'));
  const forget = () => {
    pendingDispatchIds.delete(key);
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
  if (statusError && statusErrorSource === 'action') {
    statusError = '';
    statusErrorSource = '';
    updateBanners();
  }
  const isBgRoomAction =
    ['set_room_flags', 'update_room', 'stop_run', 'delete_room', 'copy_room'].includes(String(args.action || '')) &&
    Boolean(currentRoom && args.room_id && args.room_id !== currentRoom.room_id && args.room_id !== desiredRoomId);
  if (isBgRoomAction) {
    if (Array.isArray(sc.rooms)) {
      allRooms = sc.rooms;
      roomsHash = '';
      lastSidebarKey = '';
      updateSidebar();
    }
  } else if (sc?.room) {
    // Authoritative snapshot: drop any in-flight (now stale) poll result.
    stateReqSeq++;
    if (pollAbort) {
      pollAbort.abort();
      pollAbort = null;
    }
    applySnapshot(sc, 'other');
  }
  return sc;
}

async function saveSeats(nextSeats: SeatConfig[]): Promise<void> {
  if (!currentRoom) return;
  optimisticRoomPatch(currentRoom.room_id, { seat_configs: nextSeats });
  try {
    await dispatch({
      action: 'update_seats',
      room_id: currentRoom.room_id,
      seat_configs: nextSeats,
    });
    statusError = '';
    statusErrorSource = '';
  } catch (err: any) {
    handleActionError(err);
  }
}

async function handleSend(): Promise<void> {
  if (!currentRoom || dispatching) return;
  const roomId = currentRoom.room_id;
  const selected = roomAttachments.map(a => a.attachment_id).filter(id => draftAttachments.get(roomId)?.has(id));
  const text = elComposerTa.value.trim();
  if (!text) return;
  const activeSlash = detectActiveSlash(text);
  if (activeSlash) {
    const cmds = getSlashCatalog();
    const matchedCmd = cmds.find(c => c.name === activeSlash.cmd + ' ' + activeSlash.sub) ||
      cmds.find(c => c.name === activeSlash.cmd);
    if (matchedCmd) {
      const blockedMsg = getSlashBlockedMessage(matchedCmd, 'submit');
      if (blockedMsg) {
        closeSlashPopup();
        statusError = blockedMsg;
        statusErrorSource = 'action';
        updateBanners();
        showToast(blockedMsg);
        return;
      }
    }
  }
  dispatching = true;
  scrollCtrl?.setFollowing(true);
  statusError = '';
  statusErrorSource = '';
  closeSlashPopup();
  // Optimistic UI: clear the composer and show the message immediately.
  const isMeta = /^\/(?:stop)\b/i.test(text);
  const pendingEl = isMeta ? null : addPendingUserBubble(text);
  elComposerTa.value = '';
  updateRoutePreview();
  if (showConfigPanel) {
    showConfigPanel = false;
    updateHeader();
    updateProviderPanel();
  }
  lastActionKey = '';
  updateComposerActions();
  updateBanners();
  jumpToBottom();
  try {
    await dispatch({
      action: 'send',
      room_id: roomId,
      prompt: text,
      ...(selected.length ? { attachment_ids: selected } : {}),
    });
    for (const id of selected) draftAttachments.get(roomId)?.delete(id);
    updateAttachmentBar();
  } catch (err: any) {
    // Restore the draft so nothing typed is ever lost.
    if (!elComposerTa.value.trim()) elComposerTa.value = text;
    updateRoutePreview();
    statusError = String(err?.message || err);
    statusErrorSource = 'action';
    updateBanners();
  } finally {
    if (pendingEl && pendingEl.isConnected) removePendingUserBubble(pendingEl);
    updateEmptyState();
    dispatching = false;
    lastActionKey = '';
    updateComposerActions();
    schedulePoll();
  }
}

async function handleDiscuss(): Promise<void> {
  if (!currentRoom || dispatching) return;
  dispatching = true;
  scrollCtrl?.setFollowing(true);
  statusError = '';
  statusErrorSource = '';
  updateComposerActions();
  try {
    await dispatch({
      action: 'discuss',
      room_id: currentRoom.room_id,
    });
    jumpToBottom();
  } catch (err: any) {
    statusError = String(err?.message || err);
    statusErrorSource = 'action';
    updateBanners();
  } finally {
    dispatching = false;
    updateComposerActions();
    schedulePoll();
  }
}

function applyHostDimensions(ctx: any): void {
  const maxH = ctx?.containerDimensions?.maxHeight;
  if (typeof maxH === 'number' && maxH > 200) {
    document.documentElement.style.height = `${Math.min(maxH, 760)}px`;
  } else {
    document.documentElement.style.height = '100%';
  }
}

// Register handlers BEFORE connect()
app.ontoolinput = () => {
  mountShell();
};

app.ontoolresult = (result: any) => {
  if (result?.structuredContent?.room) {
    applySnapshot(result.structuredContent, 'other');
  } else {
    void fetchState(undefined, true);
  }
};

function maybeAdoptHostLocale(ctx: any): void {
  if (urlForcedLocale || localeSyncedFromDb || readStoredLocale()) return;
  const hostLoc = normalizeLocale(ctx?.locale);
  if (hostLoc && hostLoc !== getLocale()) {
    setLocale(hostLoc, false);
    rerenderAllForLocale();
  }
}

app.onhostcontextchanged = (ctx: any) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  maybeAdoptHostLocale(ctx);
  applyHostDimensions(ctx);
};

async function boot(): Promise<void> {
  mountShell();
  const isHttpPage = window.location.protocol === 'http:' || window.location.protocol === 'https:';
  const isStandaloneWindow = window.parent === window;

  if (isHttpPage && isStandaloneWindow) {
    transportMode = 'http';
    document.documentElement.style.height = '100%';
  } else {
    try {
      await Promise.race([
        app.connect(),
        new Promise((_, reject) => window.setTimeout(() => reject(new Error('mcp_connect_timeout')), 1500)),
      ]);
      transportMode = 'mcp';
      const ctx = app.getHostContext();
      if (ctx?.theme) applyDocumentTheme(ctx.theme);
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
      maybeAdoptHostLocale(ctx);
      applyHostDimensions(ctx);
    } catch {
      if (isHttpPage) {
        transportMode = 'http';
        document.documentElement.style.height = '100%';
      } else {
        throw new Error(t('error.mcpConnectFailed'));
      }
    }
  }

  if (transportMode === 'http') {
    try { sessionProof = sessionStorage.getItem('concile.webProof') || ''; } catch { /* restricted storage */ }
    const cap = extractAndStripUrlCapability();
    if (cap) {
      const ok = await exchangeHttpCapability(cap);
      if (!ok) {
        httpAuthRequired = true;
        httpAuthError = t('auth.exchangeFailed');
        updateBanners();
        return;
      }
    }
  }

  document.addEventListener('visibilitychange', () => {
    if (httpAuthRequired) return;
    if (document.hidden) {
      // Release a long-poll held by a background tab; slow cadence takes over.
      if (pollAbort) {
        pollAbort.abort();
        pollAbort = null;
      }
      schedulePoll();
    } else {
      void fetchState();
    }
  });
  window.addEventListener('online', () => {
    if (!httpAuthRequired) void fetchState();
  });

  // Fetch initial state first so `applySnapshot` resolves `currentRoom` and fires a single
  // room-scoped `fetchCatalog(false, room.room_id)` instead of racing two catalog requests on boot.
  await fetchState(undefined, true);
  if (!catalog && !lastCatalogScopeKey) {
    void fetchCatalog(false);
  }
}

void boot();
