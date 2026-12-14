import { getLocale, LOCALE_OPTIONS, normalizeLocale, setLocale, t, type Locale } from './i18n';
import { D, H, S, ST } from './state';
import { openCostDashboard } from './costs';
import { openWork, openWorkCount } from './work';
import { browserNotificationsOn, toggleBrowserNotifications } from './notify';
import { confirmDialog, mk } from './utils';

async function switchLocale(nextLoc: Locale): Promise<void> {
  if (getLocale() === nextLoc) return;
  setLocale(nextLoc, true);
  S.localeSyncedFromDb = true;
  H.rerenderAllForLocale();
  try {
    await H.dispatch({
      action: 'set_locale',
      locale: nextLoc,
      ...(ST.currentRoom?.room_id ? { room_id: ST.currentRoom.room_id } : {}),
    });
    void H.fetchCatalog(false);
  } catch {
    // Older server without `set_locale`: local UI switch still works cleanly.
  }
}


export function updateHeader(): void {
  if (!ST.currentRoom) return;
  const room = ST.currentRoom;
  const key = JSON.stringify({
    loc: getLocale(),
    id: room.room_id,
    title: room.title,
    ws: room.workspace_path,
    lay: room.layout,
    acc: room.default_access_mode,
    sidebarOpen: S.sidebarOpen,
    showConfigPanel: S.showConfigPanel,
    customWsEditing: S.customWsEditing,
    wsCount: ST.catalog?.workspaces?.length || 0,
    bell: browserNotificationsOn(),
    work: openWorkCount(),
  });
  if (key === S.lastHeaderKey) return;
  S.lastHeaderKey = key;

  // Catalog and progress refreshes may run between focus and keyboard activation.
  const focused = document.activeElement;
  const restoreWork = focused instanceof HTMLElement && focused.id === 'concile-work-btn' &&
    focused.dataset.room === room.room_id && D.elHeader.contains(focused);
  D.elHeader.innerHTML = '';

  const toggleSide = document.createElement('button');
  toggleSide.className = 'icon-btn';
  toggleSide.textContent = S.sidebarOpen ? '◧' : '☰';
  toggleSide.title = t('header.toggleSidebar');
  toggleSide.onclick = () => {
    S.sidebarOpen = !S.sidebarOpen;
    H.updateSidebar();
    updateHeader();
  };

  const titleInput = document.createElement('input');
  titleInput.className = 'title-input';
  titleInput.value = room.title;
  titleInput.title = t('header.editTitle');
  titleInput.onblur = () => {
    const v = titleInput.value.trim();
    if (v && v !== room.title) {
      void H.dispatch({ action: 'update_room', room_id: room.room_id, title: v }).catch(H.handleActionError);
    }
  };
  titleInput.onkeydown = (e) => {
    if (e.key === 'Enter') {
      titleInput.blur();
    } else if (e.key === 'Escape') {
      titleInput.value = room.title;
      titleInput.blur();
    }
  };

  const wsWrap = document.createElement('div');
  wsWrap.className = 'ws-picker';
  if (S.customWsEditing) {
    const wsInp = document.createElement('input');
    wsInp.placeholder = t('header.wsPlaceholder');
    wsInp.value = S.customWsDraft;
    wsInp.oninput = () => { S.customWsDraft = wsInp.value; };
    const commitWs = () => {
      const nextWs = S.customWsDraft.trim();
      S.customWsEditing = false;
      S.customWsDraft = '';
      updateHeader();
      void H.dispatch({ action: 'update_room', room_id: room.room_id, workspace: nextWs }).catch(H.handleActionError);
    };
    const cancelWs = () => {
      S.customWsEditing = false;
      S.customWsDraft = '';
      updateHeader();
    };
    wsInp.onkeydown = (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        commitWs();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        cancelWs();
      }
    };
    const okBtn = document.createElement('button');
    okBtn.type = 'button';
    okBtn.className = 'btn';
    okBtn.textContent = t('header.ok');
    okBtn.onclick = commitWs;
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'icon-btn';
    cancelBtn.textContent = '×';
    cancelBtn.setAttribute('aria-label', t('interaction.cancelBtn'));
    cancelBtn.title = t('interaction.cancelBtn');
    cancelBtn.onclick = cancelWs;
    wsWrap.append(wsInp, okBtn, cancelBtn);
    queueMicrotask(() => {
      if (wsInp.isConnected) {
        wsInp.focus();
        wsInp.select();
      }
    });
  } else {
    const wsSel = document.createElement('select');
    const noneOpt = document.createElement('option');
    noneOpt.value = '';
    noneOpt.textContent = t('header.chooseProject');
    wsSel.appendChild(noneOpt);

    const choices = new Set<string>(ST.catalog?.workspaces || []);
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
        S.customWsDraft = room.workspace_path;
        S.customWsEditing = true;
        updateHeader();
      } else {
        void H.dispatch({ action: 'update_room', room_id: room.room_id, workspace: wsSel.value }).catch(H.handleActionError);
      }
    };
    wsWrap.appendChild(wsSel);
  }

  const headerRight = document.createElement('div');
  headerRight.className = 'header-right';

  const accSeg = document.createElement('div');
  accSeg.className = 'seg';
  accSeg.title = t('header.accessAllTitle');
  accSeg.setAttribute('role', 'group');
  accSeg.setAttribute('aria-label', t('header.accessAllTitle'));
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
    b.setAttribute('aria-pressed', String(isCur));
    b.onclick = async () => {
      // Fresh read (the render-cache key does not cover seat edits) + explicit consent before
      // granting shell/file-write access to every seat at once (fail-closed UX).
      const live = ST.currentRoom?.room_id === room.room_id ? ST.currentRoom : room;
      if (id === 'full-access' && !isCur) {
        const ok = await confirmDialog({
          title: t('confirm.fullAccessTitle'),
          body: t('confirm.fullAccessBody', { n: live.seat_configs.filter((c) => c.enabled).length }),
          confirmLabel: t('header.accessFull'),
          danger: true,
        });
        if (!ok) return;
      }
      const nextSeats = live.seat_configs.map((c) => ({
        ...c,
        access_mode: id === 'full-access' ? (c.provider === 'antigravity' ? 'turbo' : 'full-access') : id,
      }));
      H.optimisticRoomPatch(live.room_id, { default_access_mode: id, seat_configs: nextSeats });
      void H.dispatch({ action: 'set_access_all', room_id: room.room_id, access_mode: id }).catch(H.handleActionError);
    };
    accSeg.appendChild(b);
  }

  const laySeg = document.createElement('div');
  laySeg.className = 'seg';
  laySeg.setAttribute('role', 'group');
  laySeg.setAttribute('aria-label', t('a11y.layout'));
  for (const [id, lbl] of [
    ['stream', t('header.layoutStream')],
    ['split', t('header.layoutSplit')],
  ] as const) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = room.layout === id ? 'active' : '';
    b.setAttribute('aria-pressed', String(room.layout === id));
    b.textContent = lbl;
    b.onclick = () => {
      if (room.layout !== id) void H.setRoomLayout(room.room_id, id);
    };
    laySeg.appendChild(b);
  }

  const cfgBtn = document.createElement('button');
  cfgBtn.className = 'btn';
  cfgBtn.textContent = S.showConfigPanel ? t('header.providersOpen') : t('header.providersClosed');
  cfgBtn.onclick = () => {
    S.showConfigPanel = !S.showConfigPanel;
    updateHeader();
    H.updateProviderPanel();
    if (S.showConfigPanel) void H.fetchCatalog(false);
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

  const bell = mk('button', 'icon-btn notify-btn', browserNotificationsOn() ? '🔔' : '🔕');
  bell.title = t('notify.toggle');
  bell.setAttribute('aria-label', t('notify.toggle'));
  bell.setAttribute('aria-pressed', String(browserNotificationsOn()));
  bell.onclick = () => {
    void toggleBrowserNotifications().then(() => {
      S.lastHeaderKey = '';
      updateHeader();
    });
  };

  const costsBtn = mk('button', 'icon-btn costs-btn', '¤');
  costsBtn.id = 'concile-costs-btn'; // stable across header re-renders (dialog focus return)
  costsBtn.title = t('costs.open');
  costsBtn.setAttribute('aria-label', t('costs.open'));
  costsBtn.setAttribute('aria-haspopup', 'dialog');
  costsBtn.onclick = openCostDashboard;

  const count = openWorkCount();
  const work = mk('button', 'work-btn', t('work.open'));
  work.id = 'concile-work-btn';
  work.dataset.room = room.room_id;
  work.setAttribute('aria-haspopup', 'dialog');
  work.onclick = openWork;
  if (count) work.append(mk('span', undefined, String(count)));
  headerRight.append(accSeg, laySeg, cfgBtn, work, costsBtn, bell, langSel);
  D.elHeader.append(toggleSide, titleInput, wsWrap, headerRight);
  if (restoreWork) work.focus({ preventScroll: true });
}

