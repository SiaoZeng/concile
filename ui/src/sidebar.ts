import { getLocale, t } from './i18n';
import { icon } from './visual';
import { D, H, revealConversation, S, ST, store } from './state';
import type { RoomSummary } from './types';
import { exportRoom } from './room_io_ui';
import { mk, confirmDialog, deferPanelRefreshOnBlur, formatRelativeAge, formatTime, showToast } from './utils';

/**
 * Focuses the row of `roomId`, or its ⋮ trigger (rows are rebuilt, so both are looked up). The row takes the
 * focus first: the trigger is only displayed while its row has the focus or the pointer.
 */
function focusRoomRow(roomId: string, trigger: boolean): void {
  const row = D.elRoomList?.querySelector<HTMLElement>(`.room-item[data-room-id="${CSS.escape(roomId)}"]`);
  row?.focus({ preventScroll: true });
  if (trigger) row?.querySelector<HTMLElement>('.conv-menu-trigger')?.focus({ preventScroll: true });
}

/** Closes the room menu; `restoreFocus` returns the keyboard focus to its trigger (Escape, Tab). */
export function closeRoomMenu(restoreFocus = false): void {
  const roomId = S.openMenuRoomId;
  if (D.elContextMenu) {
    D.elContextMenu.remove();
    D.elContextMenu = null;
  }
  if (S.openMenuRoomId !== null) {
    S.openMenuRoomId = null;
    S.openMenuSub = null;
    S.lastSidebarKey = '';
    updateSidebar();
  }
  if (restoreFocus && roomId) focusRoomRow(roomId, true);
}

/** Visible, enabled items of the open menu in document order (submenus included when open). */
function menuItems(menu: HTMLElement): HTMLButtonElement[] {
  return Array.from(menu.querySelectorAll<HTMLButtonElement>('button.ctx-menu-item'))
    .filter((b) => !b.disabled && b.offsetParent !== null);
}

/** Menu keyboard model (WAI-ARIA menu): arrows/Home/End move, Escape and Tab close, focus starts on the first item. */
function bindMenuKeys(menu: HTMLElement): void {
  menu.addEventListener('keydown', (e) => {
    const items = menuItems(menu);
    const idx = items.indexOf(document.activeElement as HTMLButtonElement);
    let next = -1;
    if (e.key === 'ArrowDown') next = idx + 1 >= items.length ? 0 : idx + 1;
    else if (e.key === 'ArrowUp') next = idx <= 0 ? items.length - 1 : idx - 1;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = items.length - 1;
    else if (e.key === 'Escape' || e.key === 'Tab') {
      e.preventDefault();
      e.stopPropagation();
      closeRoomMenu(true);
      return;
    } else return;
    e.preventDefault();
    items[next]?.focus();
  });
}


function openRoomContextMenu(room: RoomSummary, anchorBtn: HTMLElement): void {
  if (S.openMenuRoomId === room.room_id && D.elContextMenu) {
    closeRoomMenu();
    return;
  }
  closeRoomMenu();
  // Capture anchor geometry BEFORE updateSidebar() destroys and replaces the button node.
  const rect = anchorBtn.getBoundingClientRect();
  S.openMenuRoomId = room.room_id;
  S.openMenuSub = null;
  S.lastSidebarKey = '';
  updateSidebar();

  const menu = document.createElement('div');
  menu.className = 'ctx-menu';
  menu.setAttribute('role', 'menu');
  menu.setAttribute('aria-label', t('sidebar.actions'));
  D.elContextMenu = menu;
  bindMenuKeys(menu);

  const isRunning = Boolean(
    room.has_running ||
      (room.room_id === ST.currentRoom?.room_id && ST.activeRuns.some((r) => r.status === 'running')),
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
    b.setAttribute('role', 'menuitem');
    b.tabIndex = -1;
    if (opts.submenu) {
      b.setAttribute('aria-haspopup', 'menu');
      b.setAttribute('aria-expanded', 'false');
    }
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
      onClick: () => void H.copyRoomItem(room.room_id, 'markdown', t('menu.copyTranscriptLabel')),
    }),
    mkItem('💬', t('menu.copyLastRound'), {
      onClick: () => void H.copyRoomItem(room.room_id, 'last_round', t('menu.copyLastRound')),
    }),
    mkItem('📁', t('menu.copyProjectPath'), {
      disabled: !room.workspace_path,
      onClick: () => void H.copyRoomItem(room.room_id, 'workspace', t('menu.copyProjectPath')),
    }),
    mkItem('🔑', t('menu.copyRoomId'), {
      onClick: () => void H.copyRoomItem(room.room_id, 'room_id', t('menu.copyRoomId')),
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
        void H.setRoomLayout(room.room_id, nextLayout);
      },
    }),
    mkItem('⑂', t('menu.forkStream'), { onClick: () => forkRoom('stream', 'toast.chatForked') }),
    mkItem('⑂', t('menu.forkSplit'), { onClick: () => forkRoom('split', 'toast.splitForked') }),
  );
  const forkRoom = (layout: 'stream' | 'split', toastKey: 'toast.chatForked' | 'toast.splitForked') => {
    closeRoomMenu();
    void H.dispatch({ action: 'fork_room', room_id: room.room_id, layout })
      .then(() => showToast(t(toastKey)))
      .catch(H.handleActionError);
  };

  const clampMenuPosition = () => {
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
  };

  const toggleSub = (which: 'copy' | 'split') => {
    S.openMenuSub = S.openMenuSub === which ? null : which;
    subCopyWrap.style.display = S.openMenuSub === 'copy' ? 'flex' : 'none';
    subSplitWrap.style.display = S.openMenuSub === 'split' ? 'flex' : 'none';
    copyItem.setAttribute('aria-expanded', String(S.openMenuSub === 'copy'));
    splitItem.setAttribute('aria-expanded', String(S.openMenuSub === 'split'));
    clampMenuPosition();
    // Keyboard users land on the first entry of the opened submenu.
    const opened = S.openMenuSub === 'copy' ? subCopyWrap : S.openMenuSub === 'split' ? subSplitWrap : null;
    opened?.querySelector<HTMLButtonElement>('button.ctx-menu-item:not(:disabled)')?.focus();
  };

  const copyItem = mkItem('📋', t('menu.copy'), { submenu: true, onClick: () => toggleSub('copy') });
  const splitItem = mkItem('▥', t('menu.split'), { submenu: true, onClick: () => toggleSub('split') });
  subCopyWrap.setAttribute('role', 'group');
  subSplitWrap.setAttribute('role', 'group');

  // Group 1: Rename, Pin, Mark Unread
  menu.append(
    mkItem('✎', t('menu.rename'), {
      onClick: () => {
        closeRoomMenu();
        S.renamingRoomId = room.room_id;
        S.lastSidebarKey = '';
        updateSidebar();
      },
    }),
    mkItem('📌', room.pinned ? t('menu.unpin') : t('menu.pin'), {
      onClick: () => {
        closeRoomMenu();
        void H.setRoomFlags(room.room_id, { pinned: !room.pinned });
      },
    }),
    mkItem('💬', room.unread ? t('menu.markRead') : t('menu.markUnread'), {
      onClick: () => {
        closeRoomMenu();
        void H.setRoomFlags(room.room_id, { unread: !room.unread });
      },
    }),
    mkDivider(),
    // Group 2: Copy >, Split >
    copyItem,
    subCopyWrap,
    splitItem,
    subSplitWrap,
    mkItem('⇩', t('menu.exportRoom'), {
      onClick: () => {
        closeRoomMenu();
        void exportRoom(room.room_id);
      },
    }),
    mkItem('👥', t('menu.exportTemplate'), {
      onClick: () => {
        closeRoomMenu();
        void exportRoom(room.room_id, false);
      },
    }),
    mkDivider(),
    // Group 3: Stop, Archive, Delete
    mkItem('⏹', t('menu.stop'), {
      disabled: !isRunning,
      onClick: () => {
        closeRoomMenu();
        void H.requestStop(room.room_id);
      },
    }),
    mkItem('📥', room.archived ? t('menu.unarchive') : t('menu.archive'), {
      onClick: () => {
        closeRoomMenu();
        const wasArchived = Boolean(room.archived);
        void H.setRoomFlags(room.room_id, { archived: !wasArchived }).then((ok) => {
          if (ok) showToast(wasArchived ? t('toast.unarchived') : t('toast.archived'));
        });
      },
    }),
    mkItem('🗑', t('menu.delete'), {
      danger: true,
      onClick: async () => {
        closeRoomMenu();
        const confirmed = await confirmDialog({
          title: t('confirm.deleteRoomTitle'),
          body: t('confirm.deleteRoomBody', { title: room.title || room.room_id }),
          confirmLabel: t('menu.delete'),
          danger: true,
        });
        if (!confirmed) return;
        store.set({ allRooms: ST.allRooms.filter((x) => x.room_id !== room.room_id) });
        S.lastSidebarKey = '';
        updateSidebar();
        void H.dispatch({ action: 'delete_room', room_id: room.room_id })
          .then(() => {
            S.drafts.delete(room.room_id);
            showToast(t('toast.deleted'));
          })
          .catch(H.handleActionError);
      },
    }),
  );

  document.body.appendChild(menu);
  clampMenuPosition();
  menuItems(menu)[0]?.focus();
}

function buildConversationRow(r: RoomSummary): HTMLDivElement {
  const isActive = r.room_id === ST.currentRoom?.room_id;
  const isRunning = Boolean(
    r.has_running || (isActive && ST.activeRuns.some((run) => run.status === 'running')),
  );
  const item = document.createElement('div');
  item.className = `room-item${isActive ? ' active' : ''}${r.unread ? ' unread' : ''}${
    S.openMenuRoomId === r.room_id ? ' menu-open' : ''
  }`;
  item.dataset.roomId = r.room_id;
  item.tabIndex = 0;
  item.setAttribute('role', 'button');
  const activateRow = () => {
    if (S.renamingRoomId === r.room_id) return;
    revealConversation();
    if (r.unread) {
      // set_room_flags returns the snapshot of this room -> single round-trip switches + marks read.
      if (!isActive) H.markSwitchingRoom(r.room_id);
      else S.desiredRoomId = r.room_id;
      void H.setRoomFlags(r.room_id, { unread: false });
      return;
    }
    if (!isActive) H.switchRoom(r.room_id);
  };
  item.onclick = activateRow;
  item.onkeydown = (e) => {
    if (e.target !== item) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      activateRow();
    }
  };

  if (r.unread) {
    const dot = document.createElement('span');
    dot.className = 'unread-dot';
    dot.title = t('sidebar.unread');
    item.appendChild(dot);
  }

  const tb = document.createElement('div');
  tb.className = 'room-item-text';

  if (S.renamingRoomId === r.room_id) {
    const inp = document.createElement('input');
    inp.className = 'room-rename-input';
    inp.value = r.title;
    const commit = () => {
      const nextTitle = inp.value.trim();
      S.renamingRoomId = null;
      S.lastSidebarKey = '';
      if (nextTitle && nextTitle !== r.title) {
        void H.dispatch({ action: 'update_room', room_id: r.room_id, title: nextTitle }).catch(H.handleActionError);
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
        S.renamingRoomId = null;
        S.lastSidebarKey = '';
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

  // Activity or last update at the right edge.
  const metaRight = document.createElement('span');
  metaRight.className = `room-age${isRunning ? ' running' : ''}`;
  if (isRunning) metaRight.append(icon('pulse'));
  else metaRight.textContent = formatRelativeAge(r.updated_at);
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
      void H.requestStop(r.room_id);
    };
    hoverActs.appendChild(stopBtn);
  }

  const pinBtn = document.createElement('button');
  pinBtn.type = 'button';
  pinBtn.className = `conv-act-btn${r.pinned ? ' pinned' : ''}`;
  pinBtn.textContent = '📌';
  pinBtn.title = r.pinned ? t('menu.unpin') : t('menu.pin');
  pinBtn.setAttribute('aria-label', pinBtn.title);
  pinBtn.setAttribute('aria-pressed', String(Boolean(r.pinned)));
  pinBtn.onclick = (e) => {
    e.stopPropagation();
    void H.setRoomFlags(r.room_id, { pinned: !r.pinned });
  };
  hoverActs.appendChild(pinBtn);

  const menuBtn = document.createElement('button');
  menuBtn.type = 'button';
  menuBtn.className = 'conv-act-btn conv-menu-trigger';
  menuBtn.textContent = '⋮';
  menuBtn.title = t('sidebar.actions');
  menuBtn.setAttribute('aria-label', t('sidebar.actions'));
  menuBtn.setAttribute('aria-haspopup', 'menu');
  menuBtn.setAttribute('aria-expanded', String(S.openMenuRoomId === r.room_id));
  menuBtn.onclick = (e) => {
    e.stopPropagation();
    openRoomContextMenu(r, menuBtn);
  };
  hoverActs.appendChild(menuBtn);

  item.appendChild(hoverActs);
  return item;
}


export function updateSidebar(): void {
  const sideCls = S.sidebarOpen ? 'sidebar' : 'sidebar collapsed';
  if (D.elSidebar.className !== sideCls) D.elSidebar.className = sideCls;
  const isCurRunning = ST.activeRuns.some((r) => r.status === 'running');
  const key = JSON.stringify({
    loc: getLocale(),
    cur: ST.currentRoom?.room_id,
    curRun: isCurRunning,
    ren: S.renamingRoomId,
    menu: S.openMenuRoomId,
    arch: S.archiveExpanded,
    col: Array.from(S.collapsedProjects).sort(),
    ws: (ST.catalog?.workspaces || []).slice(0, 12),
    rs: ST.allRooms.map((r) => [
      r.room_id,
      r.title,
      r.workspace_path,
      r.layout,
      Boolean(r.pinned),
      Boolean(r.unread),
      Boolean(r.archived),
      Boolean(r.has_running),
      Math.floor((r.updated_at || 0) / 60),
    ]),
  });
  if (key === S.lastSidebarKey) return;
  if (S.renamingRoomId && deferPanelRefreshOnBlur(D.elRoomList, () => { S.lastSidebarKey = ''; updateSidebar(); })) {
    return;
  }
  S.lastSidebarKey = key;

  // The rebuild replaces every row: keep the keyboard focus on the same room (row or ⋮ trigger).
  const focused = document.activeElement as HTMLElement | null;
  const focusRow = focused && D.elRoomList.contains(focused) ? focused.closest<HTMLElement>('.room-item[data-room-id]') : null;
  const focusRoomId = focusRow?.dataset.roomId || '';
  const focusTrigger = Boolean(focused?.classList.contains('conv-menu-trigger'));
  D.elRoomList.innerHTML = '';

  const nonArchived = ST.allRooms.filter((r) => !r.archived);
  const archived = ST.allRooms.filter((r) => r.archived);
  const pinnedRooms = nonArchived.filter((r) => r.pinned);

  // 1. Pinned section (top, just like Antigravity)
  if (pinnedRooms.length > 0) {
    const secLabel = document.createElement('div');
    secLabel.className = 'sidebar-section-label';
    secLabel.textContent = t('sidebar.pinned');
    D.elRoomList.appendChild(secLabel);
    for (const r of pinnedRooms) {
      D.elRoomList.appendChild(buildConversationRow(r));
    }
  }

  // 2. Projects grouped by workspace_path (including discovered projects so `+` works everywhere!)
  const grouped = new Map<string, RoomSummary[]>();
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
  for (const ws of (ST.catalog?.workspaces || []).slice(0, 8)) {
    ensureGroup(ws);
  }

  for (const wsPath of projectOrder) {
    const roomsInProj = grouped.get(wsPath) || [];
    const projName = wsPath ? wsPath.split('/').filter(Boolean).pop() || wsPath : t('sidebar.generalNoProject');
    const isCollapsed = S.collapsedProjects.has(wsPath);

    const groupEl = document.createElement('div');
    groupEl.className = 'proj-group';

    const head = document.createElement('div');
    head.className = 'proj-head';
    head.title = wsPath || t('sidebar.noProjectTooltip');

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'proj-toggle';
    toggle.setAttribute('aria-expanded', String(!isCollapsed));
    toggle.append(mk('span', 'proj-folder', isCollapsed ? '▸' : '▾'), icon('folder'), mk('span', 'proj-name', projName));
    toggle.onclick = () => {
      if (S.collapsedProjects.has(wsPath)) S.collapsedProjects.delete(wsPath);
      else S.collapsedProjects.add(wsPath);
      S.lastSidebarKey = '';
      updateSidebar();
    };

    const plusBtn = document.createElement('button');
    plusBtn.type = 'button';
    plusBtn.className = 'proj-plus-btn';
    plusBtn.textContent = '+';
    plusBtn.title = t('sidebar.newConvInProject', { project: projName });
    plusBtn.onclick = (e) => {
      e.stopPropagation();
      void H.createConversationInProject(wsPath);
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
        emptyRow.onclick = () => void H.createConversationInProject(wsPath);
        list.appendChild(emptyRow);
      } else {
        for (const r of roomsInProj) {
          list.appendChild(buildConversationRow(r));
        }
      }
      groupEl.appendChild(list);
    }

    D.elRoomList.appendChild(groupEl);
  }

  // 3. Collapsible Archive section
  if (archived.length > 0) {
    const archWrap = document.createElement('div');
    archWrap.className = 'proj-group archive-group';
    const archHead = document.createElement('button');
    archHead.type = 'button';
    archHead.className = 'proj-toggle archive-toggle';
    archHead.textContent = `${S.archiveExpanded ? '▾' : '▸'} 📥 ${t('sidebar.archiveCount', { count: archived.length })}`;
    archHead.onclick = () => {
      S.archiveExpanded = !S.archiveExpanded;
      S.lastSidebarKey = '';
      updateSidebar();
    };
    archWrap.appendChild(archHead);
    if (S.archiveExpanded) {
      const list = document.createElement('div');
      list.className = 'proj-conv-list';
      for (const r of archived) {
        list.appendChild(buildConversationRow(r));
      }
      archWrap.appendChild(list);
    }
    D.elRoomList.appendChild(archWrap);
  }

  if (focusRoomId && !S.renamingRoomId) focusRoomRow(focusRoomId, focusTrigger);
}

