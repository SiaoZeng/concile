import { getLocale, LOCALE_OPTIONS, normalizeLocale, setLocale, t, type Locale } from './i18n';
import { D, H, S, ST } from './state';
import { openCostDashboard } from './costs';
import { browserNotificationsOn, toggleBrowserNotifications } from './notify';
import { chooseTheme, themePreference } from './mcp_app_bridge';
import { icon, roomDesign } from './visual';
import { accessLabel, confirmDialog, mk } from './utils';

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
  const design = roomDesign(room);
  if (document.body.dataset.design !== design) document.body.dataset.design = design;
  const count = room.seat_configs.filter(c => c.enabled).length;
  const key = JSON.stringify({
    loc: getLocale(),
    id: room.room_id,
    title: room.title,
    ws: room.workspace_path,
    lay: room.layout,
    count,
    sidebarOpen: S.sidebarOpen,
    showConfigPanel: S.showConfigPanel,
    customWsEditing: S.customWsEditing,
    workspaces: ST.catalog?.workspaces,
    bell: browserNotificationsOn(),
  });
  if (key === S.lastHeaderKey) return;
  S.lastHeaderKey = key;

  // Catalog and progress refreshes may run between focus and keyboard activation.
  const focused = document.activeElement;
  const restoreId = focused instanceof HTMLElement && focused.dataset.room === room.room_id &&
    D.elHeader.contains(focused) ? focused.id : '';
  D.elHeader.parentElement?.classList.toggle('config-open', S.showConfigPanel);
  D.elHeader.innerHTML = '';

  const toggleSide = mk('button', 'icon-btn');
  toggleSide.append(icon('side'));
  toggleSide.setAttribute('aria-expanded', String(S.sidebarOpen));
  toggleSide.setAttribute('aria-label', t('header.toggleSidebar'));
  toggleSide.title = t('header.toggleSidebar');
  toggleSide.onclick = () => {
    S.sidebarOpen = !S.sidebarOpen;
    H.updateSidebar();
    updateHeader();
    D.elHeader.querySelector('button')?.focus();
  };

  const titleInput = mk('input', 'title-input');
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

  const wsWrap = mk('div', 'ws-picker');
  if (S.customWsEditing) {
    const wsInp = mk('input');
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
    const okBtn = mk('button', 'btn', t('header.ok'));
    okBtn.onclick = commitWs;
    const cancelBtn = mk('button', 'icon-btn', '×');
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
    const wsSel = mk('select');
    wsSel.setAttribute('aria-label', t('header.chooseProject'));
    wsSel.title = room.workspace_path || t('sidebar.noProjectTooltip');
    wsSel.add(new Option(t('header.chooseProject'), ''));

    const choices = new Set<string>(ST.catalog?.workspaces || []);
    if (room.workspace_path) choices.add(room.workspace_path);
    const shortPath = (p: string) => p.split('/').slice(-2).join('/');
    const labels = new Map<string, number>();
    for (const p of choices) labels.set(shortPath(p), (labels.get(shortPath(p)) || 0) + 1);
    for (const p of choices) {
      const opt = mk('option');
      opt.value = p;
      opt.title = p;
      const label = shortPath(p);
      opt.textContent = labels.get(label) === 1 ? label : p;
      if (p === room.workspace_path) opt.selected = true;
      wsSel.appendChild(opt);
    }
    wsSel.add(new Option(t('header.customPath'), '__custom__'));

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

  const headerRight = mk('div', 'header-right');

  const laySeg = mk('div', 'seg');
  laySeg.setAttribute('role', 'group');
  laySeg.setAttribute('aria-label', t('a11y.layout'));
  for (const [id, lbl] of [
    ['stream', t('header.layoutStream')],
    ['split', t('header.layoutSplit')],
  ] as const) {
    const b = mk('button');
    const selected = !S.showConfigPanel && room.layout === id;
    b.className = selected ? 'active' : '';
    b.setAttribute('aria-pressed', String(selected));
    b.id = 'layout-' + id;
    b.dataset.room = room.room_id;
    b.append(icon(id === 'split' ? 'split' : 'chat'), lbl);
    b.onclick = () => {
      if (S.showConfigPanel) cfgBtn.click();
      if (room.layout !== id) void H.setRoomLayout(room.room_id, id);
    };
    laySeg.appendChild(b);
  }

  const cfgBtn = mk('button', 'btn');
  cfgBtn.id = 'concile-providers';
  cfgBtn.setAttribute('aria-expanded', String(S.showConfigPanel));
  cfgBtn.append(icon(S.showConfigPanel ? 'back' : 'sliders'), S.showConfigPanel
    ? t('header.providersOpen') : t('header.providersClosed', { n: count }));
  cfgBtn.onclick = () => {
    S.showConfigPanel = !S.showConfigPanel;
    updateHeader();
    H.updateProviderPanel();
    document.getElementById(cfgBtn.id)?.focus({ preventScroll: true });
    if (S.showConfigPanel) void H.fetchCatalog(false);
  };

  const theme = mk('select', 'theme-select');
  theme.setAttribute('aria-label', t('theme.title'));
  theme.title = t('theme.title');
  theme.add(new Option(t('theme.system'), 'system'));
  theme.add(new Option(t('theme.light'), 'light'));
  theme.add(new Option(t('theme.dark'), 'dark'));
  theme.value = themePreference;
  theme.onchange = () => chooseTheme(theme.value);

  const langSel = mk('select', 'lang-select');
  langSel.title = t('header.languageTitle');
  langSel.setAttribute('aria-label', t('header.languageTitle'));
  const curLoc = getLocale();
  for (const optDef of LOCALE_OPTIONS) {
    const opt = mk('option');
    opt.value = optDef.id;
    opt.textContent = optDef.shortLabel;
    opt.title = optDef.label;
    if (optDef.id === curLoc) opt.selected = true;
    langSel.appendChild(opt);
  }
  langSel.onchange = () => {
    const picked = normalizeLocale(langSel.value);
    if (picked) void switchLocale(picked);
  };

  const bell = mk('button', 'icon-btn notify-btn');
  bell.append(icon('bell'));
  bell.title = t('notify.toggle');
  bell.setAttribute('aria-label', t('notify.toggle'));
  bell.setAttribute('aria-pressed', String(browserNotificationsOn()));
  bell.onclick = () => {
    void toggleBrowserNotifications().then(() => {
      S.lastHeaderKey = '';
      updateHeader();
    });
  };

  const costsBtn = mk('button', 'icon-btn costs-btn');
  costsBtn.append(icon('cost'));
  costsBtn.id = 'concile-costs-btn'; // stable across header re-renders (dialog focus return)
  costsBtn.title = t('costs.open');
  costsBtn.setAttribute('aria-label', t('costs.open'));
  costsBtn.setAttribute('aria-haspopup', 'dialog');
  costsBtn.onclick = openCostDashboard;

  costsBtn.dataset.room = room.room_id;
  headerRight.append(laySeg, cfgBtn);
  headerRight.append(costsBtn, bell, theme, langSel);
  D.elHeader.append(toggleSide, titleInput, wsWrap, headerRight);
  if (restoreId) (document.getElementById(restoreId) || cfgBtn).focus({ preventScroll: true });
}

export function accessControls(): HTMLElement {
  const room = ST.currentRoom!;
  const accSeg = mk('div', 'seg');
  accSeg.title = t('header.accessAllTitle');
  accSeg.setAttribute('role', 'group');
  accSeg.setAttribute('aria-label', t('header.accessAllTitle'));
  for (const [id, lbl, danger] of [
    ['read-only', t('header.accessRead'), false],
    ['workspace-edit', t('header.accessEdit'), false],
    ['full-access', t('header.accessFull'), true],
  ] as const) {
    const b = mk('button');
    const isCur = room.default_access_mode === id || (id === 'full-access' && room.default_access_mode === 'turbo');
    b.className = `${isCur ? 'active' : ''} ${danger ? 'danger' : ''}`;
    b.textContent = lbl;
    b.setAttribute('aria-pressed', String(isCur));
    b.onclick = async () => {
      const live = ST.currentRoom;
      if (live?.room_id !== room.room_id) return;
      const modes = [live.default_access_mode, ...live.seat_configs.map(c => c.access_mode)];
      if (danger || (id === 'workspace-edit' && modes.some(mode => !mode || mode === 'read-only'))) {
        const scope = live.seat_configs.map(c => `@${c.handle} · ${accessLabel(c.provider, c.access_mode)} → ${lbl}`).join('\n');
        const ok = await confirmDialog({
          title: danger ? t('confirm.fullAccessTitle') : t('provider.raise'),
          scope, body: t(danger ? 'confirm.fullAccessBody' : 'confirm.editBody', { n: live.seat_configs.length }),
          confirmLabel: lbl, danger: true,
        });
        if (!ok || ST.currentRoom?.room_id !== live.room_id || ST.currentRoom.default_access_mode !== live.default_access_mode ||
          JSON.stringify(ST.currentRoom.seat_configs) !== JSON.stringify(live.seat_configs)) return;
      }
      void H.dispatch({ action: 'set_access_all', room_id: room.room_id, access_mode: id }).catch(H.handleActionError);
    };
    accSeg.appendChild(b);
  }
  return accSeg;
}
