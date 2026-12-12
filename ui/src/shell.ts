import { getLocale, normalizeLocale, readStoredLocale, setLocale, t } from './i18n';
import { escapeHtml } from './markdown';
import { ScrollController } from './scroll';
import { app, CONCILE_VERSION, D, editDraft, H, jumpToBottom, S, ST } from './state';
import { pickImportFile } from './room_io_ui';
import { openSearch } from './search';
import { copyTextToClipboard, mk } from './utils';

export function updateShellLocale(): void {
  if (!S.shellMounted) return;
  D.elBrand.textContent = t('sidebar.projects');
  D.elVersion.textContent = t('sidebar.version', { version: CONCILE_VERSION });
  D.elNewChatBtn.title = t('sidebar.newChatTitle');
  D.elSearchBtn.title = t('search.open');
  D.elSearchBtn.setAttribute('aria-label', t('search.open'));
  D.elImportBtn.title = t('roomio.import');
  D.elImportBtn.setAttribute('aria-label', t('roomio.import'));
  D.elEmptyZone.innerHTML = `<h2>${escapeHtml(t('empty.title'))}</h2><p>${t('empty.bodyHtml')}</p>`;
  D.elJumpBtn.textContent = t('canvas.jumpBottom');
  D.elComposerTa.placeholder = t('composer.placeholder');
  D.elComposerTa.setAttribute('aria-label', t('a11y.composer'));
  D.elSidebar.setAttribute('aria-label', t('a11y.sidebar'));
  D.elHistoryZone.setAttribute('aria-label', t('a11y.transcript'));
  D.elLiveZone.setAttribute('aria-label', t('a11y.liveZone'));
  D.elSlashPopup.setAttribute('aria-label', t('a11y.slashCommands'));
}

export function rerenderAllForLocale(): void {
  updateShellLocale();
  H.closeRoomMenu();
  S.lastSidebarKey = '';
  S.lastHeaderKey = '';
  S.lastProviderKey = '';
  S.lastMentionKey = '';
  S.lastAttachmentKey = '';
  S.lastActionKey = '';
  if (ST.currentRoom) {
    for (const refs of S.liveCards.values()) refs.card.remove();
    S.liveCards.clear();
    H.relayoutHistory(ST.currentRoom);
    H.updateSidebar();
    H.updateHeader();
    H.updateProviderPanel();
    H.updateBanners();
    H.updateMentionBar();
    H.updateAttachmentBar();
    H.updateComposerActions();
    if (S.slashPopupOpen) H.updateSlashPopup(true);
  }
}


export function mountShell(): void {
  if (S.shellMounted) return;
  const root = document.getElementById('app');
  if (!root) return;
  root.innerHTML = '';

  // 1. Sidebar (Antigravity-style Projects tree + 8-item conversation menu)
  D.elSidebar = document.createElement('aside');
  D.elSidebar.className = 'sidebar';
  D.elSidebar.setAttribute('role', 'navigation');
  D.elSidebar.setAttribute('aria-label', t('a11y.sidebar'));

  const sHead = document.createElement('div');
  sHead.className = 'sidebar-head';
  D.elBrand = document.createElement('span');
  D.elBrand.className = 'brand';
  D.elBrand.textContent = t('sidebar.projects');
  // The release version, injected by ui/build.mjs from concile/__init__.py (`__CONCILE_VERSION__`).
  D.elVersion = document.createElement('span');
  D.elVersion.className = 'app-version';
  D.elVersion.textContent = t('sidebar.version', { version: CONCILE_VERSION });
  D.elNewChatBtn = document.createElement('button');
  D.elNewChatBtn.className = 'sidebar-plus-btn';
  D.elNewChatBtn.textContent = '+';
  D.elNewChatBtn.title = t('sidebar.newChatTitle');
  D.elNewChatBtn.onclick = () => {
    void H.createConversationInProject(ST.currentRoom?.workspace_path || ST.catalog?.workspaces?.[0] || '');
  };
  D.elSearchBtn = mk('button', 'sidebar-plus-btn sidebar-search-btn', '⌕');
  D.elSearchBtn.title = t('search.open');
  D.elSearchBtn.setAttribute('aria-label', t('search.open'));
  D.elSearchBtn.setAttribute('aria-keyshortcuts', 'Control+K Meta+K');
  D.elSearchBtn.onclick = () => openSearch();
  D.elImportBtn = mk('button', 'sidebar-plus-btn sidebar-import-btn', '⇪');
  D.elImportBtn.title = t('roomio.import');
  D.elImportBtn.setAttribute('aria-label', t('roomio.import'));
  D.elImportBtn.onclick = () => pickImportFile();
  sHead.append(D.elBrand, D.elVersion, D.elSearchBtn, D.elImportBtn, D.elNewChatBtn);

  D.elRoomList = document.createElement('div');
  D.elRoomList.className = 'room-list';
  // Arrow keys move between conversations (each row is a focusable button).
  D.elRoomList.addEventListener('keydown', (e) => {
    const rows = Array.from(D.elRoomList.querySelectorAll<HTMLElement>('.room-item[data-room-id]'));
    const idx = rows.indexOf(e.target as HTMLElement);
    if (idx < 0) return;
    const next = e.key === 'ArrowDown' ? idx + 1 : e.key === 'ArrowUp' ? idx - 1
      : e.key === 'Home' ? 0 : e.key === 'End' ? rows.length - 1 : -1;
    if (next < 0 || next >= rows.length) return;
    e.preventDefault();
    rows[next]?.focus();
  });
  D.elSidebar.append(sHead, D.elRoomList);

  // Close floating 3-dot context menu on outside click or Escape
  document.addEventListener('click', (e) => {
    if (!D.elContextMenu) return;
    const t = e.target as HTMLElement | null;
    if (t && (D.elContextMenu.contains(t) || t.closest('.conv-menu-trigger'))) return;
    H.closeRoomMenu();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (D.elContextMenu) H.closeRoomMenu(true);
      if (S.renamingRoomId) {
        S.renamingRoomId = null;
        S.lastSidebarKey = '';
        H.updateSidebar();
      }
      if (S.customWsEditing) {
        S.customWsEditing = false;
        S.customWsDraft = '';
        S.lastHeaderKey = '';
        H.updateHeader();
      }
    }
  });

  // 2. Main grid
  const main = document.createElement('div');
  main.className = 'main';
  main.setAttribute('role', 'main');

  D.elHeader = document.createElement('header');
  D.elHeader.className = 'header';

  D.elProviderSlot = document.createElement('div');
  D.elProviderSlot.className = 'provider-slot';

  D.elBannerSlot = document.createElement('div');
  D.elBannerSlot.className = 'banner-slot';
  D.elAlertSlot = document.createElement('div');
  D.elAlertSlot.className = 'banner-alert-slot';
  D.elInteractiveBannerSlot = document.createElement('div');
  D.elInteractiveBannerSlot.className = 'banner-interactive-slot';
  D.elBannerSlot.append(D.elAlertSlot, D.elInteractiveBannerSlot);

  // 3. Persistent Scroll Canvas (Two-Zone DOM!)
  const canvasWrap = document.createElement('div');
  canvasWrap.className = 'canvas-wrap';

  D.elCanvas = document.createElement('div');
  D.elCanvas.className = 'canvas';
  D.elCanvas.tabIndex = -1;

  D.elCanvasContent = document.createElement('div');
  D.elCanvasContent.className = 'canvas-content';

  D.elEmptyZone = document.createElement('div');
  D.elEmptyZone.className = 'empty';
  D.elEmptyZone.innerHTML = `<h2>${escapeHtml(t('empty.title'))}</h2><p>${t('empty.bodyHtml')}</p>`;

  D.elHistoryZone = document.createElement('div');
  D.elHistoryZone.className = 'history-zone';
  // A log, announced selectively: new replies and seat status go to the polite live region (`announce`),
  // so a room switch or a re-layout never reads the whole history aloud.
  D.elHistoryZone.setAttribute('role', 'log');
  D.elHistoryZone.setAttribute('aria-live', 'off');
  D.elHistoryZone.setAttribute('aria-label', t('a11y.transcript'));

  D.elLiveZone = document.createElement('div');
  D.elLiveZone.className = 'live-zone';
  D.elLiveZone.setAttribute('role', 'region');
  D.elLiveZone.setAttribute('aria-label', t('a11y.liveZone'));

  D.elCanvasContent.append(D.elEmptyZone, D.elHistoryZone, D.elLiveZone);
  D.elCanvas.appendChild(D.elCanvasContent);

  D.elJumpBtn = document.createElement('button');
  D.elJumpBtn.type = 'button';
  D.elJumpBtn.className = 'jump-bottom-btn';
  D.elJumpBtn.textContent = t('canvas.jumpBottom');
  D.elJumpBtn.style.display = 'none';
  D.elJumpBtn.onclick = () => jumpToBottom();

  // rAF-coalesced follow-end controller (wheel + scroll + ResizeObserver).
  S.scrollCtrl?.dispose();
  S.scrollCtrl = new ScrollController(D.elCanvas, D.elCanvasContent, D.elJumpBtn);

  // Delegated click handler inside the transcript for external links (`app.openLink`) & file chips.
  D.elCanvas.addEventListener('click', (e) => {
    const target = e.target as HTMLElement | null;
    if (!target) return;
    const extLink = target.closest('a[data-ext-href]') as HTMLAnchorElement | null;
    if (extLink) {
      e.preventDefault();
      const url = extLink.getAttribute('data-ext-href');
      if (url) {
        if (S.transportMode === 'http') {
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

  canvasWrap.append(D.elCanvas, D.elJumpBtn);

  // 4. Permanent Composer (NEVER unmounted on ticks!)
  const composer = document.createElement('div');
  composer.className = 'composer';

  D.elSlashPopup = document.createElement('div');
  D.elSlashPopup.className = 'slash-popup';
  D.elSlashPopup.id = 'concile-slash-popup';
  D.elSlashPopup.setAttribute('role', 'listbox');
  D.elSlashPopup.setAttribute('aria-label', t('a11y.slashCommands'));
  D.elSlashPopup.style.display = 'none';

  D.elMentionBar = document.createElement('div');
  D.elMentionBar.className = 'mention-bar';

  D.elAttachmentBar = document.createElement('div');
  D.elAttachmentBar.className = 'attachment-bar';
  D.elAttachmentBar.style.display = 'none';

  D.elAttachInput = document.createElement('input');
  D.elAttachInput.type = 'file';
  D.elAttachInput.style.display = 'none';
  D.elAttachInput.onchange = () => {
    const file = D.elAttachInput.files?.[0];
    D.elAttachInput.value = '';
    if (file) void H.handleAttachmentFileSelected(file);
  };

  D.elRoutePreview = document.createElement('span');
  D.elRoutePreview.className = 'route-preview';

  const cBox = document.createElement('div');
  cBox.className = 'composer-box';

  D.elComposerTa = document.createElement('textarea');
  D.elComposerTa.id = 'concile-composer';
  D.elComposerTa.placeholder = t('composer.placeholder');
  D.elComposerTa.setAttribute('aria-label', t('a11y.composer'));
  D.elComposerTa.setAttribute('aria-controls', D.elSlashPopup.id);
  D.elComposerTa.setAttribute('aria-autocomplete', 'list');
  D.elComposerTa.setAttribute('aria-expanded', 'false');
  D.elComposerTa.oninput = () => {
    editDraft(D.elComposerTa.value);
    H.updateSlashPopup();
    H.updateRoutePreview();
  };
  D.elComposerTa.onkeydown = (e) => {
    if (S.slashPopupOpen && S.slashMatches.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        const prevIdx = S.slashSelectedIndex;
        S.slashSelectedIndex = (S.slashSelectedIndex + 1) % S.slashMatches.length;
        H.updateSlashSelection(prevIdx);
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        const prevIdx = S.slashSelectedIndex;
        S.slashSelectedIndex = (S.slashSelectedIndex - 1 + S.slashMatches.length) % S.slashMatches.length;
        H.updateSlashSelection(prevIdx);
        return;
      }
      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey && !e.isComposing && (e as any).keyCode !== 229)) {
        e.preventDefault();
        H.applySlashChoice(S.slashMatches[S.slashSelectedIndex]);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        H.closeSlashPopup();
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && (e as any).keyCode !== 229) {
      e.preventDefault();
      void H.handleSend();
    }
  };

  D.elComposerActions = document.createElement('div');
  D.elComposerActions.className = 'composer-actions';

  cBox.append(D.elComposerTa, D.elComposerActions);
  composer.append(D.elSlashPopup, D.elMentionBar, D.elAttachmentBar, D.elAttachInput, cBox);

  main.append(D.elHeader, D.elProviderSlot, D.elBannerSlot, canvasWrap, composer);
  D.elLiveRegion = mk('div', 'sr-only');
  D.elLiveRegion.setAttribute('role', 'status');
  D.elLiveRegion.setAttribute('aria-live', 'polite');
  root.append(D.elSidebar, main, D.elLiveRegion);
  S.shellMounted = true;
}


export function applyHostDimensions(ctx: any): void {
  const maxH = ctx?.containerDimensions?.maxHeight;
  if (typeof maxH === 'number' && maxH > 200) {
    document.documentElement.style.height = `${Math.min(maxH, 760)}px`;
  } else {
    document.documentElement.style.height = '100%';
  }
}

export function maybeAdoptHostLocale(ctx: any): void {
  if (S.urlForcedLocale || S.localeSyncedFromDb || readStoredLocale()) return;
  const hostLoc = normalizeLocale(ctx?.locale);
  if (hostLoc && hostLoc !== getLocale()) {
    setLocale(hostLoc, false);
    rerenderAllForLocale();
  }
}
