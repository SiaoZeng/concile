/**
 * Concile Full-Page Multi-Provider Chat UI
 *
 * Thin bootstrap wiring the acyclic UI module DAG:
 * - Layer 0: `types`, `i18n`, `markdown`, `scroll`, `mcp_app_bridge`
 * - Layer 1: `state`, `utils`
 * - Layer 2: `transport`, `sidebar`, `header`, `provider_panel`, `banners`,
 *            `slash_popup`, `composer`, `transcript`, `live_zone`, `actions`, `shell`
 * - Layer 3: `main` (wires `registerUiHooks`, registers MCP Apps handlers, boots)
 */
import { applyDocumentTheme, applyHostStyleVariables } from './mcp_app_bridge';
import { t } from './i18n';
import { openModal } from './utils';
import {
  app,
  H,
  registerUiHooks,
  S,
  setStatusError,
  ST,
  store,
} from './state';
import { exchangeHttpCapability, extractAndStripUrlCapability } from './transport';
import { closeRoomMenu, updateSidebar } from './sidebar';
import { updateHeader } from './header';
import { updateProviderPanel } from './provider_panel';
import { bindBanners, updateBanners } from './banners';
import {
  applySlashChoice,
  closeSlashPopup,
  getSlashBlockedMessage,
  getSlashCatalog,
  updateSlashPopup,
  updateSlashSelection,
} from './slash_popup';
import {
  handleAttachmentFileSelected,
  updateAttachmentBar,
  updateComposerActions,
  updateMentionBar,
  updateRoutePreview,
} from './composer';
import {
  addPendingUserBubble,
  appendCommittedEvents,
  relayoutHistory,
  removePendingUserBubble,
  resetHistoryDOM,
  syncAutopilotPauseCards,
} from './transcript';
import { reconcileLiveZone } from './live_zone';
import { bindNotifications } from './notify';
import { bindSearchShortcut } from './search';
import {
  applySnapshot,
  copyRoomItem,
  createConversationInProject,
  dispatch,
  fetchCatalog,
  fetchState,
  handleActionError,
  handleDiscuss,
  handleSend,
  markSwitchingRoom,
  optimisticRoomPatch,
  requestStop,
  saveSeats,
  schedulePoll,
  sendPrompt,
  setRoomFlags,
  setRoomLayout,
  switchRoom,
} from './actions';
import {
  applyHostDimensions,
  maybeAdoptHostLocale,
  mountShell,
  rerenderAllForLocale,
  updateShellLocale,
} from './shell';

registerUiHooks({
  mountShell,
  updateShellLocale,
  rerenderAllForLocale,
  closeRoomMenu,
  updateSidebar,
  updateHeader,
  updateProviderPanel,
  updateBanners,
  getSlashCatalog,
  getSlashBlockedMessage,
  closeSlashPopup,
  applySlashChoice,
  updateSlashSelection,
  updateSlashPopup,
  handleAttachmentFileSelected,
  updateAttachmentBar,
  updateRoutePreview,
  updateMentionBar,
  updateComposerActions,
  appendCommittedEvents,
  syncAutopilotPauseCards,
  resetHistoryDOM,
  addPendingUserBubble,
  removePendingUserBubble,
  relayoutHistory,
  reconcileLiveZone,
  createConversationInProject,
  copyRoomItem,
  optimisticRoomPatch,
  handleActionError,
  setRoomFlags,
  setRoomLayout,
  requestStop,
  markSwitchingRoom,
  switchRoom,
  fetchCatalog,
  fetchState,
  dispatch,
  saveSeats,
  sendPrompt,
  handleSend,
  handleDiscuss,
});

bindBanners();
bindSearchShortcut();
bindNotifications();

// Register handlers BEFORE connect(). The initial unscoped poll may complete
// while the host is still resolving an explicit project in this view.
const view = document.getElementById('app')!;
let requestedRoom = '';
app.ontoolinput = (input) => {
  mountShell();
  const args = input?.arguments;
  requestedRoom = typeof args?.room_id === 'string' ? args.room_id.trim() : '';
  view.inert = Boolean(requestedRoom || (typeof args?.workspace === 'string' && args.workspace.trim()));
};

app.ontoolcancelled = () => {
  requestedRoom = '';
  view.inert = false;
};

app.ontoolresult = (result: any) => {
  const scoped = view.inert;
  const fallbackRoom = requestedRoom;
  requestedRoom = '';
  view.inert = false;
  const snap = result?.structuredContent;
  if (!result?.isError && snap?.room?.room_id && Array.isArray(snap.events)) {
    applySnapshot(snap, 'other');
    return;
  }
  // A text-only host can still return the exact room resolved by a project or empty launch.
  let target = snap?.room?.room_id;
  const text = result?.content?.[0]?.text;
  if (!target && typeof text === 'string' && text.startsWith('{')) {
    try {
      target = JSON.parse(text)?.room_id;
    } catch {
      // Legacy servers return prose. Retain the room from tool-input if available.
    }
  }
  if (typeof target !== 'string' || !target.trim()) target = fallbackRoom || undefined;
  if (result?.isError || (scoped && !target)) {
    // Keep the failure visible even if a delayed boot snapshot replaces the current room.
    openModal({
      title: t('error.openRoom'), className: 'room-open-error',
      build: body => body.append(snap?.error || t('error.loadFailed')),
    });
    return;
  }
  if (target && target !== ST.currentRoom?.room_id) markSwitchingRoom(target);
  void fetchState(target, true);
};

app.onhostcontextchanged = (ctx: any) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  maybeAdoptHostLocale(ctx);
  // Host notifications may carry just the changed fields.
  applyHostDimensions(app.getHostContext());
};

async function boot(): Promise<void> {
  applyDocumentTheme();
  H.mountShell();
  const isHttpPage = window.location.protocol === 'http:' || window.location.protocol === 'https:';
  const isStandaloneWindow = window.parent === window;

  if (isHttpPage && isStandaloneWindow) {
    S.transportMode = 'http';
    document.documentElement.style.height = '100%';
  } else {
    try {
      // Short probe when an HTTP fallback exists; give cold MCP hosts time to answer `ui/initialize`.
      await app.connect(undefined, { timeout: isHttpPage ? 1500 : 10000 });
      S.transportMode = 'mcp';
      const ctx = app.getHostContext();
      if (ctx?.theme) applyDocumentTheme(ctx.theme);
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
      maybeAdoptHostLocale(ctx);
      applyHostDimensions(ctx);
    } catch {
      if (isHttpPage) {
        S.transportMode = 'http';
        document.documentElement.style.height = '100%';
      } else {
        throw new Error(t('error.mcpConnectFailed'));
      }
    }
  }

  if (S.transportMode === 'http') {
    try { S.sessionProof = sessionStorage.getItem('concile.webProof') || ''; } catch { /* restricted storage */ }
    const cap = extractAndStripUrlCapability();
    if (cap) {
      const ok = await exchangeHttpCapability(cap);
      if (!ok) {
        store.set({ httpAuthRequired: true, httpAuthError: t('auth.exchangeFailed') });
        return;
      }
    }
  }

  document.addEventListener('visibilitychange', () => {
    if (ST.httpAuthRequired) return;
    if (document.hidden) {
      // Release a long-poll held by a background tab; slow cadence takes over.
      if (S.pollAbort) {
        S.pollAbort.abort();
        S.pollAbort = null;
      }
      schedulePoll();
    } else {
      void H.fetchState();
    }
  });
  window.addEventListener('online', () => {
    if (!ST.httpAuthRequired) void H.fetchState();
  });

  // Fetch initial state first so `applySnapshot` resolves `currentRoom` and fires a single
  // room-scoped `fetchCatalog(false, room.room_id)` instead of racing two catalog requests on boot.
  await H.fetchState(undefined, true);
  if (!ST.catalog && !S.lastCatalogScopeKey) {
    void H.fetchCatalog(false);
  }
}


boot().catch((err: unknown) => {
  setStatusError(String((err as Error)?.message || err || t('error.mcpConnectFailed')), 'action');
});
