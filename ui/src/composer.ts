import { getLocale, t } from './i18n';
import { D, getBusySeats, H, S } from './state';
import {
  detectActiveSlash,
  formatBytes,
  parseLeadingSlashQuery,
  resolvePreviewTargets,
  shortModelTag,
  showToast,
} from './utils';

const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

export async function handleAttachmentFileSelected(file: File): Promise<void> {
  if (!S.currentRoom) return;
  if (file.size > MAX_ATTACHMENT_BYTES) {
    showToast(t('attachment.tooLarge'));
    return;
  }
  const roomId = S.currentRoom.room_id;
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
    const uploaded = await H.dispatch({
      action: 'upload_attachment',
      room_id: roomId,
      filename: file.name || undefined,
      mime_type: file.type || undefined,
      base64_data: base64Data,
    });
    const uploadedId = uploaded?.attachment?.attachment_id || uploaded?.attachment_id;
    if (uploadedId) {
      const selected = S.draftAttachments.get(roomId) || new Set<string>();
      selected.add(uploadedId);
      S.draftAttachments.set(roomId, selected);
      updateAttachmentBar();
    }
    showToast(t('attachment.uploadedToast', { name: file.name || uploaded?.attachment?.filename || 'attachment' }));
  } catch (err: any) {
    H.handleActionError(err);
  }
}

export function updateAttachmentBar(): void {
  if (!D.elAttachmentBar) return;
  const roomId = S.currentRoom?.room_id || '';
  const key = JSON.stringify({
    loc: getLocale(),
    roomId,
    selected: Array.from(S.draftAttachments.get(roomId) || []),
    items: S.roomAttachments.map((a) => [a.attachment_id, a.filename, a.size_bytes, (a.preview || '').length]),
  });
  if (key === S.lastAttachmentKey) return;
  S.lastAttachmentKey = key;

  D.elAttachmentBar.innerHTML = '';
  if (S.roomAttachments.length === 0 || !roomId) {
    D.elAttachmentBar.style.display = 'none';
    return;
  }
  D.elAttachmentBar.style.display = 'flex';

  for (const att of S.roomAttachments) {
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
    include.checked = S.draftAttachments.get(roomId)?.has(att.attachment_id) || false;
    include.title = t('attachment.include', { name: att.filename });
    include.setAttribute('aria-label', include.title);
    include.onchange = () => {
      const selected = S.draftAttachments.get(roomId) || new Set<string>();
      if (include.checked) selected.add(att.attachment_id);
      else selected.delete(att.attachment_id);
      S.draftAttachments.set(roomId, selected);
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
      void H.dispatch({
        action: 'delete_attachment',
        room_id: roomId,
        attachment_id: att.attachment_id,
      })
        .then(() => {
          S.draftAttachments.get(roomId)?.delete(att.attachment_id);
          showToast(t('attachment.deletedToast'));
        })
        .catch((err) => {
          delBtn.disabled = false;
          H.handleActionError(err);
        });
    };
    chip.appendChild(delBtn);

    D.elAttachmentBar.appendChild(chip);
  }
}


export function updateRoutePreview(): void {
  if (!S.currentRoom) return;
  const raw = D.elComposerTa.value;
  const activeSlash = detectActiveSlash(raw);
  const isGoal = activeSlash?.cmd === 'goal';
  const targetSource = isGoal ? raw.split('/')[0] : raw;
  const { targets, isMention } = resolvePreviewTargets(targetSource, S.currentRoom.seat_configs);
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
    ? H.getSlashCatalog().find((c) => c.name === `${activeSlash.cmd} ${activeSlash.sub}`) ||
      H.getSlashCatalog().find((c) => c.name === activeSlash.cmd)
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
  if (nextText !== S.lastRoutePreviewText) {
    S.lastRoutePreviewText = nextText;
    D.elRoutePreview.textContent = nextText;
  }
}

export function updateMentionBar(): void {
  if (!S.currentRoom) return;
  const room = S.currentRoom;
  const key = JSON.stringify({
    loc: getLocale(),
    seats: room.seat_configs.map((c) => [c.handle, c.model, c.profile, c.enabled]),
  });
  if (key === S.lastMentionKey) {
    updateRoutePreview();
    return;
  }
  S.lastMentionKey = key;

  D.elMentionBar.innerHTML = '';
  const insertMention = (token: string) => {
    const cur = D.elComposerTa.value;
    const activeSlash = detectActiveSlash(cur);
    const matchedSlash = activeSlash
      ? H.getSlashCatalog().find((c) => c.name === `${activeSlash.cmd} ${activeSlash.sub}`) ||
        H.getSlashCatalog().find((c) => c.name === activeSlash.cmd)
      : undefined;
    if (matchedSlash?.requires_single_seat) {
      const stripped = cur.replace(/^(@[A-Za-z0-9\u4e00-\u9fff._-]+\s+)+/, '');
      D.elComposerTa.value = `${token} ${stripped}`;
    } else if (!cur.trimStart().toLowerCase().startsWith(`${token.toLowerCase()} `)) {
      D.elComposerTa.value = `${token} ${cur}`;
    }
    D.elComposerTa.focus();
    updateRoutePreview();
  };

  const slashChip = document.createElement('button');
  slashChip.type = 'button';
  slashChip.className = 'mention-chip slash-chip';
  slashChip.textContent = t('composer.commandsChip');
  slashChip.title = t('composer.commandsTitle');
  slashChip.onclick = () => {
    if (S.slashPopupOpen) {
      H.closeSlashPopup();
    } else {
      const cur = D.elComposerTa.value;
      if (!parseLeadingSlashQuery(cur)) {
        const prefix =
          cur.match(/^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)/)?.[1] || '';
        const rest = cur.slice(prefix.length);
        if (!rest.startsWith('/')) {
          D.elComposerTa.value = rest.trim() ? `${prefix}/ ${rest}` : `${prefix}/`;
        }
      }
      D.elComposerTa.focus();
      H.updateSlashPopup(true);
    }
  };
  D.elMentionBar.appendChild(slashChip);

  const attachChip = document.createElement('button');
  attachChip.type = 'button';
  attachChip.className = 'mention-chip attach-chip';
  attachChip.textContent = t('composer.attachChip');
  attachChip.title = t('composer.attachTitle');
  attachChip.onclick = () => D.elAttachInput.click();
  D.elMentionBar.appendChild(attachChip);

  const allChip = document.createElement('button');
  allChip.type = 'button';
  allChip.className = 'mention-chip';
  allChip.textContent = t('composer.allChip');
  allChip.onclick = () => {
    D.elComposerTa.value = D.elComposerTa.value.replace(/^(@[A-Za-z0-9\u4e00-\u9fff._-]+\s+)+/, '');
    D.elComposerTa.focus();
    updateRoutePreview();
  };
  D.elMentionBar.appendChild(allChip);

  for (const cfg of room.seat_configs) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'mention-chip';
    chip.textContent = `@${cfg.handle} (${shortModelTag(cfg)})`;
    chip.onclick = () => insertMention(`@${cfg.handle}`);
    D.elMentionBar.appendChild(chip);
  }

  D.elMentionBar.appendChild(D.elRoutePreview);
  updateRoutePreview();
}

export function updateComposerActions(): void {
  if (!S.currentRoom) return;
  const isRunning = S.activeRuns.some((r) => r.status === 'running');
  if (!isRunning) S.stoppingRooms.delete(S.currentRoom.room_id);
  const hasEvents = S.allEvents.length > 0;
  const stopping = S.stopRequestedAt > 0 || S.stoppingRooms.has(S.currentRoom.room_id);
  const key = `${getLocale()}:${S.dispatching}:${isRunning}:${hasEvents}:${S.currentRoom.room_id}:${stopping}`;
  if (key === S.lastActionKey) return;
  S.lastActionKey = key;

  const roomId = S.currentRoom.room_id;
  D.elComposerActions.innerHTML = '';

  const sendBtn = document.createElement('button');
  sendBtn.className = 'btn btn-primary';
  sendBtn.disabled = S.dispatching;
  sendBtn.textContent = S.dispatching ? t('composer.sending') : t('composer.send');
  sendBtn.onclick = () => void H.handleSend();
  D.elComposerActions.appendChild(sendBtn);

  if (isRunning) {
    const stopBtn = document.createElement('button');
    stopBtn.className = 'btn btn-danger';
    stopBtn.textContent = stopping ? t('composer.stopping') : t('composer.stop');
    stopBtn.disabled = stopping;
    stopBtn.onclick = () => void H.requestStop(roomId);
    D.elComposerActions.appendChild(stopBtn);
  } else if (hasEvents) {
    const discBtn = document.createElement('button');
    discBtn.className = 'btn';
    discBtn.title = t('composer.discussTitle');
    discBtn.textContent = t('composer.discuss');
    discBtn.onclick = () => void H.handleDiscuss();
    D.elComposerActions.appendChild(discBtn);
  }
}

