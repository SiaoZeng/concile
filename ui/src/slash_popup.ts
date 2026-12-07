import { localizedExecutionKind, t } from './i18n';
import { D, H, S, setStatusError, ST } from './state';
import type { SlashCommandSpec } from './types';
import {
  parseLeadingSlashQuery,
  resolvePreviewTargets,
  showToast,
  slashProviderBadgeClass,
} from './utils';

export function getSlashCatalog(): SlashCommandSpec[] {
  return ST.catalog?.slashCommands || [];
}

function getSlashUnavailableHint(entry: SlashCommandSpec): string {
  if (entry.execution_kind === 'native_ui_only') {
    return entry.native_ui_hint || t('slash.exec.native_ui_only');
  }
  if (entry.unavailable_reason) return entry.unavailable_reason;
  if (entry.seat_capabilities) {
    const enabledHandles = ST.currentRoom
      ? new Set(ST.currentRoom.seat_configs.filter((s) => s.enabled).map((s) => s.handle))
      : null;
    for (const [handle, cap] of Object.entries(entry.seat_capabilities)) {
      if (enabledHandles && !enabledHandles.has(handle)) continue;
      if (cap && cap.available === false && cap.reason) return cap.reason;
    }
  }
  return entry.available === false ? t('slash.unavailable') : '';
}

export function getSlashBlockedMessage(entry: SlashCommandSpec, mode: 'insert' | 'submit' = 'submit'): string | null {
  if (entry.execution_kind === 'native_ui_only') {
    return t('slash.nativeUiBlocked', { hint: entry.native_ui_hint || t('slash.exec.native_ui_only') });
  }
  // `/worktree enable | disable | status` (and bare `/worktree` which defaults to `status`) are
  // always allowed even before worktrees are globally enabled; evaluate before per-seat `available:false`.
  if (entry.name === 'worktree') {
    if (mode === 'insert') return null;
    if (/\/worktree(?:\s+(?:enable|disable|status)\b|\s*$)/i.test(D.elComposerTa.value || '')) return null;
  }
  if (entry.seat_capabilities && ST.currentRoom) {
    const rawText = D.elComposerTa.value || '';
    const isGoalEntry = entry.name === 'goal' || entry.name.startsWith('goal ');
    const targetSource = isGoalEntry ? rawText.split('/')[0] : rawText;
    const { targets, isMention } = resolvePreviewTargets(targetSource, ST.currentRoom.seat_configs);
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
          ST.currentRoom.seat_configs.find((s) => s.enabled)?.handle ||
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


export function closeSlashPopup(): void {
  S.slashPopupOpen = false;
  S.slashMatches = [];
  if (D.elSlashPopup) {
    D.elSlashPopup.style.display = 'none';
    D.elSlashPopup.innerHTML = '';
  }
  syncSlashAria();
}

/** Combobox wiring of the composer and the popup (listbox): expanded state and the active option. */
function syncSlashAria(): void {
  if (!D.elComposerTa) return;
  const open = S.slashPopupOpen && S.slashMatches.length > 0;
  D.elComposerTa.setAttribute('aria-expanded', String(open));
  const active = open ? D.elSlashPopup.children[S.slashSelectedIndex] : undefined;
  if (active?.id) D.elComposerTa.setAttribute('aria-activedescendant', active.id);
  else D.elComposerTa.removeAttribute('aria-activedescendant');
}

export function applySlashChoice(entry: SlashCommandSpec): void {
  const blockedMsg = getSlashBlockedMessage(entry, 'insert');
  if (blockedMsg) {
    closeSlashPopup();
    setStatusError(blockedMsg, 'action');
    showToast(blockedMsg);
    D.elComposerTa.focus();
    return;
  }
  const val = D.elComposerTa.value;
  const parsed = parseLeadingSlashQuery(val);
  let prefix =
    parsed ? parsed.prefix : val.match(/^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/)?.[1] || '';
  if (entry.requires_single_seat && !prefix.trim() && ST.currentRoom) {
    const enabledSeats = ST.currentRoom.seat_configs.filter((s) => s.enabled);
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
  D.elComposerTa.value = `${prefix}${entry.insert}${rest}`;
  closeSlashPopup();
  D.elComposerTa.focus();
  H.updateRoutePreview();
}


export function updateSlashSelection(prevIdx: number): void {
  const children = D.elSlashPopup.children;
  if (prevIdx >= 0 && prevIdx < children.length) {
    children[prevIdx].classList.remove('selected');
    children[prevIdx].setAttribute('aria-selected', 'false');
  }
  const nextEl = children[S.slashSelectedIndex] as HTMLElement | undefined;
  if (nextEl) {
    nextEl.classList.add('selected');
    nextEl.setAttribute('aria-selected', 'true');
    nextEl.scrollIntoView({ block: 'nearest' });
  }
  syncSlashAria();
}

function renderSlashPopup(): void {
  if (!S.slashPopupOpen || S.slashMatches.length === 0) {
    D.elSlashPopup.style.display = 'none';
    D.elSlashPopup.innerHTML = '';
    syncSlashAria();
    return;
  }
  D.elSlashPopup.innerHTML = '';
  D.elSlashPopup.style.display = 'flex';
  const frag = document.createDocumentFragment();
  let selectedEl: HTMLButtonElement | null = null;

  S.slashMatches.forEach((entry, idx) => {
    const isNativeUiOnly = entry.execution_kind === 'native_ui_only';
    const isUnavailable = Boolean(getSlashBlockedMessage(entry, 'insert'));
    const isMixedUnavail = Boolean(entry.mixed_or_unavailable);

    const row = document.createElement('button');
    row.type = 'button';
    row.className = `slash-item${idx === S.slashSelectedIndex ? ' selected' : ''}${
      isNativeUiOnly ? ' native-ui-only' : ''
    }${isUnavailable ? ' unavailable' : ''}`;
    if (isUnavailable) row.setAttribute('aria-disabled', 'true');
    row.id = `slash-opt-${idx}`;
    row.setAttribute('role', 'option');
    row.setAttribute('aria-selected', String(idx === S.slashSelectedIndex));
    row.tabIndex = -1;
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

    if (idx === S.slashSelectedIndex) selectedEl = row;
    frag.appendChild(row);
  });

  D.elSlashPopup.appendChild(frag);
  syncSlashAria();
  if (selectedEl) {
    (selectedEl as HTMLButtonElement).scrollIntoView({ block: 'nearest' });
  }
}

export function updateSlashPopup(forceOpen = false): void {
  const parsed = parseLeadingSlashQuery(D.elComposerTa.value);
  if (!parsed && !forceOpen) {
    closeSlashPopup();
    return;
  }
  const q = (parsed?.query || '').trim().toLowerCase();
  const all = getSlashCatalog();
  S.slashMatches = q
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
  if (S.slashMatches.length === 0) {
    closeSlashPopup();
    return;
  }
  S.slashSelectedIndex = Math.min(S.slashSelectedIndex, S.slashMatches.length - 1);
  S.slashPopupOpen = true;
  renderSlashPopup();
}

