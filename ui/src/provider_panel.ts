import { getLocale, localizedAccessModeOption, localizedProviderLabel, t } from './i18n';
import { escapeHtml } from './markdown';
import { D, H, S } from './state';
import { ALL_PROVIDERS, type ProviderId, type SeatConfig } from './types';
import { providerBadgeMeta } from './utils';

export function updateProviderPanel(): void {
  if (!S.currentRoom) return;
  if (!S.showConfigPanel) {
    if (S.lastProviderKey !== 'hidden') {
      S.lastProviderKey = 'hidden';
      D.elProviderSlot.innerHTML = '';
    }
    return;
  }
  const room = S.currentRoom;
  const key = JSON.stringify({
    loc: getLocale(),
    roomId: room.room_id,
    show: S.showConfigPanel,
    seats: room.seat_configs,
    serialWriters: Boolean(room.serial_writers),
    mcpProfile: room.mcp_profile || 'lean',
    autoCompact: room.auto_compact !== false,
    autoMaxRounds: Number(room.auto_max_rounds || 12),
    policies: S.effectiveSeatPolicies,
    catLoaded: Boolean(S.catalog),
  });
  if (key === S.lastProviderKey) return;
  S.lastProviderKey = key;

  const defaultMode = (p: ProviderId) => (p === 'antigravity' ? 'turbo' : 'full-access');
  const safeModeFor = (p: ProviderId, want: string) => {
    const full = defaultMode(p);
    const m = want === 'turbo' || want === 'full-access' ? full : want;
    const list = S.catalog?.providers?.[p]?.accessModes || [];
    if (list.length > 0) {
      return list.find((a) => a.id === m)?.blocked
        ? list.find((a) => a.id === full && !a.blocked)?.id || list.find((a) => !a.blocked)?.id || full
        : m;
    }
    const staticBlocked =
      (p === 'hermes' && m !== 'full-access') ||
      (p === 'codex' && m === 'read-only') ||
      (p === 'antigravity' && m === 'workspace-edit');
    return staticBlocked ? full : m;
  };

  D.elProviderSlot.innerHTML = '';

  const runtimeBar = document.createElement('div');
  runtimeBar.className = 'room-runtime-bar';

  const modeSeg = document.createElement('div');
  modeSeg.className = 'seg';
  modeSeg.title = t('provider.roomModeTitle');
  const isSerial = Boolean(room.serial_writers);
  for (const [serialVal, lbl] of [
    [false, t('provider.roomModeParallel')],
    [true, t('provider.roomModeSerial')],
  ] as const) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = isSerial === serialVal ? 'active' : '';
    b.textContent = lbl;
    b.onclick = () => {
      const curRoom = S.currentRoom;
      if (!curRoom || Boolean(curRoom.serial_writers) === serialVal) return;
      H.optimisticRoomPatch(curRoom.room_id, { serial_writers: serialVal });
      void H.dispatch({ action: 'update_room', room_id: curRoom.room_id, serial_writers: serialVal }).catch(H.handleActionError);
    };
    modeSeg.appendChild(b);
  }

  const mcpSeg = document.createElement('div');
  mcpSeg.className = 'seg';
  mcpSeg.title = t('provider.mcpTitle');
  const curMcp = room.mcp_profile === 'full' ? 'full' : 'lean';
  for (const [mcpVal, lbl] of [
    ['lean', t('provider.mcpLean')],
    ['full', t('provider.mcpFull')],
  ] as const) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = curMcp === mcpVal ? 'active' : '';
    b.textContent = lbl;
    b.onclick = () => {
      const curRoom = S.currentRoom;
      const activeMcp = curRoom?.mcp_profile === 'full' ? 'full' : 'lean';
      if (!curRoom || activeMcp === mcpVal) return;
      H.optimisticRoomPatch(curRoom.room_id, { mcp_profile: mcpVal });
      void H.dispatch({ action: 'update_room', room_id: curRoom.room_id, mcp_profile: mcpVal }).catch(H.handleActionError);
    };
    mcpSeg.appendChild(b);
  }

  runtimeBar.append(modeSeg, mcpSeg);
  if (room.auto_mode !== undefined) {
    const curAutoCompact = room.auto_compact !== false;
    const acBtn = document.createElement('button');
    acBtn.type = 'button';
    acBtn.className = `effort-quick-sel${curAutoCompact ? ' auto-active' : ''}`;
    acBtn.textContent = curAutoCompact ? t('provider.autoCompactOn') : t('provider.autoCompactOff');
    acBtn.title = t('provider.autoCompactTitle');
    acBtn.onclick = () => {
      const curRoom = S.currentRoom;
      if (!curRoom) return;
      const nextVal = !(curRoom.auto_compact !== false);
      H.optimisticRoomPatch(curRoom.room_id, { auto_compact: nextVal });
      void H.dispatch({ action: 'update_room', room_id: curRoom.room_id, auto_compact: nextVal }).catch(H.handleActionError);
    };

    const curMaxRounds = Math.max(1, Math.min(50, Number(room.auto_max_rounds || 12)));
    const rSel = document.createElement('select');
    rSel.className = 'effort-quick-sel';
    rSel.title = t('provider.autoRoundsTitle');
    rSel.setAttribute('aria-label', t('provider.autoRoundsTitle'));
    const roundChoices = [6, 12, 20, 30];
    if (!roundChoices.includes(curMaxRounds)) roundChoices.push(curMaxRounds);
    roundChoices.sort((a, b) => a - b);
    for (const n of roundChoices) {
      const opt = document.createElement('option');
      opt.value = String(n);
      opt.textContent = `Max ${n}R`;
      if (n === curMaxRounds) opt.selected = true;
      rSel.appendChild(opt);
    }
    rSel.onchange = () => {
      const curRoom = S.currentRoom;
      const nextR = Number(rSel.value || 12);
      if (!curRoom || nextR === Number(curRoom.auto_max_rounds || 12)) return;
      H.optimisticRoomPatch(curRoom.room_id, { auto_max_rounds: nextR });
      void H.dispatch({ action: 'update_room', room_id: curRoom.room_id, auto_max_rounds: nextR }).catch(H.handleActionError);
    };

    runtimeBar.append(acBtn, rSel);
  }
  D.elProviderSlot.appendChild(runtimeBar);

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
      void H.saveSeats(next);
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
        void H.saveSeats(next);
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
      opt.textContent = localizedProviderLabel(pKey, S.catalog?.providers?.[pKey]?.label || pKey);
      if (cfg.provider === pKey) opt.selected = true;
      provSel.appendChild(opt);
    }
    provSel.onchange = () => {
      const newProv = provSel.value as ProviderId;
      const firstModel = S.catalog?.providers?.[newProv]?.models?.[0];
      const next = room.seat_configs.map((s, i) =>
        i === idx
          ? {
              ...s,
              provider: newProv,
              model: firstModel?.id || '',
              effort: firstModel?.defaultEffort || 'high',
              access_mode: safeModeFor(newProv, s.access_mode),
              profile: newProv === 'hermes' ? 'default' : '',
            }
          : s,
      );
      void H.saveSeats(next);
    };
    provField.appendChild(provSel);

    // Model
    const provCat = S.catalog?.providers?.[cfg.provider];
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
      void H.saveSeats(next);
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
      void H.saveSeats(next);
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
      void H.saveSeats(next);
    };
    accField.appendChild(accSel);

    grid.append(provField, modelField, effField, accField);
    card.appendChild(grid);
    const seatPol = S.effectiveSeatPolicies[cfg.handle];
    if (seatPol && seatPol.blocked) {
      const warn = document.createElement('div');
      warn.className = 'seat-policy-warn';
      const msg = document.createElement('span');
      msg.textContent = t('policy.blockedHint', {
        reason: seatPol.reason || t('access.unavailable'),
      });
      warn.appendChild(msg);
      const canModeSwitch = !cfg.plan_mode && !(room.worktree_enabled && !room.primary_writer);
      const fix = canModeSwitch
        ? accChoices.find((a) => a.id === defaultMode(cfg.provider) && !(a as any).blocked) ||
          accChoices.find((a) => !(a as any).blocked)
        : undefined;
      if (
        fix &&
        fix.id !== cfg.access_mode &&
        !(fix.id === 'turbo' && cfg.access_mode === 'full-access') &&
        !(fix.id === 'full-access' && cfg.access_mode === 'turbo')
      ) {
        const fixBtn = document.createElement('button');
        fixBtn.type = 'button';
        fixBtn.className = 'btn btn-xs';
        fixBtn.textContent = t('policy.switchModeBtn', {
          mode: localizedAccessModeOption(cfg.provider, fix.id, fix.label),
        });
        fixBtn.onclick = () => void H.saveSeats(room.seat_configs.map((s, i) => (i === idx ? { ...s, access_mode: fix.id } : s)));
        warn.appendChild(fixBtn);
      }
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
      S.catalog?.providers?.antigravity?.models?.find((m) => m.id.includes('claude'))?.id || 'claude-opus-5-5';
    const isClaude = handle === 'claude' && Boolean(S.catalog?.providers?.claude?.available);
    const addProv: ProviderId = isClaude ? 'claude' : 'antigravity';
    const next: SeatConfig[] = [
      ...room.seat_configs,
      {
        handle,
        label: handle === 'claude' ? 'Claude Code' : handle,
        provider: addProv,
        model: isClaude ? 'opus' : claudeModel,
        effort: 'medium',
        access_mode: safeModeFor(addProv, room.default_access_mode || 'full-access'),
        profile: '',
        enabled: true,
      },
    ];
    void H.saveSeats(next);
  };
  const refreshCatBtn = document.createElement('button');
  refreshCatBtn.className = 'btn';
  refreshCatBtn.textContent = t('provider.reloadCatalog');
  refreshCatBtn.onclick = () => void H.fetchCatalog(true);
  addTile.append(addBtn, refreshCatBtn);
  pbar.appendChild(addTile);

  D.elProviderSlot.appendChild(pbar);
}

