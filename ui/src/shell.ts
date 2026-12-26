import { icon } from './visual';
import { submitComposer } from './composer';
import { mountActivity } from './activity';
import { getLocale, normalizeLocale, readStoredLocale, setLocale, t } from './i18n';
import { escapeHtml } from './markdown';
import { ScrollController } from './scroll';
import { app, CONCILE_VERSION, D, editDraft, H, jumpToBottom, S, ST } from './state';
import { pickImportFile } from './room_io_ui';
import { openSearch } from './search';
import { copyTextToClipboard, mk, openModal, showToast } from './utils';

function openFileDialog(chip: HTMLElement): void {
  const uri = chip.dataset.fileUri!;
  const room = ST.currentRoom?.room_id;
  const seq = Number(chip.closest<HTMLElement>('[data-seq]')?.dataset.seq);
  let path = uri;
  if (/^file:\/\/\/(?!\/)/i.test(uri)) {
    try {
      // Do not turn an encoded newline or direction override into clipboard control text.
      path = decodeURIComponent(uri.slice(7).split(/[?#]/, 1)[0])
        .replace(/[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/g, encodeURIComponent);
    } catch {
      // A malformed escape must still leave the original URI visible and copyable.
    }
  }
  openModal({
    title: t('canvas.file'), className: 'file-dialog',
    build(body, close) {
      const status = mk('div', 'confirm-scope');
      status.setAttribute('role', 'alert');
      const actions = mk('div', 'confirm-actions');
      const open = mk('button', 'btn btn-primary', t('canvas.open'));
      const copy = mk('button', 'btn', t('menu.copy'));
      actions.append(open, copy);
      body.append(mk('div', 'confirm-body', path), status, actions);
      if (!seq) {
        open.disabled = true;
        status.textContent = t('canvas.unsaved');
      }
      copy.onclick = async () => {
        if (await copyTextToClipboard(path, body)) close(() => showToast(t('canvas.pathCopied')));
        else status.textContent = t('toast.clipboardBlocked');
      };
      open.onclick = async () => {
        open.disabled = true;
        try {
          await H.dispatch({ action: 'open_chat_file', room_id: room, seq, file_uri: uri });
          close();
        } catch (error) {
          status.textContent = String(error instanceof Error ? error.message : error);
          open.disabled = false;
        }
      };
    },
  });
}

function renderEmptyRoom(): void {
  D.elEmptyZone.innerHTML = `<h2>${escapeHtml(t('empty.title'))}</h2><p>${t('empty.bodyHtml')}</p>`;
  D.elEmptyZone.prepend(icon('logo'));
}

export function updateShellLocale(): void {
  if (!S.shellMounted) return;
  D.elBrand.textContent = t('sidebar.projects');
  D.elVersion.textContent = t('sidebar.version', { version: CONCILE_VERSION });
  D.elNewChatBtn.title = t('sidebar.newChatTitle');
  D.elSearchBtn.replaceChildren(icon('search'), t('shell.search'), mk('kbd', '', '⌘ K'));
  D.elSearchBtn.title = t('search.open');
  D.elSearchBtn.setAttribute('aria-label', t('search.open'));
  D.elImportBtn.title = t('roomio.import');
  D.elImportBtn.setAttribute('aria-label', t('roomio.import'));
  renderEmptyRoom();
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

  // Keep project navigation out of the way when the host narrows the app.
  matchMedia('(min-width: 1000px)').addEventListener('change', e => {
    S.sidebarOpen = e.matches;
    if (ST.currentRoom) {
      H.updateSidebar();
      H.updateHeader();
    }
  });
  // 1. Project navigation
  D.elSidebar = mk('aside', 'sidebar');
  D.elSidebar.setAttribute('role', 'navigation');
  D.elSidebar.setAttribute('aria-label', t('a11y.sidebar'));

  const sHead = mk('div', 'sidebar-head');
  D.elBrand = mk('span', 'brand', t('sidebar.projects'));
  // The release version, injected by ui/build.mjs from concile/__init__.py (`__CONCILE_VERSION__`).
  D.elVersion = mk('span', 'app-version', t('sidebar.version', { version: CONCILE_VERSION }));
  D.elNewChatBtn = mk('button', 'sidebar-plus-btn', '+');
  D.elNewChatBtn.title = t('sidebar.newChatTitle');
  D.elNewChatBtn.onclick = () => {
    void H.createConversationInProject(ST.currentRoom?.workspace_path || ST.catalog?.workspaces?.[0] || '');
  };
  D.elSearchBtn = mk('button', 'sidebar-plus-btn sidebar-search-btn', '⌕');
  D.elSearchBtn.replaceChildren(icon('search'), t('shell.search'), mk('kbd', '', '⌘ K'));
  D.elSearchBtn.title = t('search.open');
  D.elSearchBtn.setAttribute('aria-label', t('search.open'));
  D.elSearchBtn.setAttribute('aria-keyshortcuts', 'Control+K Meta+K');
  D.elSearchBtn.onclick = () => openSearch();
  D.elImportBtn = mk('button', 'sidebar-plus-btn sidebar-import-btn', '⇪');
  D.elImportBtn.title = t('roomio.import');
  D.elImportBtn.setAttribute('aria-label', t('roomio.import'));
  D.elImportBtn.onclick = () => pickImportFile();
  const wordmark = mk('div', 'wordmark');
  wordmark.append(icon('logo'), t('shell.brand'));
  sHead.append(D.elBrand, D.elImportBtn, D.elNewChatBtn);

  D.elRoomList = mk('div', 'room-list');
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
  D.elSidebar.append(wordmark, D.elSearchBtn, sHead, D.elRoomList, D.elVersion);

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
  const main = mk('div', 'main');
  main.setAttribute('role', 'main');

  D.elHeader = mk('header', 'header');

  D.elProviderSlot = mk('div', 'provider-slot');

  D.elBannerSlot = mk('div', 'banner-slot');
  D.elAlertSlot = mk('div', 'banner-alert-slot');
  D.elInteractiveBannerSlot = mk('div', 'banner-interactive-slot');
  D.elBannerSlot.append(D.elAlertSlot, D.elInteractiveBannerSlot);

  // 3. Persistent Scroll Canvas (Two-Zone DOM!)
  const canvasWrap = mk('div', 'canvas-wrap');

  D.elCanvas = mk('div', 'canvas');
  D.elCanvas.tabIndex = -1;

  D.elCanvasContent = mk('div', 'canvas-content');

  D.elEmptyZone = mk('div', 'empty');
  renderEmptyRoom();

  D.elHistoryZone = mk('div', 'history-zone');
  // A log, announced selectively: new replies and seat status go to the polite live region (`announce`),
  // so a room switch or a re-layout never reads the whole history aloud.
  D.elHistoryZone.setAttribute('role', 'log');
  D.elHistoryZone.setAttribute('aria-live', 'off');
  D.elHistoryZone.setAttribute('aria-label', t('a11y.transcript'));

  D.elLiveZone = mk('div', 'live-zone');
  D.elLiveZone.setAttribute('role', 'region');
  D.elLiveZone.setAttribute('aria-label', t('a11y.liveZone'));

  D.elCanvasContent.append(D.elEmptyZone, D.elHistoryZone, D.elLiveZone);
  D.elCanvas.appendChild(D.elCanvasContent);

  D.elJumpBtn = mk('button', 'jump-bottom-btn', t('canvas.jumpBottom'));
  D.elJumpBtn.style.display = 'none';
  D.elJumpBtn.onclick = () => jumpToBottom();

  // rAF-coalesced follow-end controller (wheel + scroll + ResizeObserver).
  S.scrollCtrl?.dispose();
  S.scrollCtrl = new ScrollController(D.elCanvas, D.elCanvasContent, D.elJumpBtn);

  // Delegated click handler inside the transcript for external links (`app.openLink`) & file chips.
  let downX = 0, downY = 0;
  D.elCanvas.addEventListener('mousedown', e => {
    downX = e.clientX;
    downY = e.clientY;
  });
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
    // A drag also emits click. A fresh click inside an existing selection must still work.
    const chip = target.closest<HTMLElement>('.md-file-chip[data-file-uri]');
    if (chip) {
      const distance = Math.hypot(downX - e.clientX, downY - e.clientY);
      if (!e.detail || !distance || (distance < 4 && window.getSelection()?.isCollapsed)) openFileDialog(chip);
    }
  });
  D.elCanvas.addEventListener('keydown', e => {
    const el = e.target;
    if ((e.key === 'Enter' || e.key === ' ') && el instanceof HTMLElement && el.matches('.md-file-chip')) {
      e.preventDefault();
      if (!e.repeat) openFileDialog(el);
    }
  });

  canvasWrap.append(D.elCanvas, D.elJumpBtn);

  // 4. Permanent Composer (NEVER unmounted on ticks!)
  const composer = mk('div', 'composer');

  D.elSlashPopup = mk('div', 'slash-popup');
  D.elSlashPopup.id = 'concile-slash-popup';
  D.elSlashPopup.setAttribute('role', 'listbox');
  D.elSlashPopup.setAttribute('aria-label', t('a11y.slashCommands'));
  D.elSlashPopup.style.display = 'none';

  D.elMentionBar = mk('div', 'mention-bar');

  D.elAttachmentBar = mk('div', 'attachment-bar');
  D.elAttachmentBar.style.display = 'none';

  D.elAttachInput = mk('input');
  D.elAttachInput.type = 'file';
  D.elAttachInput.style.display = 'none';
  D.elAttachInput.onchange = () => {
    const file = D.elAttachInput.files?.[0];
    D.elAttachInput.value = '';
    if (file) void H.handleAttachmentFileSelected(file);
  };

  D.elRoutePreview = mk('span', 'route-preview');
  D.elRoutePreview.id = 'route';

  const cBox = mk('div', 'composer-box');

  D.elComposerTa = mk('textarea');
  D.elComposerTa.id = 'concile-composer';
  D.elComposerTa.placeholder = t('composer.placeholder');
  D.elComposerTa.setAttribute('aria-label', t('a11y.composer'));
  D.elComposerTa.setAttribute('aria-controls', D.elSlashPopup.id);
  D.elComposerTa.setAttribute('aria-describedby', D.elRoutePreview.id);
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
      submitComposer();
    }
  };

  D.elComposerActions = mk('div', 'composer-actions');

  cBox.append(D.elMentionBar, D.elComposerTa, D.elComposerActions);
  composer.append(D.elSlashPopup, D.elAttachmentBar, D.elAttachInput, cBox);

  main.append(D.elHeader);
  mountActivity(main);
  main.append(D.elBannerSlot, D.elProviderSlot, canvasWrap, composer);
  D.elLiveRegion = mk('div', 'sr-only');
  D.elLiveRegion.setAttribute('role', 'status');
  D.elLiveRegion.setAttribute('aria-live', 'polite');
  root.append(D.elSidebar, main, D.elLiveRegion);
  S.shellMounted = true;
}


export function applyHostDimensions(ctx: any): void {
  const root = document.documentElement;
  const full = ctx?.displayMode === 'fullscreen';
  const maxH = ctx?.containerDimensions?.maxHeight;
  root.style.height = !full && typeof maxH === 'number' && maxH > 200
    ? `${Math.min(maxH, 760)}px` : '100%';
  // Keep the composer above a floating host input in the lower half of the view.
  let bottom = 0;
  const rects = ctx?.['openai/occludingRects'];
  if (full && Array.isArray(rects)) {
    for (const rect of rects) {
      if (rect?.width > 0 && rect.height > 0 && rect.y >= window.innerHeight / 2 &&
          rect.x < window.innerWidth && rect.x + rect.width > 0) {
        bottom = Math.max(bottom, window.innerHeight - rect.y);
      }
    }
  }
  root.style.paddingBottom = bottom ? `${bottom}px` : '';
}

export function maybeAdoptHostLocale(ctx: any): void {
  if (S.urlForcedLocale || S.localeSyncedFromDb || readStoredLocale()) return;
  const hostLoc = normalizeLocale(ctx?.locale);
  if (hostLoc && hostLoc !== getLocale()) {
    setLocale(hostLoc, false);
    rerenderAllForLocale();
  }
}
