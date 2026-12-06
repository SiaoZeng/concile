import { getLocale, localizedAccessModeOption, localizedProviderLabel, t } from './i18n';
import { escapeHtml } from './markdown';
import { D, H, S } from './state';
import { ALL_PROVIDERS, type ModelEntry, type ProviderId, type SeatConfig } from './types';
import {
  deriveModelHandleBase,
  isAutoDerivedHandle,
  isSeatHandleLocked,
  matchesDerivedHandle,
  pickUniqueHandle,
  providerBadgeMeta,
  RESERVED_SEAT_HANDLES,
  sanitizeHandleInput,
  showToast,
  stripModelPath,
} from './utils';

function hermesModelKey(m: Pick<ModelEntry, 'profile' | 'hermesProvider' | 'id'>): string {
  return JSON.stringify([m.profile || 'default', m.hermesProvider || '', m.id || '']);
}

function findActiveModelEntry(cfg: SeatConfig, models: ModelEntry[]): ModelEntry | undefined {
  if (cfg.provider !== 'hermes') {
    return models.find((m) => m.id === cfg.model);
  }
  const prof = cfg.profile || 'default';
  const hp = cfg.hermes_provider || '';
  const mid = cfg.model || '';
  const exact = models.find(
    (m) => (m.profile || 'default') === prof && (m.hermesProvider || '') === hp && (m.id || '') === mid,
  );
  if (exact) return exact;
  if (!mid) {
    return models.find((m) => (m.profile || 'default') === prof && !m.id);
  }
  if (!hp) {
    return (
      models.find((m) => (m.profile || 'default') === prof && m.id === mid) ||
      models.find((m) => m.id === mid) ||
      models.find((m) => (m.profile || 'default') === prof && !m.id && m.resolvedModel === stripModelPath(mid))
    );
  }
  return undefined;
}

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
  const lockedSeats = room.seat_configs.map((c) => isSeatHandleLocked(c.handle));
  if (S.editingSeatHandle && isSeatHandleLocked(S.editingSeatHandle)) {
    S.editingSeatHandle = null;
  }
  const catModelsFp = ALL_PROVIDERS.map((p) => (S.catalog?.providers?.[p]?.models?.length || 0)).join(',');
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
    catRev: S.catalog?.catalogRevision || '',
    catModelsFp,
    editing: S.editingSeatHandle || '',
    lockedSeats,
  });
  if (key === S.lastProviderKey) return;
  S.lastProviderKey = key;

  const defaultMode = (p: ProviderId) => (p === 'antigravity' ? 'turbo' : 'full-access');
  const safeModeFor = (p: ProviderId, want: string) => {
    const full = defaultMode(p);
    const m = want === 'turbo' || want === 'full-access' ? full : want;
    const list = S.catalog?.providers?.[p]?.accessModes || [];
    if (list.length > 0) {
      if (!list.find((a) => a.id === m)?.blocked) return m;
      // Fail closed (CONTRIBUTING #4): fall back to the LEAST permissive enforceable mode.
      const rank = (id: string) => ['read-only', 'workspace-edit', 'full-access', 'turbo'].indexOf(id);
      const open = list.filter((a) => !a.blocked).sort((a, b) => rank(a.id) - rank(b.id));
      return open[0]?.id || full;
    }
    const staticBlocked =
      (p === 'hermes' && m !== 'full-access') ||
      (p === 'codex' && m !== 'full-access') ||
      (p === 'antigravity' && m === 'workspace-edit') ||
      (p === 'pi' && m === 'workspace-edit') ||
      ((p === 'opencode' || p === 'acp' || p === 'hermes_acp') && m !== 'full-access');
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

  const liveSeats = () => S.currentRoom?.seat_configs || room.seat_configs;
  const seatAt = (handle: string, fallbackIdx: number) => {
    const seats = liveSeats();
    const byHandle = seats.findIndex((s) => s.handle === handle);
    return { seats, i: byHandle !== -1 ? byHandle : fallbackIdx };
  };

  room.seat_configs.forEach((cfg, idx) => {
    const provCat = S.catalog?.providers?.[cfg.provider];
    const models = provCat?.models || [];
    const activeModel = findActiveModelEntry(cfg, models);
    const locked = lockedSeats[idx];

    const card = document.createElement('div');
    card.className = `seat-cfg-card prov-${cfg.provider} ${cfg.enabled ? '' : 'disabled'}`;

    const top = document.createElement('div');
    top.className = 'seat-cfg-top';

    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = cfg.enabled;
    cb.setAttribute('aria-label', `@${cfg.handle}`);
    cb.onchange = () => {
      const { seats, i } = seatAt(cfg.handle, idx);
      void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, enabled: cb.checked } : s)));
    };
    top.appendChild(cb);

    const makeHandleBtn = (handleText: string, isLocked: boolean) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'seat-handle-btn';
      btn.textContent = `${isLocked ? '🔒 ' : ''}@${handleText}`;
      btn.disabled = isLocked;
      btn.title = isLocked ? t('provider.handleLockedTitle') : t('provider.renameHandleTitle');
      if (!isLocked) {
        btn.onclick = () => {
          S.editingSeatHandle = handleText;
          updateProviderPanel();
        };
      }
      return btn;
    };

    if (S.editingSeatHandle === cfg.handle && !locked) {
      const autoBase = deriveModelHandleBase(cfg.provider, cfg.model, {
        profile: cfg.profile,
        resolvedModel: activeModel?.resolvedModel,
      });
      const inp = document.createElement('input');
      inp.type = 'text';
      inp.className = 'seat-handle-input';
      inp.value = cfg.handle;
      inp.placeholder = autoBase;
      inp.setAttribute('aria-label', `@${cfg.handle}`);
      let finished = false;
      const commit = (cancel: boolean, fromBlur: boolean) => {
        if (finished) return;
        finished = true;
        S.editingSeatHandle = null;
        const restoreBtn = (h: string) => {
          const btn = makeHandleBtn(h, isSeatHandleLocked(h));
          if (inp.isConnected) inp.replaceWith(btn);
          if (!fromBlur) btn.focus();
          return btn;
        };
        const { seats, i } = seatAt(cfg.handle, idx);
        const curSeat = seats[i];
        if (cancel || !curSeat || isSeatHandleLocked(curSeat.handle)) {
          restoreBtn(curSeat?.handle || cfg.handle);
          return;
        }
        const otherLow = new Set(seats.filter((_, j) => j !== i).map((x) => x.handle.toLowerCase()));
        const raw = inp.value.trim();
        let nextHandle: string;
        let isCustom: boolean;
        if (!raw) {
          nextHandle = pickUniqueHandle(autoBase, otherLow);
          isCustom = false;
        } else {
          const norm = sanitizeHandleInput(raw);
          if (!norm || RESERVED_SEAT_HANDLES.has(norm)) {
            showToast(t('provider.handleInvalid'));
            restoreBtn(curSeat.handle);
            return;
          }
          if (otherLow.has(norm)) {
            showToast(t('provider.handleDuplicate', { handle: norm }));
            restoreBtn(curSeat.handle);
            return;
          }
          nextHandle = norm;
          isCustom = !matchesDerivedHandle(norm, autoBase);
        }
        if (nextHandle === curSeat.handle && Boolean(curSeat.custom_handle) === isCustom) {
          restoreBtn(curSeat.handle);
          return;
        }
        const nextSeats = seats.map((s, j) =>
          j === i
            ? {
                ...s,
                handle: nextHandle,
                label: isCustom
                  ? nextHandle
                  : (activeModel?.displayName || stripModelPath(s.model) || nextHandle).slice(0, 60),
                custom_handle: isCustom,
              }
            : s,
        );
        if (fromBlur) {
          // Swap only the input in-place so a simultaneous click on another card's control is never swallowed.
          restoreBtn(nextHandle);
          if (S.currentRoom) {
            S.currentRoom = { ...S.currentRoom, seat_configs: nextSeats };
            H.updateMentionBar();
            void H.dispatch({ action: 'update_seats', room_id: S.currentRoom.room_id, seat_configs: nextSeats }).catch(
              H.handleActionError,
            );
          }
        } else {
          void H.saveSeats(nextSeats);
          queueMicrotask(() => {
            const liveCard = D.elProviderSlot.querySelectorAll('.seat-cfg-card')[i];
            (liveCard?.querySelector('.seat-handle-btn') as HTMLElement | null)?.focus();
          });
        }
      };
      inp.onkeydown = (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          commit(false, false);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          commit(true, false);
        }
      };
      inp.onblur = () => commit(false, true);
      top.appendChild(inp);
      queueMicrotask(() => {
        inp.focus();
        inp.select();
      });
    } else {
      top.appendChild(makeHandleBtn(cfg.handle, locked));
    }

    const pMeta = providerBadgeMeta(cfg.provider);
    const pBadge = document.createElement('span');
    pBadge.className = `provider-badge ${pMeta.cls}`;
    pBadge.textContent = `${pMeta.icon} ${pMeta.short}`;
    top.appendChild(pBadge);

    if (room.seat_configs.length > 1) {
      const rem = document.createElement('button');
      rem.type = 'button';
      rem.className = 'icon-btn';
      rem.style.marginLeft = 'auto';
      rem.textContent = '×';
      rem.disabled = locked;
      rem.title = locked ? t('provider.handleLockedTitle') : t('provider.removeSeat');
      rem.setAttribute('aria-label', rem.title);
      if (!locked) {
        rem.onclick = () => {
          const { seats, i } = seatAt(cfg.handle, idx);
          if (seats.length <= 1 || isSeatHandleLocked(seats[i]?.handle || cfg.handle)) return;
          void H.saveSeats(seats.filter((_, j) => j !== i));
        };
      }
      top.appendChild(rem);
    }
    card.appendChild(top);

    const grid = document.createElement('div');
    grid.className = 'seat-cfg-grid';

    const autoIdentity = (
      curSeat: SeatConfig,
      otherLow: Set<string>,
      p: ProviderId,
      model: string,
      profile: string,
      entry?: ModelEntry,
    ) => {
      if (isSeatHandleLocked(curSeat.handle) || !isAutoDerivedHandle(curSeat, activeModel)) {
        return { handle: curSeat.handle, label: curSeat.label, custom_handle: curSeat.custom_handle };
      }
      const handle = pickUniqueHandle(
        deriveModelHandleBase(p, model, { profile, resolvedModel: entry?.resolvedModel }),
        otherLow,
      );
      return {
        handle,
        label: (entry?.displayName || stripModelPath(model) || handle).slice(0, 60),
        custom_handle: false,
      };
    };

    // Provider (CLI / Harness)
    const provField = document.createElement('div');
    provField.className = 'seat-cfg-field';
    provField.innerHTML = `<span>${escapeHtml(t('provider.labelProvider'))}</span>`;
    const provSel = document.createElement('select');
    provSel.className = 'cfg-select';
    provSel.disabled = locked;
    provSel.setAttribute('aria-label', `@${cfg.handle} ${t('provider.labelProvider')}`);
    for (const pKey of ALL_PROVIDERS) {
      const opt = document.createElement('option');
      opt.value = pKey;
      opt.textContent = localizedProviderLabel(pKey, S.catalog?.providers?.[pKey]?.label || pKey);
      if (cfg.provider === pKey) {
        opt.selected = true;
        provSel.title = locked ? t('provider.handleLockedTitle') : opt.textContent;
      }
      provSel.appendChild(opt);
    }
    provSel.onchange = () => {
      const { seats, i } = seatAt(cfg.handle, idx);
      const curSeat = seats[i];
      if (!curSeat || isSeatHandleLocked(curSeat.handle)) return;
      const otherLow = new Set(seats.filter((_, j) => j !== i).map((x) => x.handle.toLowerCase()));
      const newProv = provSel.value as ProviderId;
      const newProvCat = S.catalog?.providers?.[newProv];
      const firstModel = newProvCat?.models?.[0];
      const nextModel = firstModel?.id || '';
      const nextProfile = newProv === 'hermes' ? firstModel?.profile || 'default' : '';
      const nextHermesProv = newProv === 'hermes' ? firstModel?.hermesProvider || '' : '';
      const idPatch = autoIdentity(curSeat, otherLow, newProv, nextModel, nextProfile, firstModel);
      void H.saveSeats(
        seats.map((s, j) =>
          j === i
            ? {
                ...s,
                ...idPatch,
                provider: newProv,
                model: nextModel,
                effort: firstModel?.defaultEffort || newProvCat?.defaultEffort || 'high',
                access_mode: safeModeFor(newProv, s.access_mode),
                profile: nextProfile,
                hermes_provider: nextHermesProv,
              }
            : s,
        ),
      );
    };
    provField.appendChild(provSel);

    // Model (compact grouped dropdown when provider reports groups, e.g. Hermes / OpenCode)
    const isHermes = cfg.provider === 'hermes';
    const activeGrp =
      activeModel?.groupKind === 'profile'
        ? cfg.profile || 'default'
        : activeModel?.group || (isHermes ? cfg.hermes_provider || '' : '');
    const modelField = document.createElement('div');
    modelField.className = 'seat-cfg-field';
    const modCaption = activeGrp ? `${t('provider.labelModel')} · ${activeGrp}` : t('provider.labelModel');
    modelField.innerHTML = `<span title="${escapeHtml(modCaption)}">${escapeHtml(modCaption)}</span>`;
    const modSel = document.createElement('select');
    modSel.className = 'cfg-select';
    modSel.disabled = locked;
    modSel.setAttribute('aria-label', `@${cfg.handle} ${t('provider.labelModel')}`);
    const entryByVal = new Map<string, ModelEntry>();
    if (isHermes && models.length === 0) {
      const defEntry: ModelEntry = {
        id: '',
        profile: cfg.profile || 'default',
        hermesProvider: '',
        displayName: t('provider.hermesProfileDefault', { profile: cfg.profile || 'default' }),
      };
      const defKey = hermesModelKey(defEntry);
      entryByVal.set(defKey, defEntry);
      const defOpt = document.createElement('option');
      defOpt.value = defKey;
      defOpt.textContent = defEntry.displayName!;
      if (!cfg.model) defOpt.selected = true;
      modSel.appendChild(defOpt);
    }
    const hasGroups = models.some((m) => Boolean(m.group));
    const groupEls = new Map<string, HTMLOptGroupElement>();
    let foundModel = false;
    for (const m of models) {
      const optVal = isHermes ? hermesModelKey(m) : m.id;
      entryByVal.set(optVal, m);
      const opt = document.createElement('option');
      opt.value = optVal;
      opt.textContent = m.displayName || stripModelPath(m.id);
      if (activeModel === m) {
        opt.selected = true;
        foundModel = true;
      }
      if (hasGroups && m.group) {
        const gLabel = m.groupKind === 'profile' ? t('provider.hermesGroupProfiles') : m.group;
        let grpEl = groupEls.get(gLabel);
        if (!grpEl) {
          grpEl = document.createElement('optgroup');
          grpEl.label = gLabel;
          groupEls.set(gLabel, grpEl);
          modSel.appendChild(grpEl);
        }
        grpEl.appendChild(opt);
      } else {
        modSel.appendChild(opt);
      }
    }
    if (!foundModel && (cfg.model || (isHermes && cfg.profile && cfg.profile !== 'default'))) {
      const curOpt = document.createElement('option');
      curOpt.value = isHermes
        ? hermesModelKey({ profile: cfg.profile || 'default', hermesProvider: cfg.hermes_provider || '', id: cfg.model })
        : cfg.model;
      curOpt.textContent = cfg.model ? stripModelPath(cfg.model) : t('provider.hermesProfileDefault', { profile: cfg.profile });
      curOpt.selected = true;
      modSel.appendChild(curOpt);
    }
    const activeDisp = activeModel?.displayName || stripModelPath(cfg.model) || cfg.profile || '';
    modSel.title = locked
      ? t('provider.handleLockedTitle')
      : activeGrp && activeDisp
        ? `${activeGrp} / ${activeDisp}`
        : activeDisp;
    modSel.onchange = () => {
      const { seats, i } = seatAt(cfg.handle, idx);
      const curSeat = seats[i];
      if (!curSeat || isSeatHandleLocked(curSeat.handle)) return;
      const otherLow = new Set(seats.filter((_, j) => j !== i).map((x) => x.handle.toLowerCase()));
      const chosen = entryByVal.get(modSel.value);
      const nextModel = chosen ? chosen.id : isHermes ? curSeat.model : modSel.value;
      const nextProfile = isHermes ? chosen?.profile || 'default' : chosen?.profile || curSeat.profile;
      const nextHermesProv = isHermes ? chosen?.hermesProvider || '' : '';
      const idPatch = autoIdentity(curSeat, otherLow, curSeat.provider, nextModel, nextProfile, chosen);
      const chosenEfforts = chosen?.efforts || provCat?.defaultEfforts || [];
      const chosenDefEffort = chosen?.defaultEffort || provCat?.defaultEffort || curSeat.effort;
      void H.saveSeats(
        seats.map((s, j) =>
          j === i
            ? {
                ...s,
                ...idPatch,
                model: nextModel,
                effort: chosen && chosenEfforts.length && !chosenEfforts.includes(s.effort) ? chosenDefEffort : s.effort,
                profile: nextProfile,
                hermes_provider: nextHermesProv,
              }
            : s,
        ),
      );
    };
    modelField.appendChild(modSel);

    // Thinking
    const effortModel = activeModel || models[0];
    const efforts = [...(effortModel?.efforts || provCat?.defaultEfforts || ['low', 'medium', 'high', 'xhigh', 'max'])];
    if (cfg.effort && !efforts.includes(cfg.effort)) efforts.push(cfg.effort);
    const effField = document.createElement('div');
    effField.className = 'seat-cfg-field';
    effField.innerHTML = `<span>${escapeHtml(t('provider.labelThinking'))}</span>`;
    const effSel = document.createElement('select');
    effSel.className = 'cfg-select';
    effSel.setAttribute('aria-label', `@${cfg.handle} ${t('provider.labelThinking')}`);
    for (const e of efforts) {
      const opt = document.createElement('option');
      opt.value = e;
      opt.textContent = e;
      if (e === cfg.effort) opt.selected = true;
      effSel.appendChild(opt);
    }
    effSel.onchange = () => {
      const { seats, i } = seatAt(cfg.handle, idx);
      void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, effort: effSel.value } : s)));
    };
    effField.appendChild(effSel);

    // Access
    const accField = document.createElement('div');
    accField.className = 'seat-cfg-field';
    accField.innerHTML = `<span>${escapeHtml(t('provider.labelAccess'))}</span>`;
    const accSel = document.createElement('select');
    accSel.className = 'cfg-select';
    accSel.setAttribute('aria-label', `@${cfg.handle} ${t('provider.labelAccess')}`);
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
      const { seats, i } = seatAt(cfg.handle, idx);
      void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, access_mode: accSel.value } : s)));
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
        fixBtn.onclick = () => {
          const { seats, i } = seatAt(cfg.handle, idx);
          void H.saveSeats(seats.map((s, j) => (j === i ? { ...s, access_mode: fix.id } : s)));
        };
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
  addBtn.type = 'button';
  addBtn.className = 'btn';
  addBtn.textContent = t('provider.addModel');
  addBtn.onclick = () => {
    const seats = liveSeats();
    const existingHandles = new Set(seats.map((s) => s.handle.toLowerCase()));
    const usedAgyModels = new Set(seats.filter((s) => s.provider === 'antigravity').map((s) => s.model));
    const hasClaude = seats.some((s) => s.provider === 'claude');
    const isClaude = !hasClaude && Boolean(S.catalog?.providers?.claude?.available);
    const addProv: ProviderId = isClaude ? 'claude' : 'antigravity';
    const agyModels = S.catalog?.providers?.antigravity?.models || [];
    const pickedAgy =
      agyModels.find((m) => !usedAgyModels.has(m.id)) ||
      agyModels.find((m) => m.id.includes('claude')) ||
      agyModels[0];
    const pickedEntry = isClaude ? S.catalog?.providers?.claude?.models?.[0] : pickedAgy;
    const addModel = isClaude ? pickedEntry?.id || 'opus' : pickedAgy?.id || 'gemini-4-carbon';
    const handle = pickUniqueHandle(
      deriveModelHandleBase(addProv, addModel, { resolvedModel: pickedEntry?.resolvedModel }),
      existingHandles,
    );
    const next: SeatConfig[] = [
      ...seats,
      {
        handle,
        label: (pickedEntry?.displayName || stripModelPath(addModel) || handle).slice(0, 60),
        provider: addProv,
        model: addModel,
        effort: pickedEntry?.defaultEffort || S.catalog?.providers?.[addProv]?.defaultEffort || 'medium',
        access_mode: safeModeFor(addProv, (S.currentRoom || room).default_access_mode || 'full-access'),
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

